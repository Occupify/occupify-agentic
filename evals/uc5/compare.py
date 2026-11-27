"""Offline, identical-scenario comparison. No live-model accuracy/latency claims.

Run: python -m evals.uc5.compare --output evals/uc5/comparison.json
Uses disposable SQLite and scripted FunctionModels, never Core or live providers.
"""

import argparse
import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

# This standalone harness must also work without a configured provider account.
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("ZAI_API_KEY", "offline-comparison-only")

from pydantic_ai import models  # noqa: E402
from pydantic_ai.messages import ModelResponse, ToolCallPart, UserPromptPart  # noqa: E402
from pydantic_ai.models.function import FunctionModel  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.agents.subagent import override_skill_models  # noqa: E402
from app.core.security import CurrentUser  # noqa: E402
from app.db.models import Base, ChatSession  # noqa: E402
from app.db.repositories.chat import ChatRepository  # noqa: E402
from app.features.project_requirements.agent import uc5_agent  # noqa: E402
from app.features.project_requirements.orchestrator import UC5Orchestrator  # noqa: E402
from app.features.project_requirements.service import UC5Service  # noqa: E402
from app.skill_schemas.project_requirements import ClarificationQuestion  # noqa: E402
from evals.uc5.baseline.answers import answer_agent  # noqa: E402
from evals.uc5.baseline.orchestrator import UC5Orchestrator as Previous  # noqa: E402

SCENARIOS = [
    {
        "name": "english_intake",
        "message": "I want a promotional website for shoes.",
        "changes": {"description": "I want a promotional website for shoes."},
    },
    {
        "name": "numbered_vietnamese_answers",
        "message": "1. Bán giày\n2. 100000 VND\n3. website",
        "questions": ["goal", "budget", "platform"],
        "changes": {"goal": "Bán giày", "budget": "100000 VND", "platform": "website"},
    },
    {
        "name": "react_to_vue",
        "message": "Đổi React thành Vue.",
        "facts": {"tech_stack": "React"},
        "changes": {"tech_stack": "Vue"},
    },
    {
        "name": "ambiguous_yes",
        "message": "Có",
        "proposals": {"tech_stack": "React", "hosting": "Cloudflare"},
        "changes": {},
        "ambiguous": True,
    },
    {
        "name": "vietnamese_review",
        "message": "Cho tôi xem bản đặc tả.",
        "facts": {"title": "Shoes", "description": "Promotional website"},
        "changes": {},
        "review": True,
    },
    {
        "name": "invalid_specification",
        "message": "Show me the specification.",
        "facts": {"title": "Shoes", "description": "Promotional website"},
        "changes": {},
        "invalid_spec": True,
    },
]


def scripted_output(output, calls, name):
    async def model(messages, info):
        calls.append(name)
        data = json.loads(
            next(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart))
        )
        payload = output(data)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, payload)])

    return FunctionModel(model)


