"""Run exactly eight mock-only UC5 V2 scenarios, with real business persistence."""

import argparse
import asyncio
import hashlib
import json
import subprocess
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import yaml
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from evals.uc5_v2.metrics import MISSING, CaseResult, grade_case, suite_exit_code
from evals.uc5_v2.mock_runtime import mock_dependencies
from evals.uc5_v2.scenarios import REQUIRED, SCENARIOS, Scenario

ROOT = Path(__file__).parent


def load_config(path: Path) -> dict:
    config = yaml.safe_load(path.read_text())
    if (
        not isinstance(config, dict)
        or config.get("version") != 1
        or config.get("mode") != "MOCK_ONLY"
    ):
        raise ValueError("Expected version1 MOCK_ONLY config")
    uuid.UUID(config["owner_uuid"])
    cases = config.get("cases", [])
    if len(cases) != 8 or {c["id"] for c in cases} != set(SCENARIOS):
        raise ValueError("Exactly eight unique known scenarios are required")
    if not all(isinstance(c.get("checks"), dict) and c["checks"] for c in cases):
        raise ValueError("Every case needs mandatory checks")
    fixtures = config["fixtures"]
    for key in [*REQUIRED, "description", "edited_goal", "edited_description", "price", "audience"]:
        if not isinstance(fixtures.get(key), str) or not fixtures[key]:
            raise ValueError("Missing string fixture: " + key)
    if len(fixtures.get("options", [])) != 3:
        raise ValueError("Three suggestion fixtures required")
    return config


async def run_suite(config: dict) -> list[CaseResult]:
    results = []
    with mock_dependencies() as runtime:
        with tempfile.TemporaryDirectory(prefix="occupify-uc5-v2-mock-") as directory:
            for case in config["cases"]:
                path = Path(directory) / (case["id"] + ".db")
                engine = create_async_engine("sqlite+aiosqlite:///" + str(path))
                actual, error = {}, None
                initial_network = len(runtime.network_attempts)
                try:
                    async with engine.begin() as conn:
                        await conn.run_sync(runtime.base.metadata.create_all)
                    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
                    async with maker() as db:
                        scenario = Scenario(db, runtime, config)
                        await scenario.start()
                        actual = await SCENARIOS[case["id"]](scenario)
                except Exception as exc:
                    error = type(exc).__name__ + (":" + str(getattr(exc, "error_code", "")))
                finally:
                    await engine.dispose()
                if len(runtime.network_attempts) != initial_network:
                    error = "NETWORK_ATTEMPT_BLOCKED"
                results.append(grade_case(case, actual, error=error))
    return results


def identity(path: Path) -> dict:
    try:
        head = subprocess.check_output(
            ["git", "--no-optional-locks", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        head = "UNKNOWN"
    return {
        "base_source_sha": head,
        "config_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "metrics_sha256": hashlib.sha256((ROOT / "metrics.py").read_bytes()).hexdigest(),
        "scenarios_sha256": hashlib.sha256((ROOT / "scenarios.py").read_bytes()).hexdigest(),
        "mock_runtime_sha256": hashlib.sha256((ROOT / "mock_runtime.py").read_bytes()).hexdigest(),
    }


def display(value):
    if value is MISSING:
        return "MISSING"
    return json.dumps(value, ensure_ascii=False).replace("|", "\\|").replace("\n", " ")


def write_report(output: Path, results: list[CaseResult], *, metadata: dict, elapsed: float):
    passed = sum(r.passed for r in results)
    checks = [c for r in results for c in r.checks]
    lines = [
        "# UC5 V2 — kết quả mock evaluation",
        "",
        "**MOCK_ONLY / MODEL_QUALITY_NOT_EVALUATED**",
        "",
        f"Generated UTC: {datetime.now(UTC).isoformat()}",
        f"Cases: **{passed}/{len(results)} PASS**, {len(results) - passed} FAIL.",
        f"Mandatory checks: {sum(c.passed for c in checks)}/{len(checks)} PASS."
        if checks
        else "Mandatory checks chưa thực hiện; input/setup FAIL.",
        f"Offline harness elapsed: {elapsed:.3f}s (không phải latency/model benchmark).",
        "Real model tokens/cost: N/A. Model responses và AMQP ACK là mock; không LLM judge.",
        "",
        "## Reproduction identity",
        "",
    ]
    lines += [f"- {k}: `{v}`" for k, v in metadata.items()]
    for result in results:
        lines += ["", f"## {result.id} — {result.name}: {'PASS' if result.passed else 'FAIL'}", ""]
        if result.error:
            lines.append(f"Execution error: `{result.error}`. Không tự rerun để che lỗi.")
        lines += ["| Check | Expected | Actual | Result |", "|---|---|---|---|"]
        lines += [
            f"| {c.name} | `{display(c.expected)}` | `{display(c.actual)}` | {'PASS' if c.passed else 'FAIL'} |"
            for c in result.checks
        ]
    lines += [
        "",
        "## Phạm vi và giới hạn",
        "",
        "State/SQLite/validators/receipts/Preview/display/confirmation/export/creation và wire encoding chạy code thật trên DB synthetic riêng mỗi case, tự xóa sau suite. Chỉ model/settings/AMQP transport bị thay bằng fixture; real network/DNS bị chặn.",
        "Intent và description được script; PASS không chứng minh GLM hiểu câu tự nhiên, giữ ngữ nghĩa hoặc không hallucinate. Negation check chỉ kiểm fixture mô tả giả lập sau khi đi qua pipeline.",
        "Không Core Project/PDF/SRS artifact thật; case creation kiểm event/receipt/SENT do Basic.Ack giả, không Core-created. Không OwnerDB/Agentlive/app.main/lifespan/ML/download/remote/service.",
        "NOT_COVERED: live provider/quality/cost, PostgreSQL, browser, NOT_ROUTED/UNKNOWN/transport failure, OCC races và toàn bộ date grammar. Những branches này có targeted regressions riêng, không tính vào 8 case này.",
        "No paid/live mode, LLM-as-judge, new dependency hoặc framework. Exit1 nếu có mandatory check/exception/input lỗi.",
        "",
    ]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mock", action="store_true", help="Explicit default; only mock is supported"
    )
    parser.add_argument("--cases", type=Path, default=ROOT / "test_cases.yaml")
    parser.add_argument("--output", type=Path, default=ROOT / "report.md")
    args = parser.parse_args(argv)
    started = time.monotonic()
    try:
        config = load_config(args.cases)
        metadata = identity(args.cases)
        results = asyncio.run(run_suite(config))
    except Exception as exc:
        metadata = {"input_status": "INVALID_OR_SUITE_FAILED"}
        results = [
            CaseResult(
                "suite_error", "Input/setup failed; cases not completed", [], type(exc).__name__
            )
        ]
    write_report(args.output, results, metadata=metadata, elapsed=time.monotonic() - started)
    for result in results:
        failed = [c.name for c in result.checks if not c.passed]
        print(
            f"{'PASS' if result.passed else 'FAIL'} {result.id}: {failed or result.error or 'all mandatory checks'}"
        )
    print(
        f"MOCK_ONLY: {sum(r.passed for r in results)}/{len(results)} PASS; real model quality NOT EVALUATED"
    )
    return suite_exit_code(results)


if __name__ == "__main__":
    raise SystemExit(main())
