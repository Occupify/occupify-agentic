# UC5 #69: state, persistence, context and history

This phase provides durable business state and recovery without LLM calls. It does
not activate UC5 in chat or implement the full UC5 consultation.

## Repository audit

Inspected the actual chat service/router/agent, SQLAlchemy models/repositories/init,
MemoryService, state schemas/TaskProgressManager/ContextCompactor, skill registry,
#68 schemas and examples, CV extraction/subagent/matching paths, and tests.

| Existing component | Finding and reuse |
| --- | --- |
| `ChatSession`, `ChatMessage`, `ChatRepository` | Reuse chat identity, owner checks, history storage. No second chat system. |
| `CurrentUser` | Reuse the authenticated identity supplied by the gateway. Core currently emits `USER`/`ADMIN`; workspace personas are not separate authentication roles. UC5 accepts authenticated `USER`/`ROLE_USER` principals; ownership is bound to the authenticated user ID. Never accept identity from model output or request-body user IDs. |
| #68 `project_requirements.py` | Reuse facts, provenance/status, missing/ambiguous/conflicting observations, clarification questions, specification, and cross-input specification validation. No schema changes. |
| Async SQLAlchemy, JSON, UUID strings, UTC timestamps | Reuse existing persistence conventions. New repository owns commits/rollbacks, like existing repositories. |
| `TaskProgressManager`/`TaskCheckpoint` | Extend manager with keyword-only `commit=False` for one shared UC5 transaction; default behavior remains unchanged. |
| `ChatService` history/context assembly | Future #71 can consume `recover().context` alongside session-scoped history. Current chat behavior is unchanged. |
| `MemoryService` | User-level profile memory is unsuitable as authoritative project state; no UC5 memory records or cross-session fallback. |
| `ContextCompactor` | Unchanged. UC5 recovery ignores old compacted summaries and checkpoints as sources of requirement facts. |
| Skill registry | #68 skills exist and validate. No new skill execution or agent tools. |
| UC2 | CV extraction/document cache, shared subagent skills and job matching exist. No dedicated durable CV-improvement business workflow was found in this checkout. No assumed approval/persistence engine to copy. |

New UC5 components: typed state/read/recovery models and field policy, deterministic
business operations, repository/service, three tables, unit and DB contract tests.

## Files

New:

- `app/features/project_requirements/__init__.py`
- `app/features/project_requirements/schemas.py`
- `app/features/project_requirements/domain.py`
- `app/features/project_requirements/service.py`
- `app/db/repositories/project_requirements.py`
- `tests/unit/test_uc5_domain.py`
- `tests/integration/project_requirements/test_persistence.py`
- `app/features/project_requirements/README.md`

Modified: `app/db/models.py`, `app/state/task_progress.py`.
The pre-existing `.gitignore` edit is preserved.

## State and relationships

`UC5State` holds session/owner IDs, business stage, dictionaries keyed by canonical
field ID for requirements/missing information/ambiguities/conflicts, clarification
progress, current specification version/hash, active approval actor/time, and UTC
update time. `next_action` is derived from stage. `UC5SessionRead` pairs the state
with the DB revision. Revision and specification snapshots are not duplicated in
the authoritative JSON. Stage and current reference live only in that JSON.

- `ChatSession` → zero or one `UC5RequirementSession`: chat FK is also workflow PK.
- Workflow → many `UC5RequirementChange` rows, indexed by session/revision.
- Workflow → many `UC5SpecificationVersion` rows, composite PK `(session_id, version)`.
- Chat → ordinary `TaskCheckpoint` summaries with task type `project_requirements`.

FK cascades preserve the existing chat-deletion lifecycle. History and versions
are append-only through the repository and reject ORM updates. Administrative
raw SQL can bypass ORM guards; recovery recomputes the active snapshot hash and
rejects corruption. These are not database-trigger-enforced audit records.

## Transitions

| From | Accepted action | To |
| --- | --- | --- |
| No workflow | Initialize owning Employer's chat | COLLECTING |
| COLLECTING | Submit validated complete review proposal | REVIEW |
| REVIEW | Explicit Employer revision request | COLLECTING |
| REVIEW | Explicit Employer approval of current version and exact hash | APPROVED |
| REVIEW or APPROVED | Accepted requirement/clarification/observation modification | COLLECTING |

