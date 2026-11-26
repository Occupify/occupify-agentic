"""Small UC5 tool boundary. Identity and optimistic revision are server-owned."""

import inspect
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import wraps
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator
from pydantic_ai import RunContext, capture_run_messages
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.usage import RunUsage, UsageLimits

from app.agents.deps import AgentDeps
from app.agents.subagent import create_skill_agent
from app.core.config import get_settings
from app.core.logging import log_context, log_step
from app.db.repositories.project_requirements import UC5ConcurrentUpdate
from app.features.project_requirements.diagnostics import record_evidence, record_model_messages
from app.features.project_requirements.schemas import UC5SessionRead, normalize_field_id
from app.features.project_requirements.service import UC5Service
from app.features.project_requirements.verifier import MutationEvidence
from app.llm.glm import get_model_settings
from app.skill_schemas.project_requirements import (
    ClarificationInput,
    ClarificationQuestion,
    ClarificationResult,
    MissingRequirement,
    RequirementAmbiguity,
    RequirementAnalysisInput,
    RequirementAnalysisResult,
    RequirementConflict,
    RequirementStatus,
    SpecificationBuilderInput,
    SpecificationBuilderResult,
    validate_clarification_result,
    validate_requirement_analysis_result,
    validate_specification_builder_result,
)


@dataclass
class UC5Turn:
    agent: AgentDeps
    service: UC5Service
    message: str
    revision: int
    limits: UsageLimits
    displayed: str = ""
    usage: RunUsage = field(default_factory=RunUsage)
    asked_fields: list[str] = field(default_factory=list)
    unresolved_fields: set[str] = field(default_factory=set)
    attempted: set[str] = field(default_factory=set)
    skill_cache: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    stale: bool = False
    review_requested: bool = False
    run_id: str = ""
    correlation_id: str = ""
    mutations: list[MutationEvidence] = field(default_factory=list)
    acknowledged: list[int] = field(default_factory=list)
    output_completed: bool = False
    tool_state_consistent: bool = True

    @property
    def session_id(self) -> str:
        assert self.agent.session_id
        return self.agent.session_id

    async def current(self) -> UC5SessionRead:
        current = await self.service.get_state(self.session_id)
        if self.stale or current.revision != self.revision:
            self.stale = True
            raise UC5ConcurrentUpdate(
                "Requirements changed concurrently. Stop and reload before making another decision."
            )
        return current


