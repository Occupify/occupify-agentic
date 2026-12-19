import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from pydantic_ai import Agent, _agent_graph, capture_run_messages
from pydantic_ai.exceptions import (
    ContentFilterError,
    ModelContextWindowExceededError,
    ModelHTTPError,
    ModelRequestTimeout,
    ModelTimeoutError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    repair_messages,
)
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RunUsage, UsageLimits

from app.agents.budget import BudgetExceeded, HarnessStop
from app.agents.capture import record_captured_request
from app.agents.deps import AgentDeps
from app.core.config import get_settings
from app.core.errors import (
    AppError,
    ChatContextFullError,
    ContentFilteredError,
    LlmUnavailableError,
)
from app.core.log_sanitize import (
    sanitize_payload_preview,
    sanitize_text,
    sanitize_tool_args,
    sanitize_tool_output,
    should_include_dev_payloads,
)
from app.core.logging import _context, bind_context, get_current_context, log_step
from app.core.pricing import calculate_token_cost
from app.db.repositories.runs import RunRepository
from app.llm.glm import get_model_settings


@dataclass
class AgentRunOutput:
    output: Any
    user_model_messages: list[Any]
    assistant_model_messages: list[Any]
    tokens_in: int
    tokens_out: int
    run_id: str
    model: str
    latency_ms: int
    cost_usd: float = 0.0
    cost_vnd: float = 0.0


@dataclass
class AgentStreamMeta:
    run_id: str
    model: str
    trace_id: str


@dataclass
class AgentStreamDelta:
    content: str


@dataclass
class AgentStreamDone:
    output: str
    user_model_messages: list[Any]
    assistant_model_messages: list[Any]
    tokens_in: int
    tokens_out: int
    latency_ms: int
    run_id: str
    model: str
    cost_usd: float = 0.0
    cost_vnd: float = 0.0


@dataclass
class _RunContext:
    run_id: str
    trace_id: str
    model_name: str
    validated_history: list[Any]
    steps_log: list[dict[str, Any]]
    usage_limits: UsageLimits
    model_settings: ModelSettings
    start_time: float

    def record_step(self, event: str, level: int = logging.INFO, **fields: Any) -> None:
        step_entry = {
            "event": event,
            "ts": time.time(),
            "level": logging.getLevelName(level),
            **fields,
        }
        self.steps_log.append(step_entry)
        log_step(event, level=level, **fields)


def _extract_usage_from_messages(messages: list[Any]) -> RunUsage | None:
    run_usage = RunUsage()
    found = False
    for m in messages:
        req_usage = getattr(m, "usage", None)
        if req_usage is not None:
            found = True
            run_usage.incr(req_usage)
            run_usage.requests += 1
    return run_usage if found else None


def _extract_usage_fields(usage: Any, model_name: str) -> dict[str, Any]:
    if usage is None:
        return {
            "model": model_name,
            "tokens_in": 0,
            "tokens_out": 0,
            "tokens_cached": 0,
            "tokens_reasoning": 0,
            "tokens_total": 0,
            "requests": 0,
            "tokens_known": False,
            "cost_usd": 0.0,
            "cost_vnd": 0.0,
        }
    tokens_in = getattr(usage, "input_tokens", 0) or 0
    tokens_cached = getattr(usage, "cache_read_tokens", 0) or 0
    tokens_out = getattr(usage, "output_tokens", 0) or 0
    tokens_reasoning = getattr(usage, "output_reasoning_tokens", 0) or 0
    tokens_total = tokens_in + tokens_out
    requests = getattr(usage, "requests", 0) or 0
    cost_data = calculate_token_cost(model_name, tokens_in, tokens_out, tokens_cached)
    return {
        "model": model_name,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens_cached": tokens_cached,
        "tokens_reasoning": tokens_reasoning,
        "tokens_total": tokens_total,
        "requests": requests,
        "tokens_known": True,
        "cost_usd": cost_data["cost_usd"],
        "cost_vnd": cost_data["cost_vnd"],
        "pricing_rate": cost_data["pricing_rate"],
    }