Other transitions fail explicitly. Repeated initialization returns the existing
workflow. A no-op/rejected operation produces no revision, history or snapshot.
APPROVED has no publishing effect. No API or agent tool exposes the approval method.

## Requirement operations and history

`UC5Service` exposes initialize/get/recover, propose_ai, confirm_user, accept_ai,
skip/reopen, record_question/respond, record_issues, prepare_review/request_revision/
approve, history and versions. Every mutation requires the last observed revision.
These are trusted application operations, not a model-writable state patch API.

AI proposals are immediately stored as AI_SUGGESTED/PROPOSED. Only explicit Employer
acceptance confirms them, preserving AI_SUGGESTED provenance. Direct Employer facts
or replacements are USER_PROVIDED/CONFIRMED. Skips are USER_PROVIDED/SKIPPED with
null values. An explicit reopen removes the skip and records missing information;
AI proposals/questions cannot reopen a skip. User confirmation resolves that field's
recorded missing/ambiguity/conflict observations and question progress.

History stores accepted old/new facts including status/provenance, field identity,
operation, revision, time, and actor type/ID. AI proposals have actor `uc5_agent`;
Employer decisions record the authenticated owner. Question/observation and lifecycle
changes are also audited; raw LLM responses and reasoning are never stored.

Field normalization strips whitespace, lowercases, converts whitespace/hyphens to
underscores, and validates dot-separated identifiers (maximum 100 characters).
Examples: `Tech Stack` → `tech_stack`, `payments.method` stays namespaced.
`payment`, `payment_method`, `online_payment` remain distinct. No semantic aliases.

Clarification retains asked count, last typed question and PENDING/ANSWERED/SKIPPED/
UNRESOLVED status per field. Pending duplicates are rejected. An answered/unresolved
field may be asked again as new evidence requires; skipped fields require explicit
reopening. `respond(..., None)` means unresolved, never a fabricated answer or skip.
Accepted question changes are also retained in append-only history.

## Specification versions and approval

Only `prepare_review` creates a snapshot, from COLLECTING. A complete review payload
must have title and description, pass #68 preservation rules, contain no duplicate
facts or unrecorded/invented facts, and retain authoritative skips and missing fields.
The remaining optional sections may be empty; unresolved information is explicit.
This is structural completeness, not an LLM/business-quality evaluation.

Canonical UTF-8 JSON uses sorted keys, fixed separators and SHA-256. Hashing includes
the complete typed specification, including provenance/status. Version numbers are
sequential per workflow; ordinary edits never increment them. Historical snapshots
remain unchanged. Approval records the exact current version/hash and authenticated
owner. Approval does not implicitly confirm proposed individual facts. Any accepted
modification clears the active review reference and approval metadata, while retaining
old versions and approval history. A subsequent review creates the next version.

## Transactions, ownership and recovery

Every repository read checks chat ownership and workflow ownership. Every write
uses this boundary. No operation accepts an owner ID override. Missing/foreign
sessions return the same unavailable error. As with current repositories, use a
request-scoped AsyncSession without unrelated pending writes; writes own its commit.

A conditional `UPDATE ... WHERE revision = expected_revision` acquires the workflow
write before allocating a version. Exactly one competing writer can commit; stale
writes raise `UC5ConcurrentUpdate`. The row update, accepted change history, optional
snapshot insert and checkpoint flush commit together. Any failure rolls back all of
them. The workflow PK also prevents duplicate initialization; racing initializers
may return the existing workflow or an explicit concurrency conflict. Reload and
re-evaluate conflicts; do not blindly repeat an Employer decision.

Checkpoints contain session reference, stage, next action and pending step summary,
never authoritative requirement copies. APPROVED has no pending Employer review.
Recovery checks Employer identity/ownership, loads current UC5 JSON and revision,
loads/verifies the current immutable snapshot when present, and returns typed state,
review snapshot and deterministic concise JSON context. It never trusts a checkpoint,
chat transcript, compacted summary or user-level memory over persisted UC5 state.
Future external LLM context use still needs existing privacy/data-boundary handling.
Durable replay of an interrupted LLM/tool invocation is outside this phase.

