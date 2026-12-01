import importlib
import socket
import sys

import pytest
import yaml

from evals.uc5_v2 import run_eval
from evals.uc5_v2.mock_runtime import mock_dependencies


def test_invalid_config_exits_one_and_does_not_claim_eight_pass(tmp_path):
    config = tmp_path / "invalid.yaml"
    config.write_text("version: 1\nmode: LIVE\ncases: []\n")
    output = tmp_path / "failure.md"
    assert run_eval.main(["--cases", str(config), "--output", str(output)]) == 1
    report = output.read_text()
    assert "FAIL" in report and "8/8 PASS" not in report
    assert "MOCK_ONLY" in report and "ValueError" in report


def test_network_real_model_and_app_startup_imports_are_blocked():
    import pydantic_ai.models as models

    assert "app.main" not in sys.modules
    with mock_dependencies() as runtime:
        assert models.ALLOW_MODEL_REQUESTS is False
        with pytest.raises(RuntimeError, match="NETWORK_DISABLED"):
            socket.create_connection(("127.0.0.1", 9))
        with pytest.raises(ImportError, match="FORBIDDEN_IMPORT"):
            importlib.import_module("app.main")
        with pytest.raises(ImportError, match="FORBIDDEN_IMPORT"):
            importlib.import_module("app.ml")
        assert runtime.network_attempts == ["network_or_dns"]
        assert runtime.transport.events == []
    assert "app.main" not in sys.modules and "app.ml" not in sys.modules


@pytest.mark.parametrize("fault", ["exception", "missing_output"])
def test_case_exception_fails_suite_without_hiding_or_rerunning(tmp_path, monkeypatch, fault):
    attempts = []

    async def faulty_start(scenario):
        attempts.append(scenario.sid)
        if fault == "exception":
            raise RuntimeError("synthetic scenario failure")
        return None

    monkeypatch.setitem(run_eval.SCENARIOS, "start", faulty_start)
    output = tmp_path / "partial.md"
    assert run_eval.main(["--mock", "--output", str(output)]) == 1
    assert len(attempts) == 1
    report = output.read_text()
    assert "start —" in report
    assert ("RuntimeError" if fault == "exception" else "INVALID_OUTPUT") in report
    assert "7/8 PASS" in report and "1 FAIL" in report


def test_bad_fixed_price_expectation_cannot_be_graded_green(tmp_path):
    config = yaml.safe_load((run_eval.ROOT / "test_cases.yaml").read_text())
    case = next(c for c in config["cases"] if c["id"] == "payload")
    # An independently wrong oracle must fail against the actual real exporter.
    case["checks"]["body"]["startPrice"] = 1000000
    path = tmp_path / "wrong-price.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True))
    output = tmp_path / "wrong-price.md"
    assert run_eval.main(["--cases", str(path), "--output", str(output)]) == 1
    report = output.read_text()
    assert "payload —" in report and "7/8 PASS" in report
    assert "10000000" in report and "1000000" in report


def test_empty_suite_is_failure():
    from evals.uc5_v2.metrics import suite_exit_code

    assert suite_exit_code([]) == 1