def _map_llm_exception(exc: Exception) -> AppError:
    if isinstance(exc, ModelContextWindowExceededError):
        return ChatContextFullError()
    if isinstance(exc, ContentFilterError):
        return ContentFilteredError()
    if isinstance(exc, UsageLimitExceeded):
        return AppError(
            429, "Failed to complete: agent exceeded maximum request limit.", "LLM_USAGE_LIMIT"
        )
    if isinstance(exc, UnexpectedModelBehavior):
        msg = str(exc).lower()
        if (
            "context_window" in msg
            or "model_context_window_exceeded" in msg
            or "exceeded before any response was generated" in msg
            or ("token limit" in msg and "exceeded before" in msg)
            or "finish reason length" in msg
        ):
            return ChatContextFullError()
    if isinstance(exc, ModelHTTPError):
        code_str = ""
        msg_str = ""
        if isinstance(exc.body, dict):
            code_str = str(exc.body.get("code", "")).strip()
            msg_str = str(exc.body.get("message", "")).lower()
        elif isinstance(exc.body, str):
            msg_str = exc.body.lower()

        if exc.status_code == 400 and (
            code_str == "1261"
            or "context_window" in msg_str
            or "model_context_window_exceeded" in msg_str
        ):
            return ChatContextFullError()
        if exc.status_code == 400 and (code_str == "1301" or "sensitive" in msg_str):
            return ContentFilteredError()
        return LlmUnavailableError("Failed to reach the AI model. Please try again.")

    if isinstance(
        exc, (ModelTimeoutError, ModelRequestTimeout, TimeoutError, asyncio.TimeoutError)
    ):
        return LlmUnavailableError(
            "Failed to reach the AI model: request timed out. Please try again."
        )

    err_str = str(exc).lower()
    if (
        "context_window" in err_str
        or "context window" in err_str
        or "model_context_window_exceeded" in err_str
        or ("token limit" in err_str and "exceeded before" in err_str)
    ):
        return ChatContextFullError()
    if "sensitive" in err_str or "content filter" in err_str:
        return ContentFilteredError()
    return LlmUnavailableError("Failed to reach the AI model. Please try again.")


