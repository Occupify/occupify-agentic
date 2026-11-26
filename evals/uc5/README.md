# UC5 #71 tool-calling comparison

Production now uses `app/features/project_requirements/agent.py`, `tools.py`
and the thin `orchestrator.py` chat adapter. `baseline/` freezes the previous
orchestrator and answer interpreter for offline comparison and selective rollback;
only import paths/formatting were adjusted. Production never imports this baseline.
Baseline regressions are retained under `tests/unit/uc5_baseline/`.

Run without a live provider or Core:

```bash
.venv/bin/python -m evals.uc5.compare --output evals/uc5/comparison.json
```

The harness disables real model requests, uses temporary SQLite and supplies identical
synthetic user messages/initial states to both implementations. FunctionModels script
skill interpretations and agent tool selections; they do not test a live model's ability
to choose those selections. The report captures actual resulting domain state, provenance,
clarification status, accepted history changes, scripted request counts, UC5 tool calls,
analysis calls after direct answers, estimated tokens and local harness wall time.

| Scenario | Previous state check | Agent state check | Previous → agent scripted requests |
| --- | --- | --- | --- |
| English intake | PASS | PASS | 1 → 4 |
| Numbered Vietnamese answers | PASS | PASS | 2 → 2 |
| React → Vue | PASS | PASS | 1 → 2 |
| Ambiguous Vietnamese yes | PASS, suggestions stay proposed | PASS, suggestions stay proposed | 3 → 1 |
| Vietnamese review request | FAIL: remains COLLECTING | PASS: REVIEW | 1 → 3 |
| Invalid specification | PASS: rejected | PASS: rejected | 1 → 3 |

The current path avoids re-analyzing facts after scripted direct answers, but request
counts are not universally lower. FunctionModel token estimates are not provider usage
or cost; wall time is not LLM/network latency. This evidence supports the mechanics of
tool-based dispatch and demonstrates the previous Vietnamese review regex gap. It does
not establish better natural-language accuracy, lower live latency or general reliability.

The full test command is:

```bash
.venv/bin/python -m pytest -q tests/unit/ tests/integration/ --tb=short
```

The original refactor run had 501 passed, 22 skipped and seven existing FastStream
warnings. PostgreSQL cases need TEST_PG_URL. That comparison used no live provider.
Subsequent bounded Z.ai diagnostics and their limitations are documented in the
[provider smoke report](provider-smoke-2026-11-25.md). Skills and #69 contracts remain
intact. No Core publication is available. The [runtime notes](runtime.md) document
tool mappings, OCC, budgets, partial failures and remaining semantic-intent risks.

Latest pre-commit offline regression: 517 passed, 22 skipped and seven existing
FastStream warnings. Lint and formatting checks passed for all 24 changed Python
files in this work, and the skill registry check passed. These checks do not replace
an uninterrupted live consultation through specification review.
