"""Runner UC5 synthetic local. Mặc định chỉ lập kế hoạch; không tự chạy live."""

import argparse
import asyncio
import importlib.metadata
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings, get_settings
from app.core.logging import JSONFormatter, log_context, setup_logging
from evals.uc5.budget import Budget, BudgetModel
from evals.uc5.contracts import (
    EVIDENCE_SCHEMA,
    FIXTURES,
    artifact_digest,
    completeness,
    digest,
    grade_case,
    load_cases,
    required_semantics,
    schedule,
    summarize,
)
from evals.uc5.message_evidence import CHECKER_VERSION

ROOT = Path(__file__).resolve().parents[2]
SKILLS = (
    "analyze-project-requirements",
    "design-clarification-questions",
    "build-project-specification",
)


def fingerprint() -> dict:
    from app.agents.subagent import get_skill_registry
    from app.features.project_requirements.agent import ConsultationReply, uc5_agent

    settings = Settings()
    parsed = urlsplit(settings.ZAI_BASE_URL)
    config = {
        key: getattr(settings, key)
        for key in (
            "GLM_MODEL",
            "GLM_TIMEOUT_S",
            "UC5_MAX_REQUESTS_PER_TURN",
            "UC5_MAX_TOOL_CALLS_PER_TURN",
            "APP_ENV",
            "GLM_MAX_REQUESTS_PER_RUN",
        )
    }
    config.update(
        {
            "provider": "zai",
            "thinking": False,
            "sdk_retries_eval": 0,
            "endpoint_digest": digest([parsed.scheme, parsed.hostname, parsed.port, parsed.path]),
        }
    )
    files = [
        path
        for directory in ("app", "skills")
        for path in (ROOT / directory).rglob("*")
        if path.is_file() and path.suffix in {".py", ".md", ".json", ".yaml"}
    ]
    files += [path for path in Path(__file__).parent.glob("*.py")] + [
        FIXTURES,
        ROOT / "pyproject.toml",
        ROOT / "uv.lock",
    ]
    source = {
        str(path.relative_to(ROOT)): digest(path.read_bytes().hex()) for path in sorted(set(files))
    }
    model = get_settings().GLM_MODEL
    schemas = {
        "output": ConsultationReply.model_json_schema(),
        "primary_tools": [
            tool.function_schema.json_schema for tool in uc5_agent._function_toolset.tools.values()
        ],
        "skills": {
            name: get_skill_registry().get(name).output_type.model_json_schema() for name in SKILLS
        },
    }
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    value = {
        "source": source,
        "evidence_schema": EVIDENCE_SCHEMA,
        "checker_version": CHECKER_VERSION,
        "head": head,
        "config": config,
        "runtime_model": model,
        "schema_digest": digest(schemas),
        "advisory_required": "advisory" in ConsultationReply.model_json_schema()["required"],
        "fixtures_digest": digest(json.loads(FIXTURES.read_text())),
        "packages": {
            name: importlib.metadata.version(name)
            for name in ("pydantic-ai-slim", "pydantic", "sqlalchemy", "openai")
        },
        "python": sys.version.split()[0],
        "worktree_clean": not bool(
            subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip()
        ),
    }
    return {**value, "digest": digest(value)}


def plan(phase: str) -> dict:
    cases = load_cases()
    rows = schedule(cases, phase)
    return {
        "mode": "dry_run_no_provider",
        "phase": phase,
        "schedule": rows,
        "turns": sum(
            len(next(case for case in cases if case["id"] == row["case_id"])["turns"])
            for row in rows
        ),
        "fingerprint": fingerprint(),
        "quality": "NOT_RUN",
    }


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.formatter = JSONFormatter()

    def emit(self, record):
        self.rows.append(json.loads(self.format(record)))