async def evaluate(db, scenario, previous):
    user = CurrentUser(user_id="comparison-user", role="USER")
    session_id = ("old-" if previous else "new-") + scenario["name"]
    db.add(ChatSession(id=session_id, user_id=user.user_id, title=scenario["name"]))
    await db.commit()
    from evals.uc5.legacy_fixture import seed_historical_v1

    await seed_historical_v1(db, user, session_id)
    service = UC5Service(db, user)
    current = await service.initialize(session_id)
    for field, value in scenario.get("facts", {}).items():
        current = await service.confirm_user(session_id, current.revision, field, value)
    for field, value in scenario.get("proposals", {}).items():
        current = await service.propose_ai(session_id, current.revision, field, value)
    lines = []
    for number, field in enumerate(scenario.get("questions", []), 1):
        q = ClarificationQuestion(
            field_id=field, question=f"What is your {field}?", priority=1, can_skip=True
        )
        current = await service.record_question(session_id, current.revision, q)
        lines.append(f"{number}. {q.question}")
    if lines:
        await ChatRepository(db).save_turn(
            session_id, user.user_id, "Shoes", "\n".join(lines), [], []
        )
    history_before = len(await service.history(session_id))
    requests = []

    def analysis(data):
        extracted = list(data["existing_requirements"])
        for field, value in scenario["changes"].items():
            fact = {
                "field_id": field,
                "value": value,
                "provenance": "USER_PROVIDED",
                "status": "CONFIRMED",
            }
            if fact not in extracted:
                extracted.append(fact)
        return {
            "extracted_requirements": extracted,
            "suggested_requirements": [],
            "missing_fields": [],
            "ambiguities": [],
            "conflicts": [],
            "reasons_for_suggestions": {},
            "skipped_fields": [],
        }

    def specification(data):
        facts = {f["field_id"]: f for f in data["requirements"]}
        spec = {
            "title": facts["title"],
            "description": facts["description"],
            "unresolved_information": data["missing_fields"],
            "skipped_fields": data["skipped_fields"],
        }
        if scenario.get("invalid_spec"):
            spec["technical_requirements"] = [
                {
                    "field_id": "invented",
                    "value": "Invented",
                    "provenance": "AI_SUGGESTED",
                    "status": "PROPOSED",
                }
            ]
        return {"specification": spec}

    skills = {
        "analyze-project-requirements": scripted_output(analysis, requests, "analysis"),
        "design-clarification-questions": scripted_output(
            lambda data: {"questions": []}, requests, "clarification"
        ),
        "build-project-specification": scripted_output(specification, requests, "builder"),
    }
    steps = []
    if scenario.get("review") or scenario.get("invalid_spec"):
        steps.append([("prepare_specification_review", {"request_text": scenario["message"]})])
    else:
        if scenario["name"] == "english_intake":
            steps.append([("consult_requirement_skill", {"skill": "analyze-project-requirements"})])
        if scenario["changes"]:
            steps.append(
                [
                    ("confirm_requirement", {"field_id": f, "value": v, "evidence": v})
                    for f, v in scenario["changes"].items()
                ]
            )
    tools = []

    async def primary(messages, info):
        index = requests.count("primary")
        requests.append("primary")
        if index < len(steps):
            tools.extend(name for name, _ in steps[index])
            return ModelResponse(parts=[ToolCallPart(name, args) for name, args in steps[index]])
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "message": "Consultation result.",
                        "advisory": None,
                        "clarification": "Bạn muốn chấp nhận đề xuất nào?"
                        if scenario.get("ambiguous")
                        else None,
                    },
                )
            ]
        )

    def answers(data):
        return {
            "language": "vi",
            "answers": [
                {"field_id": f, "kind": "provide", "value": v, "evidence": v, "answer_number": i}
                for i, (f, v) in enumerate(scenario["changes"].items(), 1)
            ],
        }

    adapter = Previous(db, user, session_id) if previous else UC5Orchestrator(db, user, session_id)
    start = time.perf_counter()
    with (
        override_skill_models(skills),
        answer_agent.override(model=scripted_output(answers, requests, "interpreter")),
        uc5_agent.override(model=FunctionModel(primary)),
    ):
        reply = await adapter.handle(scenario["message"])
    elapsed = (time.perf_counter() - start) * 1000
    current = await service.get_state(session_id)
    versions = await service.versions(session_id)
    state = current.state
    correct = all(
        state.requirements.get(f)
        and state.requirements[f].value == v
        and state.requirements[f].status.value == "CONFIRMED"
        for f, v in scenario["changes"].items()
    )
    if scenario.get("ambiguous"):
        correct = correct and all(f.status.value == "PROPOSED" for f in state.requirements.values())
    if scenario.get("review"):
        correct = correct and state.stage.value == "REVIEW" and len(versions) == 1
    if scenario.get("invalid_spec"):
        correct = correct and state.stage.value == "COLLECTING" and not versions
    return {
        "scenario": scenario["name"],
        "approach": "previous" if previous else "agent_tools",
        "expected_state_pass": bool(correct),
        "stage": state.stage.value,
        "requirements": {f: v.model_dump(mode="json") for f, v in state.requirements.items()},
        "clarification": {f: p.status.value for f, p in state.clarification.items()},
        "scripted_model_requests": len(requests),
        "model_request_kinds": requests,
        "uc5_tool_calls": len(tools) if not previous else None,
        "analysis_calls_after_direct_answers": requests.count("analysis")
        if scenario["name"] in {"numbered_vietnamese_answers", "react_to_vue"}
        else None,
        "ambiguous_reference_question": ("đề xuất nào" in reply or "Which suggestion" in reply)
        if scenario.get("ambiguous")
        else None,
        "accepted_change_records": len(await service.history(session_id)) - history_before,
        "function_model_estimated_tokens_in": adapter.deps.pipeline_tokens_in,
        "function_model_estimated_tokens_out": adapter.deps.pipeline_tokens_out,
        "harness_wall_ms": round(elapsed, 2),
        "reply": reply,
    }


async def compare():
    models.ALLOW_MODEL_REQUESTS = False
    with tempfile.TemporaryDirectory(prefix="uc5-comparison-") as directory:
        engine = create_async_engine(f"sqlite+aiosqlite:///{directory}/comparison.db")
        names = [
            "chat_sessions",
            "project_drafts",
            "chat_messages",
            "task_checkpoints",
            "uc5_requirement_sessions",
            "uc5_requirement_changes",
            "uc5_specification_versions",
        ]
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda sync: Base.metadata.create_all(
                    sync, tables=[Base.metadata.tables[n] for n in names]
                )
            )
        maker = async_sessionmaker(engine, expire_on_commit=False)
        results = []
        for scenario in SCENARIOS:
            for previous in (True, False):
                async with maker() as db:
                    results.append(await evaluate(db, scenario, previous))
        await engine.dispose()
    return {
        "mode": "scripted_offline",
        "limitations": [
            "Tool selections and skill interpretations are scripted; this does not measure live intent-recognition accuracy.",
            "FunctionModel token estimates are not provider token usage or billing.",
            "Wall time measures local harness/database overhead, not network or model latency.",
            "Observed state differences demonstrate code-path behavior under these fixtures, not general superiority.",
        ],
        "results": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("evals/uc5/comparison.json"))
    args = parser.parse_args()
    report = asyncio.run(compare())
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    for row in report["results"]:
        print(
            row["scenario"],
            row["approach"],
            "PASS" if row["expected_state_pass"] else "FAIL",
            f"requests={row['scripted_model_requests']}",
            f"wall_ms={row['harness_wall_ms']}",
        )
    print("Report:", args.output)