async def _setup_run(
    deps: AgentDeps,
    use_case: str,
    prompt: str,
    history: list[Any] | None,
    usage_limits: UsageLimits | None = None,
    agent_role: str | None = None,
    parent_run_id: str | None = None,
    redact_errors: bool = False,
) -> _RunContext:
    settings = get_settings()
    prev_ctx = get_current_context()
    effective_role = agent_role or getattr(deps, "agent_role", "primary")
    effective_parent_run_id = parent_run_id or getattr(deps, "parent_run_id", None)
    trace_id = (
        prev_ctx["trace_id"]
        if effective_parent_run_id and prev_ctx.get("trace_id")
        else str(uuid.uuid4())
    )
    run_id = str(uuid.uuid4())
    model_name = settings.GLM_MODEL

    # 1. Parse and validate history BEFORE touching DB (F-27)
    validated_history = []
    if history:
        try:
            validated_history = ModelMessagesTypeAdapter.validate_python(history)
            validated_history = repair_messages(validated_history)
        except Exception as exc:
            log_step(
                "history.parse_failed",
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
            raise AppError(
                500, "Failed to load conversation history.", "HISTORY_PARSE_FAILED"
            ) from exc

    bind_context(
        trace_id=trace_id,
        run_id=run_id,
        parent_run_id=effective_parent_run_id,
        agent_role=effective_role,
        use_case=use_case,
        user_id=deps.user.user_id,
        session_id=deps.session_id,
        redact_errors=redact_errors,
    )

    limits = usage_limits or UsageLimits(request_limit=settings.GLM_MAX_REQUESTS_PER_RUN)
    model_settings = get_model_settings()
    start_time = time.perf_counter()

    ctx = _RunContext(
        run_id=run_id,
        trace_id=trace_id,
        model_name=model_name,
        validated_history=validated_history,
        steps_log=[],
        usage_limits=limits,
        model_settings=model_settings,
        start_time=start_time,
    )

    ctx.record_step(
        "run.start",
        model=model_name,
        agent_role=effective_role,
        parent_run_id=effective_parent_run_id,
        history_messages=len(validated_history),
        prompt_chars=len(prompt),
    )

    if deps.db:
        repo = RunRepository(deps.db)
        await repo.create_run(
            use_case=use_case,
            user_id=deps.user.user_id,
            session_id=deps.session_id,
            model=model_name,
            trace_id=trace_id,
            run_id=run_id,
        )

    return ctx


_SUPPRESSED_TOOL_LOG_USE_CASES: frozenset[str] = frozenset({"uc5", "uc5_v2"})


def _get_output_tool_names(agent: Agent) -> set[str]:
    names: set[str] = {"final_result"}
    toolset = getattr(agent, "_output_toolset", None)
    if toolset is None:
        schema = getattr(agent, "_output_schema", None)
        toolset = getattr(schema, "toolset", None) if schema is not None else None
    if toolset is not None:
        processors = getattr(toolset, "processors", None)
        if isinstance(processors, dict):
            names.update(str(k) for k in processors.keys())
        tool_defs = getattr(toolset, "_tool_defs", None)
        if isinstance(tool_defs, (list, tuple)):
            for td in tool_defs:
                td_name = getattr(td, "name", None)
                if td_name:
                    names.add(str(td_name))
    return names


def _is_output_tool(tool_name: str | None, output_tools: set[str]) -> bool:
    if not tool_name:
        return False
    return (
        tool_name == "final_result"
        or tool_name.startswith("final_result")
        or tool_name in output_tools
    )


def _emit_tool_call_parts(
    ctx: _RunContext,
    parts: Any,
    output_tools: set[str],
    tool_timers: dict[str, float],
    logged_call_ids: set[str],
) -> None:
    for part in parts or ():
        if not isinstance(part, ToolCallPart):
            continue
        if _is_output_tool(part.tool_name, output_tools):
            continue
        call_id = part.tool_call_id or ""
        dedup_key = call_id or f"{part.tool_name}:{len(logged_call_ids)}"
        if dedup_key in logged_call_ids:
            continue
        logged_call_ids.add(dedup_key)
        if call_id:
            tool_timers[call_id] = time.perf_counter()
        ctx.record_step(
            "agent.tool_call",
            tool_name=part.tool_name,
            tool_call_id=call_id,
            tool_args=sanitize_tool_args(part.args),
        )


def _emit_tool_return_parts(
    ctx: _RunContext,
    parts: Any,
    output_tools: set[str],
    tool_timers: dict[str, float],
    logged_return_ids: set[str],
) -> None:
    for part in parts or ():
        if isinstance(part, ToolReturnPart):
            if _is_output_tool(part.tool_name, output_tools):
                continue
            call_id = part.tool_call_id or ""
            dedup_key = f"ret:{call_id}" if call_id else f"ret:{part.tool_name}:{len(logged_return_ids)}"
            if dedup_key in logged_return_ids:
                continue
            logged_return_ids.add(dedup_key)
            started = tool_timers.pop(call_id, None) if call_id else None
            t_ms = int((time.perf_counter() - started) * 1000) if started is not None else 0
            ctx.record_step(
                "agent.tool_result",
                tool_name=part.tool_name,
                tool_call_id=call_id,
                ok=True,
                ms=t_ms,
                tool_output=sanitize_tool_output(part.tool_name, part.content),
            )
        elif isinstance(part, RetryPromptPart):
            if _is_output_tool(part.tool_name, output_tools):
                continue
            call_id = part.tool_call_id or ""
            dedup_key = f"retry:{call_id}" if call_id else f"retry:{part.tool_name}:{len(logged_return_ids)}"
            if dedup_key in logged_return_ids:
                continue
            logged_return_ids.add(dedup_key)
            started = tool_timers.pop(call_id, None) if call_id else None
            t_ms = int((time.perf_counter() - started) * 1000) if started is not None else 0
            ctx.record_step(
                "agent.tool_result",
                level=logging.WARNING,
                tool_name=part.tool_name or "unknown",
                tool_call_id=call_id,
                ok=False,
                ms=t_ms,
                reason=sanitize_text(str(part.content), 200),
            )


def _emit_tools_from_messages(
    ctx: _RunContext,
    messages: list[Any],
    output_tools: set[str],
    tool_timers: dict[str, float],
    logged_call_ids: set[str],
    logged_return_ids: set[str],
    *,
    emit_calls: bool = True,
    emit_returns: bool = True,
) -> None:
    for msg in messages or ():
        parts = getattr(msg, "parts", None)
        if not parts:
            continue
        if emit_calls:
            _emit_tool_call_parts(ctx, parts, output_tools, tool_timers, logged_call_ids)
        if emit_returns:
            _emit_tool_return_parts(ctx, parts, output_tools, tool_timers, logged_return_ids)


def _check_context_window(all_messages: list[Any]) -> None:
    for m in all_messages:
        provider_details = getattr(m, "provider_details", None) or {}
        raw_reason = ""
        if isinstance(provider_details, dict):
            raw_reason = str(
                provider_details.get("finish_reason") or provider_details.get("error") or ""
            ).lower()
        if "context_window" in raw_reason or "model_context_window_exceeded" in raw_reason:
            raise ChatContextFullError()
        if "sensitive" in raw_reason:
            raise ContentFilteredError()


async def _finish_run_success(
    deps: AgentDeps,
    ctx: _RunContext,
    usage: Any,
) -> tuple[int, dict[str, Any]]:
    duration_ms = int((time.perf_counter() - ctx.start_time) * 1000)
    u = _extract_usage_fields(usage, ctx.model_name)
    ctx.record_step(
        "run.end",
        ms=duration_ms,
        steps=len(ctx.steps_log) + 1,
        **u,
    )

    if deps.db:
        repo = RunRepository(deps.db)
        await repo.finish_success(
            run_id=ctx.run_id,
            tokens_in=u["tokens_in"],
            tokens_out=u["tokens_out"],
            latency_ms=duration_ms,
            steps=ctx.steps_log,
        )
    return duration_ms, u


async def _finish_run_failed(
    deps: AgentDeps,
    ctx: _RunContext,
    exc: Exception,
    usage: Any = None,
    redact_errors: bool = False,
) -> None:
    duration_ms = int((time.perf_counter() - ctx.start_time) * 1000)
    safe_err = type(exc).__name__
    err_msg = str(exc) or getattr(exc, "message", "") or safe_err
    err_code = getattr(exc, "error_code", None) or getattr(exc, "code", None) or safe_err

    if redact_errors:
        extra_err_fields: dict[str, Any] = {
            "error_type": safe_err,
            "error_code": str(err_code),
        }
    else:
        extra_err_fields = {
            "error_type": safe_err,
            "error_message": err_msg,
            "error_code": str(err_code),
        }
    if hasattr(exc, "status_code"):
        extra_err_fields["status_code"] = getattr(exc, "status_code")
    if not redact_errors and hasattr(exc, "body") and getattr(exc, "body") is not None:
        extra_err_fields["error_body"] = str(getattr(exc, "body"))[:500]

    u = _extract_usage_fields(usage, ctx.model_name)
    ctx.record_step(
        "run.error",
        level=logging.WARNING,
        ms=duration_ms,
        **extra_err_fields,
        **u,
    )

    if deps.db:
        repo = RunRepository(deps.db)
        save_msg = f"{safe_err}: {err_code}" if redact_errors else f"{safe_err}: {err_msg[:450]}"
        await repo.finish_failed(
            run_id=ctx.run_id,
            error_message=save_msg,
            latency_ms=duration_ms,
            steps=ctx.steps_log,
        )


def _inspect_agent_capabilities(agent: Agent, deps: AgentDeps) -> tuple[list[str], str]:
    raw_tools = getattr(getattr(agent, "_function_toolset", None), "tools", {}) or {}
    has_cv = bool(getattr(deps, "turn_documents", None))
    has_memo = getattr(deps, "job_match_memo", None) is not None
    available_tools: list[str] = []
    for name in raw_tools.keys():
        t_name = str(name)
        if has_cv and t_name in ("search_filter_projects", "invoke_subagent"):
            continue
        if has_memo and t_name in ("match_jobs_for_cv", "rank_applicants_for_job"):
            continue
        available_tools.append(t_name)

    output_type = getattr(agent, "output_type", None)
    if isinstance(output_type, type) and output_type.__name__ != "str":
        output_schema = output_type.__name__
    else:
        output_schema = "text"
    return available_tools, output_schema


def _build_llm_request_meta(
    agent: Agent,
    deps: AgentDeps,
    prompt: str,
    use_case: str,
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """Build safe structured metadata for llm.request and reusable context fields for llm.response."""
    cur_ctx = get_current_context()
    effective_role = cur_ctx.get("agent_role") or getattr(deps, "agent_role", "primary")
    skill_name = cur_ctx.get("skill_name")
    if not skill_name and effective_role == "primary" and use_case == "chat":
        skill_name = "chat-primary"
    target_label = cur_ctx.get("target_label")
    input_summary = cur_ctx.get("input_summary")

    available_tools, output_schema = _inspect_agent_capabilities(agent, deps)
    req_meta: dict[str, Any] = {
        "actor": "LLM",
        "output_schema": output_schema,
        "prompt_chars": len(prompt),
    }
    if skill_name:
        req_meta["skill_name"] = skill_name
    if target_label:
        req_meta["target_label"] = target_label
    if available_tools:
        req_meta["available_tools"] = available_tools
    if input_summary is not None:
        req_meta["input_summary"] = input_summary

    suppressed = use_case in _SUPPRESSED_TOOL_LOG_USE_CASES
    if not suppressed and should_include_dev_payloads():
        req_meta["prompt_preview"] = sanitize_payload_preview(prompt, 1400)

    resp_ctx: dict[str, Any] = {"actor": "LLM"}
    if skill_name:
        resp_ctx["skill_name"] = skill_name
    if target_label:
        resp_ctx["target_label"] = target_label
    return req_meta, output_schema, resp_ctx


def _summarize_structured_output(output_schema: str, output_obj: Any) -> dict[str, Any]:
    if output_obj is None:
        return {}
    if hasattr(output_obj, "model_dump") and callable(output_obj.model_dump):
        try:
            data = output_obj.model_dump(mode="json")
        except Exception:
            return {"preview": sanitize_text(str(output_obj), 240)}
    elif isinstance(output_obj, dict):
        data = output_obj
    else:
        return {"preview": sanitize_text(str(output_obj), 240)}

    if output_schema == "CandidateProfile":
        raw_skills = data.get("skills") or []
        skills_sample = [
            sanitize_text(s.get("name", "") if isinstance(s, dict) else str(s), 40)
            for s in raw_skills[:8]
        ]
        target_roles = [
            sanitize_text(str(r), 60) for r in (data.get("target_roles") or [])[:5]
        ]
        return {
            "status": data.get("status"),
            "experience_level": data.get("experience_level"),
            "skills_n": len(raw_skills),
            "target_roles": target_roles,
            "skills_sample": skills_sample,
        }

    if output_schema == "SkillMatchResult":
        jv_map = data.get("job_verdicts") or {}
        exact_n = 0
        related_n = 0
        missing_n = 0
        matched_sample: list[str] = []
        missing_sample: list[str] = []
        if isinstance(jv_map, dict):
            for verdicts in jv_map.values():
                for v in verdicts or []:
                    if not isinstance(v, dict):
                        continue
                    vt = str(v.get("verdict") or "").lower()
                    j_skill = sanitize_text(str(v.get("job_skill") or ""), 40)
                    if vt in ("exact", "equivalent"):
                        exact_n += 1
                        if j_skill and len(matched_sample) < 6 and j_skill not in matched_sample:
                            matched_sample.append(j_skill)
                    elif vt in ("related", "implied", "inferred"):
                        related_n += 1
                        if j_skill and len(matched_sample) < 6 and j_skill not in matched_sample:
                            matched_sample.append(j_skill)
                    else:
                        missing_n += 1
                        if j_skill and len(missing_sample) < 6 and j_skill not in missing_sample:
                            missing_sample.append(j_skill)
        return {
            "exact_n": exact_n,
            "related_n": related_n,
            "missing_n": missing_n,
            "matched_sample": matched_sample,
            "missing_sample": missing_sample,
        }

    if output_schema == "ProjectAssessment":
        jobs = data.get("jobs") or []
        if not jobs and isinstance(data.get("job_assessments"), dict):
            jobs = list(data["job_assessments"].values())
        met_n = 0
        missing_n = 0
        unclear_n = 0
        first_summary = ""
        for idx, j in enumerate(jobs):
            if not isinstance(j, dict):
                continue
            if idx == 0 and j.get("summary"):
                first_summary = sanitize_text(str(j.get("summary")), 180)
            for req in j.get("requirements") or []:
                if not isinstance(req, dict):
                    continue
                st = str(req.get("status") or "").lower()
                if st == "met":
                    met_n += 1
                elif st == "missing":
                    missing_n += 1
                else:
                    unclear_n += 1
        out: dict[str, Any] = {"met_n": met_n, "missing_n": missing_n, "unclear_n": unclear_n}
        if first_summary:
            out["summary"] = first_summary
        return out

    preview = sanitize_payload_preview(output_obj, 300)
    return preview if isinstance(preview, dict) else {"value": preview}


def _summarize_llm_response(
    all_new: list[Any],
    output_schema: str,
    output_obj: Any,
    output_tools: set[str],
    final_text: str = "",
) -> tuple[str, dict[str, Any]]:
    called_tools: list[str] = []
    preamble_text = ""
    for msg in all_new or ():
        for part in getattr(msg, "parts", None) or ():
            if isinstance(part, ToolCallPart) and not _is_output_tool(part.tool_name, output_tools):
                called_tools.append(str(part.tool_name))
            elif isinstance(part, TextPart) and part.content and not preamble_text:
                preamble_text = str(part.content)

    if called_tools:
        summary: dict[str, Any] = {"called_tools": called_tools}
        if preamble_text:
            summary["preamble"] = sanitize_text(preamble_text, 140)
        return "call_tool: " + ", ".join(called_tools), summary

    if output_schema != "text":
        return f"structured_output: {output_schema}", _summarize_structured_output(
            output_schema, output_obj
        )

    text_len = len(final_text or preamble_text)
    return "final_reply", {"reply_chars": text_len}


async def run_agent(
    agent: Agent,
    prompt: str,
    deps: AgentDeps,
    use_case: str,
    history: list[Any] | None = None,
    usage: RunUsage | None = None,
    usage_limits: UsageLimits | None = None,
    agent_role: str | None = None,
    parent_run_id: str | None = None,
    redact_errors: bool = False,
) -> AgentRunOutput:
    saved_context = get_current_context()
    try:
        record_captured_request(prompt)
        ctx = await _setup_run(
            deps,
            use_case,
            prompt,
            history,
            usage_limits=usage_limits,
            agent_role=agent_role,
            parent_run_id=parent_run_id,
            redact_errors=redact_errors,
        )
        last_usage = None
        output_tools = _get_output_tool_names(agent)
        req_meta, output_schema, resp_ctx = _build_llm_request_meta(agent, deps, prompt, use_case)
        with capture_run_messages() as captured_messages:
            try:
                ctx.record_step(
                    "llm.request",
                    model=ctx.model_name,
                    message_count=len(ctx.validated_history) + 1,
                    **req_meta,
                )
                res = await agent.run(
                    prompt,
                    message_history=ctx.validated_history,
                    deps=deps,
                    usage=usage,
                    usage_limits=ctx.usage_limits,
                    model_settings=ctx.model_settings,
                )
                last_usage = getattr(res, "usage", None)
                all_new = res.new_messages()
                _check_context_window(all_new)

                if use_case not in _SUPPRESSED_TOOL_LOG_USE_CASES:
                    _emit_tools_from_messages(
                        ctx,
                        all_new,
                        output_tools,
                        {},
                        set(),
                        set(),
                    )

                per_call_usage = (
                    (_extract_usage_from_messages(all_new) if usage is not None else None)
                    or last_usage
                )
                u = _extract_usage_fields(per_call_usage, ctx.model_name)
                resp_extra: dict[str, Any] = dict(resp_ctx)
                if use_case not in _SUPPRESSED_TOOL_LOG_USE_CASES:
                    final_txt = res.output if isinstance(res.output, str) else ""
                    decision, output_summary = _summarize_llm_response(
                        all_new, output_schema, res.output, output_tools, final_text=final_txt
                    )
                    resp_extra["decision"] = decision
                    resp_extra["output_summary"] = output_summary
                    if should_include_dev_payloads():
                        resp_extra["output_preview"] = sanitize_payload_preview(res.output, 1200)
                ctx.record_step("llm.response", **u, **resp_extra)

                user_msgs = all_new[:1] if all_new else []
                asst_msgs = all_new[1:] if len(all_new) > 1 else []

                user_json = (
                    ModelMessagesTypeAdapter.dump_python(user_msgs, mode="json")
                    if user_msgs
                    else []
                )
                asst_json = (
                    ModelMessagesTypeAdapter.dump_python(asst_msgs, mode="json")
                    if asst_msgs
                    else []
                )

                duration_ms, u = await _finish_run_success(deps, ctx, per_call_usage)

                return AgentRunOutput(
                    output=res.output,
                    user_model_messages=user_json,
                    assistant_model_messages=asst_json,
                    tokens_in=u["tokens_in"],
                    tokens_out=u["tokens_out"],
                    run_id=ctx.run_id,
                    model=ctx.model_name,
                    latency_ms=duration_ms,
                    cost_usd=u.get("cost_usd", 0.0),
                    cost_vnd=u.get("cost_vnd", 0.0),
                )

            except Exception as exc:
                usage_to_log = (
                    (_extract_usage_from_messages(captured_messages) if usage is not None else None)
                    or last_usage
                    or _extract_usage_from_messages(captured_messages)
                )
                await _finish_run_failed(
                    deps, ctx, exc, usage=usage_to_log, redact_errors=redact_errors
                )
                if isinstance(exc, HarnessStop):
                    raise exc
                if isinstance(exc, UsageLimitExceeded):
                    msg = str(exc).lower()
                    if "tool_call" in msg:
                        kind = "tool_calls"
                    elif "input_token" in msg:
                        kind = "input_tokens"
                    elif "output_token" in msg or "response_token" in msg:
                        kind = "output_tokens"
                    else:
                        kind = "requests"
                    raise BudgetExceeded(kind) from exc
                if isinstance(exc, AppError):
                    raise exc
                raise _map_llm_exception(exc) from exc
    finally:
        _context.set(saved_context)


async def stream_agent(
    agent: Agent,
    prompt: str,
    deps: AgentDeps,
    use_case: str,
    history: list[Any] | None = None,
) -> AsyncIterator[AgentStreamMeta | AgentStreamDelta | AgentStreamDone]:
    saved_context = get_current_context()
    try:
        ctx = await _setup_run(deps, use_case, prompt, history)
        yield AgentStreamMeta(run_id=ctx.run_id, model=ctx.model_name, trace_id=ctx.trace_id)
        last_usage = None
        req_meta, output_schema, resp_ctx = _build_llm_request_meta(agent, deps, prompt, use_case)
        with capture_run_messages() as captured_messages:
            try:
                ctx.record_step(
                    "llm.request",
                    model=ctx.model_name,
                    message_count=len(ctx.validated_history) + 1,
                    **req_meta,
                )
                full_output_chunks: list[str] = []

                async with agent.iter(
                    prompt,
                    message_history=ctx.validated_history,
                    deps=deps,
                    usage_limits=ctx.usage_limits,
                    model_settings=ctx.model_settings,
                ) as agent_run:
                    streamed_this_turn = False
                    should_log_tools = use_case not in _SUPPRESSED_TOOL_LOG_USE_CASES
                    output_tools = _get_output_tool_names(agent) if should_log_tools else set()
                    tool_timers: dict[str, float] = {}
                    logged_call_ids: set[str] = set()
                    logged_return_ids: set[str] = set()
                    async for node in agent_run:
                        if isinstance(node, _agent_graph.ModelRequestNode):
                            if should_log_tools:
                                _emit_tool_return_parts(
                                    ctx,
                                    getattr(node.request, "parts", None),
                                    output_tools,
                                    tool_timers,
                                    logged_return_ids,
                                )
                            model = getattr(agent, "model", None)
                            if hasattr(agent_run.ctx.deps, "model"):
                                model = agent_run.ctx.deps.model
                            has_fn = getattr(model, "function", None) is not None
                            has_stream_fn = getattr(model, "stream_function", None) is not None
                            can_stream = not (has_fn and not has_stream_fn)
                            if can_stream:
                                async with node.stream(agent_run.ctx) as s:
                                    async for chunk in s.stream_text(delta=True, debounce_by=None):
                                        full_output_chunks.append(chunk)
                                        yield AgentStreamDelta(content=chunk)
                                streamed_this_turn = True
                            else:
                                streamed_this_turn = False
                        elif isinstance(node, _agent_graph.CallToolsNode):
                            if should_log_tools:
                                _emit_tool_call_parts(
                                    ctx,
                                    getattr(node.model_response, "parts", None),
                                    output_tools,
                                    tool_timers,
                                    logged_call_ids,
                                )
                            if not streamed_this_turn:
                                for part in node.model_response.parts:
                                    if isinstance(part, TextPart) and part.content:
                                        full_output_chunks.append(part.content)
                                        yield AgentStreamDelta(content=part.content)

                    all_new = agent_run.new_messages()
                    last_usage = agent_run.usage
                    _check_context_window(all_new)

                    if should_log_tools:
                        _emit_tools_from_messages(
                            ctx,
                            all_new,
                            output_tools,
                            tool_timers,
                            logged_call_ids,
                            logged_return_ids,
                        )

                    usage = last_usage
                    u = _extract_usage_fields(usage, ctx.model_name)
                    final_text = "".join(full_output_chunks)
                    resp_extra: dict[str, Any] = dict(resp_ctx)
                    if should_log_tools:
                        decision, output_summary = _summarize_llm_response(
                            all_new, output_schema, final_text, output_tools, final_text=final_text
                        )
                        resp_extra["decision"] = decision
                        resp_extra["output_summary"] = output_summary
                        if should_include_dev_payloads():
                            resp_extra["output_preview"] = sanitize_payload_preview(
                                final_text, 1200
                            )
                    ctx.record_step("llm.response", **u, **resp_extra)

                    user_msgs = all_new[:1] if all_new else []
                    asst_msgs = all_new[1:] if len(all_new) > 1 else []

                    user_json = (
                        ModelMessagesTypeAdapter.dump_python(user_msgs, mode="json")
                        if user_msgs
                        else []
                    )
                    asst_json = (
                        ModelMessagesTypeAdapter.dump_python(asst_msgs, mode="json")
                        if asst_msgs
                        else []
                    )

                    duration_ms, u = await _finish_run_success(deps, ctx, usage)

                    yield AgentStreamDone(
                        output="".join(full_output_chunks),
                        user_model_messages=user_json,
                        assistant_model_messages=asst_json,
                        tokens_in=u["tokens_in"],
                        tokens_out=u["tokens_out"],
                        latency_ms=duration_ms,
                        run_id=ctx.run_id,
                        model=ctx.model_name,
                        cost_usd=u.get("cost_usd", 0.0),
                        cost_vnd=u.get("cost_vnd", 0.0),
                    )

            except asyncio.CancelledError:
                import anyio

                duration_ms = int((time.perf_counter() - ctx.start_time) * 1000)
                usage_to_log = last_usage or _extract_usage_from_messages(captured_messages)
                u = _extract_usage_fields(usage_to_log, ctx.model_name)
                last_stage = get_current_context().get("stage")
                ctx.record_step(
                    "run.interrupted",
                    level=logging.WARNING,
                    ms=duration_ms,
                    reason="client_disconnected",
                    steps=len(ctx.steps_log),
                    **({"last_stage": last_stage} if last_stage else {}),
                    **u,
                )
                if deps.db:
                    with anyio.CancelScope(shield=True):
                        repo = RunRepository(deps.db)
                        await repo.finish_failed(
                            run_id=ctx.run_id,
                            error_message="Client disconnected (interrupted)",
                            latency_ms=duration_ms,
                            steps=ctx.steps_log,
                        )
                raise

            except Exception as exc:
                usage_to_log = last_usage or _extract_usage_from_messages(captured_messages)
                await _finish_run_failed(deps, ctx, exc, usage=usage_to_log)
                if isinstance(exc, AppError):
                    raise exc
                raise _map_llm_exception(exc) from exc
    finally:
        _context.set(saved_context)