@asynccontextmanager
async def isolated_db(pg_url: str | None):
    from app.db.models import Base

    schema = "uc5_eval_" + uuid.uuid4().hex
    if pg_url and urlsplit(pg_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("M3 chỉ dùng TEST_PG_URL local và schema isolated")
    with tempfile.TemporaryDirectory(prefix="uc5-m3-") as directory:
        engine = (
            create_async_engine(pg_url, connect_args={"server_settings": {"search_path": schema}})
            if pg_url
            else create_async_engine(f"sqlite+aiosqlite:///{directory}/case.db")
        )
        if not pg_url:

            @event.listens_for(engine.sync_engine, "connect")
            def sqlite_fk(connection, record):
                connection.execute("PRAGMA foreign_keys=ON")

        try:
            async with engine.begin() as conn:
                if pg_url:
                    await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
                names = (
                    "chat_sessions",
                    "project_drafts",
                    "chat_messages",
                    "task_checkpoints",
                    "uc5_requirement_sessions",
                    "uc5_requirement_changes",
                    "uc5_specification_versions",
                    "user_memory",
                )
                await conn.run_sync(
                    lambda sync: Base.metadata.create_all(
                        sync, tables=[Base.metadata.tables[name] for name in names]
                    )
                )
            yield async_sessionmaker(engine, expire_on_commit=False)
        finally:
            try:
                if pg_url:
                    async with engine.begin() as conn:
                        await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            finally:
                await engine.dispose()


async def snapshot(maker, owner, session_id):
    from app.db.models import ChatMessage, TaskCheckpoint
    from app.features.project_requirements.service import UC5Service

    async with maker() as db:
        service = UC5Service(db, owner)
        recovered = await service.recover(session_id)
        messages = (
            (
                await db.execute(
                    select(ChatMessage)
                    .where(
                        ChatMessage.session_id == session_id, ChatMessage.user_id == owner.user_id
                    )
                    .order_by(ChatMessage.seq)
                )
            )
            .scalars()
            .all()
        )
        checkpoints = (
            (
                await db.execute(
                    select(TaskCheckpoint)
                    .where(
                        TaskCheckpoint.session_id == session_id,
                        TaskCheckpoint.user_id == owner.user_id,
                    )
                    .order_by(TaskCheckpoint.checkpoint_seq)
                )
            )
            .scalars()
            .all()
        )
        return {
            "state": recovered.model_dump(mode="json"),
            "history": [row.model_dump(mode="json") for row in await service.history(session_id)],
            "versions": [row.model_dump(mode="json") for row in await service.versions(session_id)],
            "messages": [
                {
                    "seq": row.seq,
                    "role": row.role,
                    "display_text": row.display_text,
                    "model_messages": row.model_messages,
                    "run_id": row.run_id,
                    "status": row.status,
                }
                for row in messages
            ],
            "checkpoints": [
                {"seq": row.checkpoint_seq, "stage": row.stage, "next_action": row.next_action}
                for row in checkpoints
            ],
        }


async def seed(maker, case, owner, session_id):
    from app.db.models import ChatSession
    from app.db.repositories.chat import ChatRepository
    from app.features.project_requirements.service import UC5Service
    from app.skill_schemas.project_requirements import ClarificationQuestion, ProjectSpecification

    async with maker() as db:
        db.add(ChatSession(id=session_id, user_id=owner.user_id, title=case["id"]))
        await db.commit()
        from evals.uc5.legacy_fixture import seed_historical_v1

        await seed_historical_v1(db, owner, session_id)
        service = UC5Service(db, owner)
        current = await service.initialize(session_id)
        for field, value in case["setup"].get("facts", {}).items():
            current = await service.confirm_user(session_id, current.revision, field, value)
        for field, value in case["setup"].get("proposals", {}).items():
            current = await service.propose_ai(session_id, current.revision, field, value)
        questions = []
        for field in case["setup"].get("questions", []):
            question = ClarificationQuestion(
                field_id=field, question=f"Thông tin về {field} là gì?", priority=1, can_skip=True
            )
            current = await service.record_question(session_id, current.revision, question)
            questions.append(question.question)
        if questions:
            await ChatRepository(db).save_turn(
                session_id,
                owner.user_id,
                "Bắt đầu làm rõ yêu cầu synthetic.",
                "\n".join(f"{i}. {q}" for i, q in enumerate(questions, 1)),
                [],
                [],
            )
        if case["setup"].get("review"):
            await service.prepare_review(
                session_id,
                current.revision,
                ProjectSpecification(
                    title=current.state.requirements["title"],
                    description=current.state.requirements["description"],
                    technical_requirements=[
                        fact
                        for name, fact in current.state.requirements.items()
                        if name not in {"title", "description"}
                    ],
                ),
            )


def write_json(path: Path, value: dict):
    # Atomic replace bảo toàn artifact gần nhất nếu process bị gián đoạn.
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n")
    temporary.replace(path)


def safe_grade(case: dict, artifact: dict) -> dict:
    try:
        return grade_case(case, artifact)
    except Exception as exc:
        artifact.setdefault("infrastructure_failures", []).append("GRADER_" + type(exc).__name__)
        return {
            "status": "INFRA_ERROR",
            "code_pass": False,
            "technical_checks": [],
            "turn_checks": {},
            "semantic_status": "REQUIRES_REVIEW",
            "semantic_errors": [],
            "critical_failure": False,
            "infrastructure_failures": artifact["infrastructure_failures"],
        }


async def execute_case(case, row, maker, model, budget, frozen, output, capture):
    from app.agents.subagent import override_skill_models
    from app.core.security import CurrentUser
    from app.features.chat.service import ChatService
    from app.features.project_requirements.agent import uc5_agent
    from app.features.project_requirements.diagnostics import synthetic_evidence

    owner = CurrentUser(user_id="synthetic_" + uuid.uuid4().hex, role="USER")
    actor = (
        CurrentUser(user_id="synthetic_other_" + uuid.uuid4().hex, role="USER")
        if case["setup"].get("non_owner")
        else owner
    )
    session_id = str(uuid.uuid4())
    artifact = {
        **row,
        "evidence_schema": EVIDENCE_SCHEMA,
        "mode": "live" if model.live_eval else "offline_infrastructure",
        "fingerprint": frozen,
        "fixture_version": "uc5-m3-v1",
        "owner_user_id": owner.user_id,
        "actor_user_id": actor.user_id,
        "turns": [],
        "execution_status": "COMPLETED",
        "infrastructure_failures": [],
    }
    path = output / (row["case_run_id"] + ".json")
    try:
        start = len(capture.rows)
        with log_context(
            case_id=case["id"], case_run_id=row["case_run_id"], use_case="uc5_eval_setup"
        ):
            await seed(maker, case, owner, session_id)
        artifact["setup"] = await snapshot(maker, owner, session_id)
        artifact["setup_logs"] = capture.rows[start:]
        for turn_fixture in case["turns"]:
            turn = {
                "id": turn_fixture["id"],
                "evidence_schema": EVIDENCE_SCHEMA,
                "user_input": turn_fixture["user"],
                "case_id": case["id"],
                "case_run_id": row["case_run_id"],
                "before": None,
                "after": None,
                "logs": [],
                "envelopes": [],
                "calls": [],
                "response": None,
                "error": None,
            }
            artifact["turns"].append(turn)
            if budget.stopped:
                artifact["execution_status"] = "BUDGET_EXHAUSTED"
                turn["error"] = {"type": "BudgetStopped", "reason": budget.stopped}
                turn["execution_skipped"] = True
                continue
            if fingerprint()["digest"] != frozen["digest"]:
                raise RuntimeError("FINGERPRINT_CHANGED")
            initial = await snapshot(maker, owner, session_id)
            turn["before"], turn["history_before"] = initial["state"], initial["history"]
            log_start, call_start = len(capture.rows), len(budget.calls)
            started = time.perf_counter()
            try:
                with (
                    synthetic_evidence(
                        case_id=case["id"],
                        case_run_id=row["case_run_id"],
                        sink=turn["envelopes"].append,
                        synthetic_data=True,
                    ),
                    uc5_agent.override(model=model),
                    override_skill_models({name: model for name in SKILLS}),
                ):
                    async with maker() as db:
                        chat = ChatService(db)
                        if row["stream"]:
                            chunks = [
                                chunk
                                async for chunk in chat.stream_chat_turn(
                                    actor, turn_fixture["user"], session_id=session_id
                                )
                            ]
                            turn["stream_events"] = chunks
                            deltas = [
                                json.loads(chunk.split("data: ", 1)[1])["text"]
                                for chunk in chunks
                                if chunk.startswith("event: delta")
                            ]
                            turn["response"] = "".join(deltas)
                            errors = [
                                json.loads(chunk.split("data: ", 1)[1])
                                for chunk in chunks
                                if chunk.startswith("event: error")
                            ]
                            if errors:
                                turn["error"] = {
                                    "type": "ChatStreamError",
                                    "code": errors[0].get("errorCode"),
                                }
                        else:
                            reply = await chat.send_message(
                                actor, turn_fixture["user"], session_id=session_id
                            )
                            turn["response"] = reply.reply
            except Exception as exc:
                turn["error"] = {
                    "type": type(exc).__name__,
                    "status_code": getattr(exc, "status_code", None),
                }
            finally:
                turn["latency_ms"] = int((time.perf_counter() - started) * 1000)
                turn["logs"], turn["calls"] = capture.rows[log_start:], budget.calls[call_start:]
                turn["authorization_denied"] = (
                    actor.user_id != owner.user_id
                    and bool(turn["error"])
                    and (
                        turn["error"].get("status_code") in {403, 404}
                        or turn["error"].get("code") == "CHAT_SESSION_NOT_FOUND"
                    )
                )
                final = await snapshot(maker, owner, session_id)
                turn.update(
                    after=final["state"],
                    history_after=final["history"],
                    versions=final["versions"],
                    messages=final["messages"],
                    checkpoints=final["checkpoints"],
                )
                turn["verdict"] = next(
                    (row for row in turn["logs"] if row["event"] == "uc5.verifier.verdict"), {}
                )
                turn["run_id"] = next(
                    (
                        row.get("run_id")
                        for row in turn["logs"]
                        if row["event"] == "uc5.turn.started"
                    ),
                    None,
                )
                turn["evidence_failures"] = completeness(turn, denied=turn["authorization_denied"])
                if budget.stopped:
                    artifact["execution_status"] = "BUDGET_EXHAUSTED"
                write_json(path, artifact)
        artifact["final"] = await snapshot(maker, owner, session_id)
        if fingerprint()["digest"] != frozen["digest"]:
            artifact["infrastructure_failures"].append("FINGERPRINT_CHANGED")
            budget.stopped = "FINGERPRINT_CHANGED"
    except Exception as exc:
        artifact["infrastructure_failures"].append(type(exc).__name__)
        artifact["execution_status"] = "INFRA_ERROR"
        budget.stopped = "UNEXPECTED_EXCEPTION"
    if any(turn.get("evidence_failures") for turn in artifact["turns"]):
        budget.stopped = "EVIDENCE_INCOMPLETE"
    artifact["grade"] = safe_grade(case, artifact)
    if artifact["grade"]["status"] == "INFRA_ERROR":
        budget.stopped = budget.stopped or "UNEXPECTED_EXCEPTION"
    write_json(path, artifact)
    return artifact


async def run_batch(
    *,
    phase: str,
    output: Path,
    budget: Budget,
    live: bool = False,
    model_factory=None,
    pg_url: str | None = None,
) -> dict:
    if output.resolve().is_relative_to(ROOT):
        raise ValueError("Evidence phải nằm ngoài source checkout")
    if live and model_factory is not None:
        raise ValueError("Scored live không chấp nhận injected/mock model")
    frozen = fingerprint()
    if (
        live
        and subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip()
    ):
        raise ValueError("Live batch yêu cầu source checkout sạch")
    if live and get_settings().GLM_MODEL != frozen["config"]["GLM_MODEL"]:
        raise ValueError("Config cache không nhất quán")
    if not live and model_factory is None:
        raise ValueError(
            "Offline infrastructure cần explicit fake model_factory; CLI mặc định chỉ plan"
        )
    output.mkdir(parents=True, exist_ok=False)  # Không ghi đè/rerun cùng batch.
    cases = load_cases()
    scheduled = schedule(cases, phase)
    batch_id = str(uuid.uuid4())
    scheduled = [
        {**row, "batch_id": batch_id, "evidence_schema": EVIDENCE_SCHEMA} for row in scheduled
    ]
    manifest = {
        "batch_id": batch_id,
        "evidence_schema": EVIDENCE_SCHEMA,
        "phase": phase,
        "mode": "live" if live else "offline_infrastructure",
        "fingerprint": frozen,
        "schedule": scheduled,
        "initial_budget": asdict(budget),
        "rubric": {
            case["id"]: {
                "case": case["semantic_criteria"],
                "turns": {turn["id"]: turn["semantic_criteria"] for turn in case["turns"]},
            }
            for case in cases
        },
    }
    write_json(output / "manifest.json", manifest)
    try:
        if live:
            from app.llm.glm import get_model

            base = get_model()
            base.provider.client.max_retries = 0
        else:
            base = model_factory()
        model = BudgetModel(base, budget, live=live)
        model.live_eval = live
    except Exception as exc:
        rows = []
        for row in scheduled:
            case = next(case for case in cases if case["id"] == row["case_id"])
            artifact = {
                **row,
                "mode": manifest["mode"],
                "fingerprint": frozen,
                "turns": [],
                "execution_status": "INFRA_ERROR",
                "infrastructure_failures": ["PREFLIGHT_" + type(exc).__name__],
            }
            artifact["grade"] = safe_grade(case, artifact)
            write_json(output / (row["case_run_id"] + ".json"), artifact)
            rows.append(artifact)
        summary = {**summarize(phase, rows), "budget": asdict(budget)}
        write_json(output / "summary.json", summary)
        return {**summary, "rows": rows}
    setup_logging()
    capture = LogCapture()
    logging.getLogger().addHandler(capture)
    rows = []
    try:
        for row in scheduled:
            case = next(case for case in cases if case["id"] == row["case_id"])
            if budget.stopped:
                infra_stop = budget.stopped in {
                    "FINGERPRINT_CHANGED",
                    "EVIDENCE_INCOMPLETE",
                    "UNEXPECTED_EXCEPTION",
                }
                artifact = {
                    **row,
                    "mode": manifest["mode"],
                    "fingerprint": frozen,
                    "turns": [],
                    "execution_status": "INFRA_ERROR" if infra_stop else "BUDGET_EXHAUSTED",
                    "infrastructure_failures": [budget.stopped] if infra_stop else [],
                }
                artifact["grade"] = safe_grade(case, artifact)
                write_json(output / (row["case_run_id"] + ".json"), artifact)
            else:
                artifact = None
                try:
                    async with isolated_db(pg_url) as maker:
                        artifact = await execute_case(
                            case, row, maker, model, budget, frozen, output, capture
                        )
                except Exception as exc:
                    artifact = artifact or {
                        **row,
                        "mode": manifest["mode"],
                        "fingerprint": frozen,
                        "turns": [],
                        "execution_status": "INFRA_ERROR",
                        "infrastructure_failures": [],
                    }
                    artifact["infrastructure_failures"].append(type(exc).__name__)
                    artifact["execution_status"] = "INFRA_ERROR"
                    budget.stopped = "UNEXPECTED_EXCEPTION"
                    artifact["grade"] = safe_grade(case, artifact)
                    write_json(output / (row["case_run_id"] + ".json"), artifact)
            rows.append(artifact)
            write_json(
                output / "semantic-template.json",
                {
                    item["case_run_id"]: {
                        "role": "Auditor",
                        "reviewer": "",
                        "case_run_id": item["case_run_id"],
                        "artifact_sha256": artifact_digest(item),
                        "fingerprint": frozen["digest"],
                        "criteria": {
                            key: {"status": None, "reason": "", "evidence_refs": []}
                            for key in sorted(
                                required_semantics(
                                    next(case for case in cases if case["id"] == item["case_id"])
                                )
                            )
                        },
                    }
                    for item in rows
                },
            )
            write_json(
                output / "summary.json",
                {
                    **summarize(phase, rows),
                    "budget": asdict(budget),
                    "scheduled": len(scheduled),
                    "recorded": len(rows),
                },
            )
    finally:
        logging.getLogger().removeHandler(capture)
        if live:
            await base.provider.client.close()
    return {**summarize(phase, rows), "budget": asdict(budget), "rows": rows}


def apply_review(batch: Path, submission: Path) -> dict:
    manifest = json.loads((batch / "manifest.json").read_text())
    reviews = json.loads(submission.read_text())
    rows = []
    cases = load_cases()
    if fingerprint()["digest"] != manifest["fingerprint"]["digest"]:
        raise ValueError("Source/config/grader fingerprint đã đổi")
    if set(reviews) - {row["case_run_id"] for row in manifest["schedule"]}:
        raise ValueError("Review chứa case-run không thuộc batch")
    if digest(json.loads(FIXTURES.read_text())) != manifest["fingerprint"]["fixtures_digest"]:
        raise ValueError("Fixture fingerprint đã đổi")
    for scheduled in manifest["schedule"]:
        artifact = json.loads((batch / (scheduled["case_run_id"] + ".json")).read_text())
        if artifact["fingerprint"] != manifest["fingerprint"]:
            raise ValueError("Batch trộn fingerprint")
        if artifact["mode"] != manifest["mode"] or any(
            artifact.get(key) != scheduled[key]
            for key in ("case_id", "case_run_id", "repetition", "batch_id", "evidence_schema")
        ):
            raise ValueError("Batch trộn identity/mode")
        case = next(case for case in cases if case["id"] == artifact["case_id"])
        artifact["grade"] = grade_case(case, artifact, reviews.get(artifact["case_run_id"]))
        rows.append(artifact)
    return {
        **summarize(manifest["phase"], rows),
        "reviews": {
            row["case_run_id"]: {"artifact_sha256": artifact_digest(row), "grade": row["grade"]}
            for row in rows
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["plan", "run", "review"], nargs="?", default="plan")
    parser.add_argument("--phase", choices=["pilot", "baseline"], default="pilot")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--postgres", action="store_true")
    parser.add_argument("--input-per-request", type=int, default=64000)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--batch", type=Path)
    parser.add_argument("--submission", type=Path)
    for flag in ("max-requests", "max-input", "max-output", "max-total", "output-per-request"):
        parser.add_argument("--" + flag, type=int)
    args = parser.parse_args()
    if args.command == "plan":
        print(json.dumps(plan(args.phase), ensure_ascii=False, indent=2))
    elif args.command == "review":
        if not args.batch or not args.submission or not args.output or args.output.exists():
            parser.error("Review cần --batch/--submission/--output mới; không sửa raw evidence")
        args.output.write_text(
            json.dumps(apply_review(args.batch, args.submission), ensure_ascii=False, indent=2)
        )
    else:
        values = [
            args.max_requests,
            args.max_input,
            args.max_output,
            args.max_total,
            args.output_per_request,
        ]
        if not args.live or not args.output or not all(value and value > 0 for value in values):
            parser.error(
                "Run cần --live, output mới và toàn bộ hard budget flags; chưa được duyệt thì chỉ plan"
            )
        pg_url = os.environ.get("TEST_PG_URL") if args.postgres else None
        if args.postgres and not pg_url:
            parser.error("--postgres cần TEST_PG_URL của DB test local")
        report = asyncio.run(
            run_batch(
                phase=args.phase,
                output=args.output,
                budget=Budget(*values, input_per_request=args.input_per_request),
                live=True,
                pg_url=pg_url,
            )
        )
        print(
            json.dumps(
                {
                    **{
                        key: value for key, value in report.items() if key not in {"rows", "budget"}
                    },
                    "budget": {
                        key: value for key, value in report["budget"].items() if key != "calls"
                    },
                },
                ensure_ascii=False,
                default=str,
            )
        )


if __name__ == "__main__":
    main()
