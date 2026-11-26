# UC5 #71: agent-driven tool-calling experiment

## Runtime

Global semantic routing is unchanged: new conversations are classified as UC5,
UC2/CV, general or ambiguous, while an owned existing UC5 session has affinity.
UC2 still uses the general Chat Agent prompt and PDF/privacy processing; it is
not a new durable UC2 workflow. ChatService keeps its session lock and message
storage, and calls `UC5Orchestrator.handle()` for both chat modes.

The adapter idempotently initializes/recovers the authenticated owner's UC5 state,
loads six recent session display messages, and supplies authoritative facts with
provenance/status, issues, pending questions in actual display order, stage,
specification reference and exact active snapshot. It does not reconstruct facts
from compacted summaries or user-level memory. Client Context and attachment contents
are not treated as user decision evidence. Latest user text and history pass the
existing privacy gate.

The Pydantic AI UC5 Agent chooses tools directly. There is no action plan schema,
internal regex action selection, or separate AnswerInterpretation agent. The final
`ConsultationReply` schema formats a response only; it cannot patch business state.
Registered questions are rendered by the adapter; review presentation uses the
exact persisted snapshot and its revision/version/hash.

## Tools

| Tool | Existing operation |
| --- | --- |
| `read_requirements` | `recover()` |
| `confirm_requirement` | `respond()` if pending, otherwise `confirm_user()`; null records an unresolved pending answer |
| `propose_requirement` | `propose_ai()` |
| `accept_suggestion` | `accept_ai()`, retaining AI provenance |
| `skip_requirement` | `skip()` |
| `reopen_requirement` | `reopen()` |
| `record_requirement_issue` | `record_issues()` with typed missing/ambiguity/conflict observations |
| `record_clarification_question` | #68 validation, then `record_question()` |
| `consult_requirement_skill` | Registered analysis or clarification skill with authoritative input and #68 schema/cross-input validation; proposals only |
| `prepare_specification_review` | Registered builder, #68 validation, #69 `prepare_review()`, then exact saved snapshot |

Identity/session are derived from trusted AgentDeps; none are accepted in tool
arguments. All tools are sequential to protect the shared AsyncSession. Mutations
check the turn's last observed revision against current state before invoking the
existing service. Staleness blocks further mutations until a new user turn, without
rebasing an old confirmation onto a newer revision. Identical mutations are attempted
once per turn. Skill results are reused for the same skill/revision within a turn.
Domain errors return concise typed outcomes instead of silent retries.

UC5Service/Repository remain responsible for CAS, append-only change records,
specification versions and checkpoint writes in their existing transaction. A turn
can contain several separately committed operations. A later model/tool failure
does not roll those operations back. The response tells the user to reload and
review saved changes. ChatMessage storage is a separate transaction; there is no
exactly-once guarantee across a process crash. Completed client-message replay still
returns the saved chat reply without repeating agent/tool execution.

## Review and approval

The review tool requires an exact latest-message request span; a bare acknowledgment
cannot request review. The agent is instructed to invoke it only on an explicit
request, never because requirements seem complete. Existing reviews are returned
unchanged. Requirement edits invalidate review/approval through #69. No edit button
or second revision state machine is introduced.

`approve()` is not a registered tool. No HTTP/RPC/SQL or Core publishing tool is
available to the UC5 Agent or these three skill agents. Final approval remains only
`POST /ai/chat/specifications/approve`, with authenticated ownership, expected revision,
exact version/hash and #69 validation. Chat approval language must direct the user
to that action. No Core Project or Job is created.

## Limits and focused checks

Defaults configured through `.env`:

```dotenv
UC5_MAX_REQUESTS_PER_TURN=8
UC5_MAX_TOOL_CALLS_PER_TURN=20
```

Primary agent and nested skill runs share RunUsage and UsageLimits. Tokens are
counted once into the existing chat usage. There is one output-validation retry,
within the shared model request cap. Tool loops or oversized batches terminate
with a clear response while preserving committed state. Provider-internal HTTP
retries are separate from Pydantic AI request counts.

At most three questions can be recorded/presented per turn. Duplicate pending,
confirmed and skipped questions are rejected; the previous pending batch must be
handled first. Just-unknown answers are not immediately reasked. A field asked
three times is deferred until new user information. A tool cannot pack several
marked questions into one question string. Narrative output excludes question marks;
ambiguous references use a single bounded clarification channel.

Tools require decision evidence from the latest message, reject obvious quoted
document evidence, allow faithful normalization of requirement values, and distinguish unknown from skip.
Bare yes with multiple referents is rejected even if the model chooses the wrong
confirmation/acceptance tool. These are focused business-boundary checks, not a
general action validation engine.

## Comparison and limits of evidence

The previous working-tree implementation and its regressions are preserved under
`evals/uc5/baseline/` and `tests/unit/uc5_baseline/`. Its import path was relocated and
formatted; its decision logic was not changed. It is not an alternative production
runtime and has no feature flag. To revert, review/restore the archived adapter and
answer module together with their original imports rather than resetting unrelated
worktree changes.

Run the reproducible comparison:

```bash
.venv/bin/python -m evals.uc5.compare --output evals/uc5/comparison.json
```

It compares six identical synthetic scenarios using disposable SQLite and scripted
FunctionModels: English intake, three numbered Vietnamese answers, React to Vue,
ambiguous Vietnamese yes, Vietnamese review request and invalid specification.
The JSON report includes state/provenance, pending status, accepted change records,
scripted request counts, business tool calls, estimated tokens and local harness time.

Both approaches preserve state correctly in the fact-update, ambiguity and invalid
review scenarios. The previous English review action regex misses the Vietnamese
review request; the scripted tool path prepares it correctly. Request counts vary
by scenario. This demonstrates implementation behavior under supplied decisions,
not live model intent accuracy, provider cost, or network/model latency. There is
insufficient evidence to call tool calling generally faster or more reliable.

Pydantic validates argument shape, not semantic intent. Choosing the correct field,
recognizing a genuinely explicit review/skip/reopen request and mapping numbered
references remain model judgments. Evidence spans and refusal/ambiguity checks
reduce specific errors but cannot prove all intent. Some literal quoted values or
complex negative phrasing may be conservatively rejected. Free prose can still be
misleading, and the question channels constrain formatting rather than proving
linguistic question count. Live multilingual evaluation remains necessary before
making stronger reliability claims. No automatic repair of old transcripts occurs.

## Validation

```bash
.venv/bin/python -m pytest -q tests/unit/ tests/integration/ --tb=short
.venv/bin/python -m app.agents.skill_registry --check
```

Tests disable real model requests and exercise actual #69 domain/persistence with
isolated storage. They cover the requested business scenarios, both chat modes,
OCC/ownership, version immutability, approval exclusion, failure/budget behavior and
UC2/general regressions. PostgreSQL cases require TEST_PG_URL; missing prerequisites
are reported as skips. #68 contracts and #69 persistence are unchanged by this
refactor, and #70 stays frozen.
