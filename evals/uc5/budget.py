"""Budget chung tại model boundary; không gọi tokenizer/provider để ước lượng."""

import time
import uuid
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from importlib.metadata import version

from pydantic_ai.messages import ModelMessagesTypeAdapter, ToolCallPart
from pydantic_ai.models.wrapper import WrapperModel

from app.core.logging import get_current_context
from app.features.project_requirements.diagnostics import model_message_evidence


class BudgetStopped(RuntimeError):
    pass


@dataclass
class Budget:
    max_requests: int
    max_input: int
    max_output: int
    max_total: int
    output_per_request: int
    input_per_request: int = 64000
    requests: int = 0
    reserved_input: int = 0
    reserved_output: int = 0
    observed_input: int = 0
    observed_output: int = 0
    stopped: str | None = None
    calls: list[dict] = field(default_factory=list)

    def __post_init__(self):
        if (
            min(
                self.max_requests,
                self.max_input,
                self.max_output,
                self.max_total,
                self.output_per_request,
                self.input_per_request,
            )
            <= 0
        ):
            raise ValueError("Budget phải dương")

    def reserve(self, input_estimate: int):
        if input_estimate < 0:
            raise ValueError("Input estimate âm")
        if (
            self.stopped
            or input_estimate > self.input_per_request
            or self.requests >= self.max_requests
            or self.reserved_input + input_estimate > self.max_input
            or self.reserved_output + self.output_per_request > self.max_output
            or self.reserved_input + self.reserved_output + input_estimate + self.output_per_request
            > self.max_total
        ):
            self.stopped = self.stopped or "BUDGET_EXHAUSTED"
            raise BudgetStopped(self.stopped)
        self.requests += 1
        self.reserved_input += input_estimate
        self.reserved_output += self.output_per_request

    def unknown(self):
        self.stopped = "USAGE_UNKNOWN"

    def settle(self, estimate: int, tokens_in: int, tokens_out: int):
        self.observed_input += tokens_in
        self.observed_output += tokens_out
        if tokens_in <= 0 or tokens_out < 0:
            self.unknown()
            return
        # Không giảm input reservation dưới ước lượng offline; giữ pessimistic cap.
        self.reserved_input += max(0, tokens_in - estimate)
        self.reserved_output += max(0, tokens_out - self.output_per_request)
        if (
            self.reserved_input > self.max_input
            or self.reserved_output > self.max_output
            or self.reserved_input + self.reserved_output > self.max_total
            or tokens_out > self.output_per_request
            or tokens_in > self.input_per_request
        ):
            self.stopped = "OBSERVED_LIMIT_EXCEEDED"


class BudgetModel(WrapperModel):
    def __init__(self, wrapped, budget: Budget, *, live: bool):
        if live:
            from pydantic_ai.models.zai import ZaiModel

            if (
                type(wrapped) is not ZaiModel
                or wrapped.system != "zai"
                or wrapped.provider.client.max_retries != 0
            ):
                raise ValueError("Live chỉ chấp nhận configured ZaiModel, SDK retry=0")
        super().__init__(wrapped)
        self.budget = budget
        self.live_guard = live
        self._pending_capture = ContextVar("uc5_eval_request_capture", default=None)

    def prepare_messages(self, messages, model_request_parameters=None):
        self._pending_capture.set(
            (
                get_current_context().get("run_id"),
                {
                    "canonical_messages": model_message_evidence(messages),
                    "sdk_version": version("pydantic-ai-slim"),
                    "profile": {
                        "supports_inline_system_prompts": self.wrapped.profile.get(
                            "supports_inline_system_prompts", False
                        ),
                        "renders_retry_feedback": self.wrapped._renders_retry_feedback,
                    },
                },
            )
        )
        return super().prepare_messages(messages, model_request_parameters)

    async def request(self, messages, model_settings, model_request_parameters):
        # Serialize cả tool schemas; UTF-8 bytes + margin là reservation bảo thủ,
        # KHÔNG được quảng cáo như tokenizer chính xác hoặc trần hóa đơn tuyệt đối.
        import json

        estimated = (
            len(ModelMessagesTypeAdapter.dump_json(messages))
            + len(
                json.dumps(
                    asdict(model_request_parameters), default=str, ensure_ascii=False
                ).encode()
            )
            + 2048
        )
        context = get_current_context()
        pending = self._pending_capture.get()
        self._pending_capture.set(None)
        call = {
            key: context.get(key)
            for key in (
                "run_id",
                "parent_run_id",
                "correlation_id",
                "case_id",
                "case_run_id",
                "agent_role",
                "tool_invocation_id",
            )
        }
        call.update(
            {
                "request_id": str(uuid.uuid4()),
                "request_index": 1
                + sum(c.get("run_id") == call["run_id"] for c in self.budget.calls),
                "request_messages": model_message_evidence(messages),
                "request_capture": pending[1]
                if pending and pending[0] == context.get("run_id")
                else None,
                "input_reservation": estimated,
                "model_class": type(self.wrapped).__name__,
                "live_guard": self.live_guard,
                "usage_source": "provider_reported" if self.live_guard else "offline_estimates",
                "output_limit": self.budget.output_per_request,
                "attempted": False,
                "tools": [],
            }
        )
        self.budget.calls.append(call)
        started = time.perf_counter()
        try:
            self.budget.reserve(estimated)
            call["attempted"] = True
            settings = dict(model_settings or {})
            settings["max_tokens"] = self.budget.output_per_request
            response = await self.wrapped.request(messages, settings, model_request_parameters)
            call["raw_response"] = model_message_evidence([response])
            call["tools"] = [
                part.tool_name for part in response.parts if isinstance(part, ToolCallPart)
            ]
            call["tokens_in"], call["tokens_out"] = (
                response.usage.input_tokens,
                response.usage.output_tokens,
            )
            self.budget.settle(estimated, response.usage.input_tokens, response.usage.output_tokens)
            call["outcome"] = "response"
            call["usage_known"] = response.usage.input_tokens > 0
            return response
        except BudgetStopped:
            call["outcome"] = "budget_blocked"
            raise
        except Exception as exc:
            call["outcome"] = "provider_error"
            call["error_type"] = type(exc).__name__
            self.budget.unknown()  # Request có thể đã tính phí dù không có usage.
            raise
        finally:
            call["latency_ms"] = int((time.perf_counter() - started) * 1000)

    async def count_tokens(self, *args, **kwargs):
        raise BudgetStopped("Không dùng remote token counter")

    def request_stream(self, *args, **kwargs):
        # UC5 dùng Agent.run cả ở ChatService streaming. Cấm alternate network path.
        raise BudgetStopped("UC5 eval chỉ cho phép request boundary đã guard")