## Schema deployment

There is no Alembic/general versioned migration system. `app/db/init.py` uses
`Base.metadata.create_all()` plus targeted PostgreSQL DDL for unrelated existing
columns/extensions. The job-index migration command rebuilds indexed data; it is
not a general schema migration framework.

This change only adds tables and indexes. The existing startup `init_db()` discovers
them through `app.db.models`; no existing table needs alteration. Safest rollout:
back up the database, test this startup against a staging clone, and run one controlled
initializer before enabling consumers. Alternatively apply reviewed SQL DDL generated
from these three SQLAlchemy table definitions before service rollout. Never assume
`create_all()` upgrades an existing table: later UC5 column/constraint changes require
explicit reviewed DDL (or adopting a migration system in a separate change). Keep
application instances from racing initial DDL creation. Tests create a unique PG
schema and clean it up; they never truncate production tables.

## Validation and remaining scope

Final validation (using `.venv/bin/python` because the installed pytest launcher
still references the environment's old absolute path):

```sh
TEST_PG_URL='postgresql+asyncpg://postgres:uc5-test-only@127.0.0.1:55469/uc5_test' .venv/bin/python -m pytest -q tests/unit/ tests/integration/ --cov=app.features.project_requirements --cov=app.db.repositories.project_requirements --cov-report=term-missing
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
.venv/bin/python -m app.agents.skill_registry --check
```

Results: **389 passed, 1 skipped, 7 existing FastStream warnings in 16.60s**;
UC5 coverage **96% (441 statements, 19 missed)**. Ruff lint passed, format passed
(363 Python files), all skills valid. SQLite fixtures time out inside the restricted
sandbox; these final tests passed outside it. PostgreSQL used a disposable pgvector
PostgreSQL 16 container, removed after testing. The unmodified pre-existing
`.gitignore` edit has an EOF whitespace warning from global `git diff --check`;
the implementation diff passes whitespace checks.

DB contracts run on both file-backed SQLite (foreign keys enabled) and PostgreSQL 16 with isolated schemas,
including concurrent writes/version allocation, initialization races, engine restart,
state/history/snapshot/checkpoint rollback, immutable snapshots, and corrupt-hash
recovery. Tests globally disable real LLM model requests.

Known limits: authentication follows the existing trusted gateway `CurrentUser`
contract; #71 must verify explicit Employer actions and role delivery before calling
decision methods. No live API, chat activation, tool replay, or separate memory system
is provided. History/version retrieval is currently unpaginated for the MVP.

Deferred: #71 live HITL and conversational orchestration/adapters; #72 subsequent UC5
work (its exact issue scope was not available from the connected GitHub lookup);
#70 remains frozen, with no Core drafts, Project/Job creation or publishing work.
No push, PR or merge is performed by this phase.

## Ticket #71: semantic chat activation

The chat service now uses `app/features/chat/intent_router.py`, a tool-free
Pydantic AI agent with a validated `IntentDecision`, instead of `should_activate()`
and English activation regexes. Normal authenticated accounts use `USER` or
`ROLE_USER`. Both streaming and non-streaming turns share the same routing and
dispatch helpers, after chat validation, session ownership checks and the existing
session lock. An ordinary ChatSession can be created by normal chat preparation;
no UC5 business state is initialized until the route has passed validation and
authorization. This change does not modify #69 business persistence.

| Routing outcome | Application behavior |
| --- | --- |
| `uc5` | Check the authenticated user role, then invoke the UC5 orchestrator. |
| `uc2_cv` | Preserve the existing general Chat Agent path for CV review/improvement. |
| `general` | Preserve the same Chat Agent and tools for greetings, advice, questions and job/project searches. |
| `ambiguous` | Save/display one clarification question as ordinary chat; do not initialize UC5. |

For every continuation, an existing UC5 row in the owned session takes precedence:
short answers such as `Có`, `yes`, `Vue`, or `Bỏ qua` go directly to UC5 without
another classification. The UC5 service still recovers and validates authoritative
state and ownership. Start a new chat to leave that consultation. Routing cannot
approve, publish, accept suggestions or patch requirements.

For other sessions, the classifier receives the cleaned latest message, attachment
presence, and at most six recent owned display messages (1,000 characters each,
in chronological order). It does not receive client Context, document contents,
tool payloads, compacted summaries or global user memory. This lets short CV or
career answers use the relevant conversation without treating attachments or
quoted instructions as application commands. An initial greeting can be followed
by a natural Vietnamese or English project idea. Explicit topic changes can be
classified on later non-UC5 turns. Raw prompts and answers are not logged by the
router; `chat.route_selected` records intent and `semantic`/`session_affinity` source.

UC2 currently has no separate persisted CV–JD improvement workflow in this checkout.
PDF extraction/privacy processing remains in ChatService, and the general agent's
prompt handles CV review. `match_jobs_for_cv` remains UC4 and is routed as general
chat so the agent can select that tool. The semantic UC2 label does not claim that
a new UC2 pipeline has been implemented.

The classifier uses the shared model settings (`thinking=False`, configured
timeout), one output-validation retry and a two-request usage limit. Invalid
structured output or provider failure returns `CHAT_ROUTING_FAILED`, without
starting UC5 or falling back to a guessed route. Classification usage is added to
chat token counts. Ambiguity replies retain model-message history and follow the
existing chat persistence and completed-message replay behavior. State and chat
storage remain separate transactions, as before; this is not exactly-once execution.

Tests in `tests/unit/test_chat_intent_routing.py` use scripted FunctionModel/TestModel
outputs with real Pydantic validation and chat dispatch. They cover Vietnamese and
English inputs, CV/project disambiguation, mixed/ambiguous requests, both chat modes,
short replies and recovery, owner/role checks, context bounds, invalid output,
provider failures, and no UC5 state on ambiguity/failure. These deterministic tests
verify contracts and routing behavior; live model classification quality still
requires provider evaluation. Existing UC5 internal decision handling is outside
this activation change. No Core creation or publishing is introduced.

### Current #71 experiment: agent-driven tools

The earlier regex/action-interpreter approach is now archived under
`evals/uc5/baseline/` for comparison only. Production uses `agent.py`, `tools.py`
and a thin `orchestrator.py` chat adapter. There is no production `answers.py`
or `AnswerInterpretation` path. Global semantic routing above remains intact.

See [the runtime and comparison notes](../../../evals/uc5/runtime.md)
for tool mappings, limits, approval boundaries, remaining risks and validation.
The archived implementation is never imported by production modules.

The agent exposes ten sequential tools: read state, confirm/respond, propose,
accept a suggestion, skip, reopen, record issues, record a clarification question,
consult analysis/clarification skills, and prepare review through the builder.
Each write derives identity/session from server context, verifies the current
revision against the turn's revision, and delegates domain/state/history/checkpoint
writes to UC5Service. A stale revision stops further changes; no stale confirmation
is silently retried. Decisions require evidence from the latest user message;
values may be normalized or paraphrased and are not matched as substrings of evidence.
Evidence must still be quoted from the latest user message. The agent remains
responsible for interpreting its meaning; citation checks do not prove semantic
correctness. No approval, SQL, HTTP or Core publishing tool is registered.

`UC5_MAX_REQUESTS_PER_TURN=8` and `UC5_MAX_TOOL_CALLS_PER_TURN=20` bound the primary
agent and nested skills through shared Pydantic AI usage limits. At most three
questions are recorded/presented per turn. Unknown answers, repeated mutations and
duplicate pending questions receive focused error outcomes. Budget/model failure
preserves separately committed progress and tells the user to reload. Review uses
the exact saved version/hash; approval remains only the authenticated API action.
State and chat messages still commit separately, without exactly-once guarantees.

The [comparison harness and report](../../../evals/uc5/README.md) are available in
a non-ignored path. Scripted results do not establish live intent accuracy or lower
provider latency/cost. The same test run covers UC2/general routing, both chat modes,
OCC/ownership, numbered/short replies, review/approval boundaries and execution limits.
Pre-existing unrelated changes are preserved; #68/#69 contracts are not changed by
this refactor and #70 remains frozen.