def _failure(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


def _safe_tool_arguments(name: str, arguments: dict[str, Any]) -> dict[str, str]:
    """Return only allowlisted, non-content tool identifiers for diagnostic logs."""
    safe: dict[str, str] = {}
    field_id = arguments.get("field_id")
    if field_id is None and name == "record_clarification_question":
        question = arguments.get("question")
        field_id = getattr(question, "field_id", None)
        if field_id is None and isinstance(question, dict):
            field_id = question.get("field_id")
    if isinstance(field_id, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", field_id):
        safe["field_id"] = field_id
    skill = arguments.get("skill")
    if skill in {"analyze-project-requirements", "design-clarification-questions"}:
        safe["skill"] = skill
    return safe


def traced_tool(tool: Callable[..., Awaitable[dict[str, Any]]]):
    """Wrap a UC5 business tool with content-free start/result/error events."""
    name = tool.__name__

    @wraps(tool)
    async def wrapped(ctx: RunContext[UC5Turn], *args: Any, **kwargs: Any) -> dict[str, Any]:
        with log_context(tool_invocation_id=str(uuid.uuid4())):
            return await invoke(ctx, *args, **kwargs)

    async def invoke(ctx: RunContext[UC5Turn], *args: Any, **kwargs: Any) -> dict[str, Any]:
        bound = inspect.signature(tool).bind_partial(ctx, *args, **kwargs)
        arguments = dict(bound.arguments)
        arguments.pop("ctx", None)
        safe_arguments = _safe_tool_arguments(name, arguments)
        turn = ctx.deps
        revision_before = turn.revision
        started = time.perf_counter()
        log_step(
            "uc5.tool.started",
            correlation_id=turn.correlation_id,
            tool=name,
            safe_arguments=safe_arguments,
            revision_before=revision_before,
        )
        record_evidence("uc5.tool.arguments", tool=name, arguments=arguments)
        try:
            result = await tool(ctx, *args, **kwargs)
        except Exception as exc:
            record_evidence("uc5.tool.error", tool=name, error_type=type(exc).__name__)
            log_step(
                "uc5.tool.error",
                correlation_id=turn.correlation_id,
                tool=name,
                safe_arguments=safe_arguments,
                revision_before=revision_before,
                revision_after=turn.revision,
                error_type=type(exc).__name__,
                latency_ms=int((time.perf_counter() - started) * 1000),
            )
            raise
        ok = not isinstance(result, dict) or result.get("ok", True) is not False
        # Error messages can contain raw validator/provider diagnostics. Retain
        # typed outcome codes, but never send exception-derived messages to sinks.
        evidence_result = result if ok else {k: v for k, v in result.items() if k != "message"}
        record_evidence("uc5.tool.result", tool=name, result=evidence_result)
        code = result.get("code") if isinstance(result, dict) else None
        log_step(
            "uc5.tool.result",
            correlation_id=turn.correlation_id,
            tool=name,
            safe_arguments=safe_arguments,
            ok=ok,
            result_code=code
            if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", code)
            else None,
            revision_before=revision_before,
            revision_after=turn.revision,
            latency_ms=int((time.perf_counter() - started) * 1000),
        )
        return result

    return wrapped


def _decode_object_argument(value: Any) -> Any:
    """GLM may JSON-encode nested tool objects. Decode once, then validate normally."""
    return json.loads(value) if isinstance(value, str) else value


def _bare_reply(text: str) -> bool:
    return text.strip().casefold().rstrip(".! ") in {
        "yes",
        "no",
        "ok",
        "okay",
        "có",
        "không",
        "đồng ý",
    }


def _evidence(turn: UC5Turn, evidence: str) -> None:
    """Require an actual latest-message span, outside obvious quoted documents."""
    # Deliberately no semantic intent classification here. That belongs to the agent.
    text = turn.message
    for opener, closer in (("```", "```"), ('"', '"'), ("“", "”")):
        while opener in text:
            before, _, rest = text.partition(opener)
            if closer not in rest:
                break
            _, _, after = rest.partition(closer)
            text = before + " " + after
    text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(">"))
    text = re.sub(r"(?<!\w)'[^']*'(?!\w)", " ", text)
    if not evidence.strip() or evidence not in text:
        raise ValueError(
            "Cite an exact explicit decision from the latest user message, outside quoted documents. Ask for clarification if uncertain."
        )


async def _mutate(
    turn: UC5Turn,
    operation: str,
    arguments: dict[str, Any],
    apply: Callable[[int], Awaitable[UC5SessionRead]],
) -> dict[str, Any]:
    key = operation + json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)
    if key in turn.attempted:
        return _failure(
            "ALREADY_ATTEMPTED", "This mutation was already attempted this turn. Do not repeat it."
        )
    turn.attempted.add(key)
    revision_before = turn.revision
    field_id = arguments.get("field", arguments.get("field_id"))
    safe_field_id = (
        field_id
        if isinstance(field_id, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", field_id)
        else None
    )
    try:
        await turn.current()
        updated = await apply(turn.revision)
        turn.acknowledged.append(updated.revision)
        if operation in {"confirm", "propose"}:
            canonical = normalize_field_id(arguments["field"])
            expected_value = arguments["value"]
            fact = updated.state.requirements.get(canonical)
            if expected_value is None:
                progress = updated.state.clarification.get(canonical)
                matches = progress is not None and progress.status.value == "UNRESOLVED"
            else:
                matches = fact is not None and fact.value == expected_value
            turn.tool_state_consistent = turn.tool_state_consistent and matches
        turn.revision = updated.revision
        log_step(
            "uc5.mutation.committed",
            correlation_id=turn.correlation_id,
            mutation=operation,
            field_id=safe_field_id,
            revision_before=revision_before,
            revision_after=updated.revision,
            stage=updated.state.stage.value,
        )
        return {"ok": True, "revision": updated.revision, "stage": updated.state.stage.value}
    except UC5ConcurrentUpdate as exc:
        turn.stale = True
        log_step(
            "uc5.mutation.rejected",
            correlation_id=turn.correlation_id,
            mutation=operation,
            field_id=safe_field_id,
            revision_before=revision_before,
            revision_after=turn.revision,
            error_type=type(exc).__name__,
            error_code="STALE_REVISION",
        )
        return _failure("STALE_REVISION", str(exc))
    except ValueError as exc:
        log_step(
            "uc5.mutation.rejected",
            correlation_id=turn.correlation_id,
            mutation=operation,
            field_id=safe_field_id,
            revision_before=revision_before,
            revision_after=turn.revision,
            error_type=type(exc).__name__,
            error_code="DOMAIN_REJECTED",
        )
        return _failure("DOMAIN_REJECTED", str(exc))


async def read_requirements(ctx: RunContext[UC5Turn]) -> dict[str, Any]:
    """Read authoritative requirements and current review. Never reconstruct state from chat."""
    recovered = await ctx.deps.service.recover(ctx.deps.session_id)
    if recovered.workflow.revision != ctx.deps.revision:
        ctx.deps.stale = True
    return {
        "workflow": recovered.workflow.model_dump(mode="json"),
        "specification": recovered.specification.model_dump(mode="json")
        if recovered.specification
        else None,
        "must_stop": ctx.deps.stale,
    }


async def confirm_requirement(
    ctx: RunContext[UC5Turn],
    field_id: str,
    value: str | None,
    evidence: str,
) -> dict[str, Any]:
    """Record an explicit user fact or replacement, preserving its meaning.

    Value may normalize or paraphrase the user's statement; it need not be a
    substring of evidence. Evidence must still cite the actual latest user message.

    Use pending question/display order to resolve short or numbered answers. Never
    guess an ambiguous field or cite AI text as evidence. A null value means the user
    doesn't know an answer to a pending question; it NEVER means skip or acceptance.
    Use accept_suggestion for explicit acceptance of an AI proposal, preserving provenance.
    """
    turn = ctx.deps
    try:
        _evidence(turn, evidence)
        field_id = normalize_field_id(field_id)
        if value and any(
            term in value.casefold()
            for term in ("chưa biết", "không biết", "don't know", "do not know", "not sure")
        ):
            raise ValueError(
                "An unknown answer is unresolved, not a confirmed value. Use null for a pending question."
            )
        current = await turn.current()
        if _bare_reply(turn.message):
            referents = {
                f for f, p in current.state.clarification.items() if p.status.value == "PENDING"
            }
            referents |= {
                f
                for f, fact in current.state.requirements.items()
                if fact.status == RequirementStatus.PROPOSED
            }
            if referents != {field_id}:
                raise ValueError(
                    "This short reply has multiple possible referents. Ask which field or suggestion the user means."
                )
        pending = current.state.clarification.get(field_id)
        is_pending = pending and pending.status.value == "PENDING"
        if value is None and not is_pending:
            return _failure(
                "NO_PENDING_QUESTION",
                "No pending question for this unknown answer. Do not invent a requirement value.",
            )
        method = turn.service.respond if is_pending else turn.service.confirm_user
        result = await _mutate(
            turn,
            "confirm",
            {"field": field_id, "value": value},
            lambda revision: method(turn.session_id, revision, field_id, value),
        )
        if result["ok"] and value is None:
            turn.unresolved_fields.add(field_id)
        return result
    except UC5ConcurrentUpdate as exc:
        return _failure("STALE_REVISION", str(exc))
    except ValueError as exc:
        return _failure("INVALID_USER_DECISION", str(exc))


async def propose_requirement(
    ctx: RunContext[UC5Turn], field_id: str, value: str
) -> dict[str, Any]:
    """Store a concrete optional AI suggestion as AI_SUGGESTED/PROPOSED.

    Never propose tasks like 'Define the goal'; record missing information instead.
    Domain rules forbid replacing a confirmed or skipped field with an AI proposal.
    """
    turn = ctx.deps
    return await _mutate(
        turn,
        "propose",
        {"field": field_id, "value": value},
        lambda revision: turn.service.propose_ai(turn.session_id, revision, field_id, value),
    )


async def accept_suggestion(
    ctx: RunContext[UC5Turn], field_id: str, evidence: str
) -> dict[str, Any]:
    """Accept ONE explicitly identified AI suggestion through a latest user decision.

    Bare yes with multiple suggestions/questions is ambiguous: ask which one.
    This NEVER approves a specification. Do not call for refusals or unknown answers.
    """
    turn = ctx.deps
    try:
        _evidence(turn, evidence)
        if any(
            term in evidence.casefold().split()
            for term in ("không", "chưa", "đừng", "not", "no", "reject", "don't")
        ):
            raise ValueError(
                "This evidence contains a refusal or uncertainty. Do not accept it as a positive decision."
            )
        field_id = normalize_field_id(field_id)
        state = (await turn.current()).state
        proposal = state.requirements.get(field_id)
        proposals = [
            f for f in state.requirements.values() if f.status == RequirementStatus.PROPOSED
        ]
        pending = [f for f, p in state.clarification.items() if p.status.value == "PENDING"]
        if (
            proposal
            and proposal.status == RequirementStatus.PROPOSED
            and proposal.value not in evidence
            and field_id not in evidence
        ):
            if (
                not _bare_reply(turn.message)
                or len(proposals) != 1
                or any(f != field_id for f in pending)
                or proposal.value not in turn.displayed
            ):
                raise ValueError("Acceptance does not identify a unique suggestion. Ask which one.")
        return await _mutate(
            turn,
            "accept",
            {"field": field_id},
            lambda revision: turn.service.accept_ai(turn.session_id, revision, field_id),
        )
    except UC5ConcurrentUpdate as exc:
        return _failure("STALE_REVISION", str(exc))
    except ValueError as exc:
        return _failure("INVALID_USER_DECISION", str(exc))


async def skip_requirement(
    ctx: RunContext[UC5Turn], field_id: str, evidence: str
) -> dict[str, Any]:
    """Explicit user skip only. 'I don't know' is unresolved, not a request to skip."""
    turn = ctx.deps
    try:
        _evidence(turn, evidence)
        if _bare_reply(turn.message):
            raise ValueError("A bare acknowledgment is not an explicit skip request.")
        if any(
            term in evidence.casefold()
            for term in ("chưa biết", "không biết", "don't know", "do not know", "not sure")
        ):
            raise ValueError("Unknown is unresolved, not an explicit skip.")
    except ValueError as exc:
        return _failure("INVALID_USER_DECISION", str(exc))
    return await _mutate(
        turn,
        "skip",
        {"field": field_id},
        lambda revision: turn.service.skip(turn.session_id, revision, field_id),
    )


async def reopen_requirement(
    ctx: RunContext[UC5Turn], field_id: str, evidence: str
) -> dict[str, Any]:
    """Reopen a skipped field only on an explicit latest user request to discuss it again."""
    turn = ctx.deps
    try:
        _evidence(turn, evidence)
        if _bare_reply(turn.message):
            raise ValueError("A bare acknowledgment is not an explicit reopen request.")
    except ValueError as exc:
        return _failure("INVALID_USER_DECISION", str(exc))
    return await _mutate(
        turn,
        "reopen",
        {"field": field_id},
        lambda revision: turn.service.reopen(turn.session_id, revision, field_id),
    )


async def record_requirement_issue(
    ctx: RunContext[UC5Turn],
    field_id: str,
    missing: Annotated[MissingRequirement, BeforeValidator(_decode_object_argument)] | None = None,
    ambiguity: Annotated[RequirementAmbiguity, BeforeValidator(_decode_object_argument)]
    | None = None,
    conflict: Annotated[RequirementConflict, BeforeValidator(_decode_object_argument)]
    | None = None,
) -> dict[str, Any]:
    """Record analysis observations, not facts. Supply all active issues for this field.

    Unspecified issue types are cleared by the existing domain operation. Preserve
    relevant issues rather than accidentally clearing them. Skipped fields stay skipped.
    """
    turn = ctx.deps
    return await _mutate(
        turn,
        "issue",
        {"field": field_id, "missing": missing, "ambiguity": ambiguity, "conflict": conflict},
        lambda revision: turn.service.record_issues(
            turn.session_id, revision, field_id, missing, ambiguity, conflict
        ),
    )


async def record_clarification_question(
    ctx: RunContext[UC5Turn],
    question: Annotated[ClarificationQuestion, BeforeValidator(_decode_object_argument)],
) -> dict[str, Any]:
    """Persist one useful question; the server presents it with its actual order.

    Maximum three questions per turn. Do not ask duplicate pending, confirmed or
    skipped fields. Resolve the existing batch first. Do not immediately repeat an
    unknown answer or keep reopening a question without new evidence.
    """
    turn = ctx.deps
    try:
        if len(turn.asked_fields) >= 3:
            return _failure("QUESTION_LIMIT", "Three questions are already recorded for this turn.")
        if "\n" in question.question or sum(question.question.count(c) for c in "?？") > 1:
            return _failure(
                "INVALID_QUESTION", "Record one concise question per tool call, not a packed list."
            )
        state = (await turn.current()).state
        if question.field_id in turn.unresolved_fields:
            return _failure(
                "UNRESOLVED_THIS_TURN", "The user doesn't know this answer. Leave it unresolved."
            )
        if any(
            p.status.value == "PENDING" and f not in turn.asked_fields
            for f, p in state.clarification.items()
        ):
            return _failure(
                "PENDING_QUESTIONS",
                "Handle the previous pending questions before starting another batch.",
            )
        previous = state.clarification.get(question.field_id)
        if previous and previous.asked_count >= 3:
            return _failure(
                "QUESTION_DEFERRED",
                "This field was asked repeatedly. Leave it unresolved until new user information.",
            )
        validate_clarification_result(
            ClarificationInput(requirements=list(state.requirements.values())),
            ClarificationResult(questions=[question]),
        )
        result = await _mutate(
            turn,
            "question",
            question.model_dump(),
            lambda revision: turn.service.record_question(turn.session_id, revision, question),
        )
        if result["ok"]:
            turn.asked_fields.append(question.field_id)
        return result
    except UC5ConcurrentUpdate as exc:
        return _failure("STALE_REVISION", str(exc))
    except ValueError as exc:
        return _failure("INVALID_QUESTION", str(exc))


async def _skill(
    turn: UC5Turn, name: str, data: Any, output_type: type, validate: Callable
) -> dict[str, Any]:
    key = (name, turn.revision)
    if key in turn.skill_cache:
        return turn.skill_cache[key]
    run_id = str(uuid.uuid4())
    started = time.perf_counter()
    before_usage = _usage_counts(turn.usage)
    model = get_settings().GLM_MODEL
    try:
        with log_context(
            trace_id=turn.correlation_id,
            correlation_id=turn.correlation_id,
            run_id=run_id,
            parent_run_id=turn.run_id,
            agent_role=f"skill:{name}",
            use_case="uc5",
            session_id=None,
            user_id=None,
        ):
            log_step(
                "uc5.model_call.started",
                correlation_id=turn.correlation_id,
                run_id=run_id,
                parent_run_id=turn.run_id,
                agent_role=f"skill:{name}",
                model=model,
            )
            record_evidence("uc5.skill.arguments", skill=name, arguments=data)
            # Fresh SDK capture context: do not share the primary run's first-run
            # collector. Preserve retry feedback/partial history even on failure.
            with capture_run_messages() as captured_messages:
                try:
                    result = await create_skill_agent(
                        name, model_settings=get_model_settings()
                    ).run(
                        data.model_dump_json(),
                        deps=turn.agent,
                        usage=turn.usage,
                        usage_limits=turn.limits,
                        run_id=run_id,
                        conversation_id=turn.correlation_id,
                        metadata={
                            "correlation_id": turn.correlation_id,
                            "parent_run_id": turn.run_id,
                            **(
                                {
                                    "case_id": turn.agent.case_id,
                                    "case_run_id": turn.agent.case_run_id,
                                }
                                if turn.agent.case_id
                                else {}
                            ),
                        },
                    )
                finally:
                    record_model_messages(captured_messages)
            output = output_type.model_validate(result.output.model_dump())
            validate(data, output)
            record_evidence("uc5.skill.result", skill=name, result=output)
            answer = {"ok": True, "result": output.model_dump(mode="json")}
            after_usage = _usage_counts(turn.usage)
            log_step(
                "uc5.model_call.completed",
                correlation_id=turn.correlation_id,
                run_id=run_id,
                parent_run_id=turn.run_id,
                agent_role=f"skill:{name}",
                model=model,
                usage_scope="nested_delta",
                requests=after_usage[0] - before_usage[0],
                tokens_in=after_usage[1] - before_usage[1],
                tokens_out=after_usage[2] - before_usage[2],
                latency_ms=int((time.perf_counter() - started) * 1000),
            )
    except Exception as exc:
        after_usage = _usage_counts(turn.usage)
        with log_context(
            trace_id=turn.correlation_id,
            correlation_id=turn.correlation_id,
            run_id=run_id,
            parent_run_id=turn.run_id,
            agent_role=f"skill:{name}",
            use_case="uc5",
            session_id=None,
            user_id=None,
        ):
            record_evidence("uc5.skill.error", skill=name, error_type=type(exc).__name__)
            log_step(
                "uc5.model_call.failed",
                correlation_id=turn.correlation_id,
                run_id=run_id,
                parent_run_id=turn.run_id,
                agent_role=f"skill:{name}",
                model=model,
                error_type=type(exc).__name__,
                status_code=getattr(exc, "status_code", None)
                if isinstance(getattr(exc, "status_code", None), int)
                else None,
                usage_scope="nested_delta",
                requests=after_usage[0] - before_usage[0],
                tokens_in=after_usage[1] - before_usage[1],
                tokens_out=after_usage[2] - before_usage[2],
                latency_ms=int((time.perf_counter() - started) * 1000),
            )
        if not isinstance(exc, (ValueError, UnexpectedModelBehavior)):
            raise
        answer = _failure("INVALID_SKILL_OUTPUT", str(exc)[:500])
    turn.skill_cache[key] = answer
    return answer


def _usage_counts(usage: RunUsage) -> tuple[int, int, int]:
    return (
        int(usage.requests or 0),
        int(usage.input_tokens or 0),
        int(usage.output_tokens or 0),
    )


async def consult_requirement_skill(
    ctx: RunContext[UC5Turn],
    skill: Literal["analyze-project-requirements", "design-clarification-questions"],
) -> dict[str, Any]:
    """Run a registered #68 skill on authoritative context. Returns validated proposals only.

    Use business tools to persist grounded facts, suggestions, observations or questions.
    Never treat an analysis suggestion as user acceptance. Do not analyze again just
    to reinterpret answers already recorded through business tools.
    """
    turn = ctx.deps
    try:
        state = (await turn.current()).state
    except UC5ConcurrentUpdate as exc:
        return _failure("STALE_REVISION", str(exc))
    if skill == "analyze-project-requirements":
        data = RequirementAnalysisInput(
            project_idea=turn.message,
            existing_requirements=list(state.requirements.values()),
            skipped_fields=[
                f.field_id
                for f in state.requirements.values()
                if f.status == RequirementStatus.SKIPPED
            ],
        )
        return await _skill(
            turn, skill, data, RequirementAnalysisResult, validate_requirement_analysis_result
        )
    data = ClarificationInput(
        requirements=list(state.requirements.values()),
        missing_fields=list(state.missing_fields.values()),
        ambiguities=list(state.ambiguities.values()),
        conflicts=list(state.conflicts.values()),
    )
    return await _skill(turn, skill, data, ClarificationResult, validate_clarification_result)


async def prepare_specification_review(
    ctx: RunContext[UC5Turn], request_text: str
) -> dict[str, Any]:
    """ONLY after the user explicitly requests to see/review a specification NOW.

    Cite that exact latest-message request. Never call because requirements seem
    complete, on a vague yes, or because a skill/document suggests generating a spec.
    Builds and validates through #68, prepares through #69, returns the exact saved
    snapshot. This cannot approve, publish, or create a Core Project/Job.
    """
    turn = ctx.deps
    try:
        _evidence(turn, request_text)
        if _bare_reply(turn.message):
            raise ValueError(
                "A bare acknowledgment does not explicitly request a specification review."
            )
        current = await turn.current()
        recovery = await turn.service.recover(turn.session_id)
        if recovery.specification:
            turn.review_requested = True
            return {
                "ok": True,
                "revision": current.revision,
                "specification": recovery.specification.model_dump(mode="json"),
            }
        state = current.state
        essentials = [
            field_id
            for field_id in ("title", "description")
            if field_id not in state.requirements
            or state.requirements[field_id].status == RequirementStatus.SKIPPED
        ]
        if essentials:
            return {
                **_failure(
                    "MISSING_REVIEW_ESSENTIALS",
                    "A valid review needs authoritative title and description facts. Ask only for the missing essentials. Do not invent them or copy old chat into state without a latest user decision.",
                ),
                "fields": essentials,
            }
        data = SpecificationBuilderInput(
            requirements=list(state.requirements.values()),
            missing_fields=list(state.missing_fields.values()),
            skipped_fields=[
                f.field_id
                for f in state.requirements.values()
                if f.status == RequirementStatus.SKIPPED
            ],
        )
        proposal = await _skill(
            turn,
            "build-project-specification",
            data,
            SpecificationBuilderResult,
            validate_specification_builder_result,
        )
        if not proposal["ok"]:
            return proposal
        specification = SpecificationBuilderResult.model_validate(proposal["result"]).specification
        result = await _mutate(
            turn,
            "review",
            {"revision": current.revision},
            lambda revision: turn.service.prepare_review(turn.session_id, revision, specification),
        )
        if result["ok"]:
            turn.review_requested = True
            snapshot = (await turn.service.recover(turn.session_id)).specification
            result["specification"] = snapshot.model_dump(mode="json")
        return result
    except UC5ConcurrentUpdate as exc:
        return _failure("STALE_REVISION", str(exc))
    except ValueError as exc:
        return _failure("INVALID_REVIEW_REQUEST", str(exc))
