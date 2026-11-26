# UC5 BuyMyShoe failure investigation — 2026-11-25

## Evidence and limits

The user reported repeated questions and the partial-turn recovery message on five
consecutive Vietnamese consultation turns. Read-only inspection of that session
found `UnexpectedModelBehavior` on all five turns, despite successful provider HTTP
responses. The authoritative workflow was at revision 13, still COLLECTING, with
six confirmed facts and all six recorded questions eventually ANSWERED. No review
snapshot existed. The initial idea/description and the later contact-only scope had
not been saved as requirements. Recovery does not manufacture those facts from chat.

The user authorized twelve additional Z.ai requests, each configured with a maximum
of 1,200 output tokens. All twelve were used, with HTTP SDK retries disabled. Business
tools ran against disposable SQLite databases only. Production consultation state was
read, never modified. No Core operation or approval action was invoked.

| Probe | Actual HTTP requests | Input / output tokens | Observed result |
| --- | ---: | ---: | --- |
| Original Vietnamese intake | 4 | 12,124 / 810 | Model returned prose twice instead of structured output; output retries exhausted. |
| Explicit finish tool/prompt, same intake | 4 | 12,417 / 263 | Model sent a JSON string for a nested issue object twice; tool argument retries exhausted before the finish tool. |
| Nested-object compatibility, seeded question batch and actual BuyMyShoe answers | 4 | 15,481 / 423 | Title and audience saved. Grid answer rejected for a case-only mismatch; model retried and then proposed ambiguity. The shared smoke-test budget stopped the run. |

The last probe's fixture contained a supplied project idea, platform and three pending
questions. It was not an uninterrupted live consultation. Input-token totals include
repeated context across requests; they are not the size of one employer message.

## Changes within #71

- `agent.py`: explicitly named, typed `finish_consultation` presentation tool and
  completion instructions; use the required `title`/`description` identifiers for new
  intake and record the stated idea before collecting more information.
- `tools.py`: decode JSON-encoded nested issue/question objects once, then apply the
  same Pydantic validation, skill cross-validation, ownership, OCC and domain rules.
  Malformed or incomplete objects remain invalid. Resolve case-only value differences
  to the actual evidence span, storing the employer's original casing. Missing review
  title/description returns actionable fields before spending a builder model call.
- `orchestrator.py`: do not automatically append the previous pending-question batch
  after a failed turn. Preserve pending state and any newly recorded questions. Log
  bounded, privacy-cleaned exception and immediate-cause details.
- `test_uc5_agent_tools.py`: nine regression cases cover these boundaries, including
  replay of the actual BuyMyShoe tool arguments from request nine.

The grid failure was `hiện thị sản phẩm theo danh grid` in tool arguments versus
`Hiện thị sản phẩm theo danh grid` in user evidence. The previous strict substring
check rejected it. The replay now stores the original capitalized span and resolves
all three questions without asking them again. This fix was tested offline after the
authorized provider request budget had been consumed.

No #68 schemas or #69 domain/persistence contracts were changed. Final approval
remains API-only; Core publishing remains disabled.

## Verification

```sh
.venv/bin/python -m pytest -q tests/unit/ tests/integration/ --tb=short
# 514 passed, 22 skipped, 7 warnings in 14.91s

.venv/bin/ruff check app/features/project_requirements/agent.py \
  app/features/project_requirements/tools.py \
  app/features/project_requirements/orchestrator.py tests/unit/test_uc5_agent_tools.py
# All checks passed
```

The tests block real provider requests. Skips include optional PostgreSQL integration
tests without TEST_PG_URL and a missing CV fixture. The seven warnings concern the
existing FastStream test broker. Each newly fixed failure was reproduced before its
corresponding change.

## Remaining limitations

No complete live consultation or live specification generation was demonstrated by
these probes. Naming the finish tool is a clearer protocol, not proof that the model
will always obey it. In one live analysis call the model returned valid but empty
observations; schema validity alone does not establish semantic completeness.

Existing sessions can lack required canonical title/description facts. The adapter
does not rename old facts, silently confirm historical chat, or repair production
state. Further user decisions may be necessary before a valid review can be built.

A subsequent authorized live test should cover uninterrupted intake, all pending
answers, contact-only scope, and explicit review generation. It should measure actual
question repetition and successful completion, not just HTTP availability or scripted
tool execution. The current results do not establish that agent-driven orchestration
outperforms the previous implementation.

## Follow-up: remove value/evidence substring matching

After this investigation, the user explicitly requested removal of the requirement
that a confirmed value appear verbatim inside its evidence. The current tool permits
faithful normalization/paraphrasing and retains the model-provided value, including
its casing. Evidence must still cite the latest user message. This supersedes the
intermediate case-only matching fix described above; it does not establish semantic
correctness of model decisions. Offline regressions cover numeric normalization,
Vietnamese/English paraphrases and replay of the observed BuyMyShoe tool arguments.
