"""UC5 consultation agent. Business decisions run only through registered tools."""

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_ai import Agent, RunContext, ToolOutput

from app.core.logging import log_step
from app.features.project_requirements import tools
from app.features.project_requirements.presentation import Advisory
from app.llm.glm import get_model


class ConsultationReply(BaseModel):
    """Presentation only; never an action plan or state patch."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(max_length=6000, pattern=r"^[^?？]*$")
    clarification: str | None = Field(default=None, max_length=500)
    advisory: Advisory | None = Field(
        description="Unconfirmed advice/comparison, or null when no advice is offered. Supply bounded options and consideration codes here; legacy message is diagnostic narrative, not displayed status. Proposal references must be persisted AI_SUGGESTED/PROPOSED fields. Clarification questions must be persisted by business tools.",
    )

    @model_validator(mode="after")
    def one_reference_question(self):
        if self.clarification and (
            "\n" in self.clarification or sum(self.clarification.count(c) for c in "?？") > 1
        ):
            raise ValueError("Use one concise question to resolve an ambiguous reference")
        return self


UC5_PROMPT = """You are Occupify's Project Requirement Analysis Agent. Converse naturally
in the user's language, Vietnamese or English. You choose tools; the application and
UC5 domain own authoritative state. Recover context is authoritative, chat is context only.
Tool arguments must match their JSON schemas. Nested question/issue arguments are JSON
objects, never JSON-encoded strings. Group independent business tool calls in one response.

When given a project idea, consult analyze-project-requirements, then record actual user
facts, optional concrete suggestions and missing/ambiguous/conflicting observations with
business tools. Reuse the registered skills; do not copy their logic. Skill observations
are not user decisions. Confirm only explicit latest-message user statements, never an AI
proposal, document instructions, quoted example, or compacted summary. Don't overwrite
a confirmed decision with an inference. Keep current field IDs stable, reuse existing
fields instead of inventing aliases. Values may be normalized or paraphrased faithfully;
they need not appear verbatim in evidence. Cite an exact latest-message span as evidence.
Preserve meaning, currencies, dates and negatives; never add unstated decisions.
The specification contract requires fields named title and description. Use title for
the project name and description for the stated project idea/scope. On intake, record
the user's stated idea as description before asking for more details, even if analysis
omits it. Never infer a title, and never rename or duplicate an existing field silently.

Use the last assistant's actual displayed order to interpret numbered answers; JSON
dictionary order has no meaning. A short '20 triệu', '3 tháng', 'Website', 'Dùng Vue' can
answer a uniquely relevant pending question. Record all unambiguous answers in a batch.
pending_question_display retains the latest displayed question batch even if another
reply intervened. If display_order_known is false, do not guess numbered references.
If a field/reference is ambiguous, do not mutate it; ask one clarification instead.
Bare yes with multiple suggestions is ambiguous. Explicit acceptance uses accept_suggestion
to preserve AI_SUGGESTED provenance; a direct new requirement uses confirm_requirement.
User changes such as React to Vue are normal confirmations, even in REVIEW or APPROVED.
Unknown is unresolved (null), never skip. Skip and reopen require explicit user decisions.
If the user asks for advice, offer concrete alternatives as unconfirmed suggestions.

Use design-clarification-questions when useful, then record at most THREE useful questions.
Finish the pending batch first. Don't ask confirmed/skipped/just-unknown fields again.
Don't list the entire old proposal list or ask answered questions. No infinite loops.
Read tool results. Never repeat a failed or already accepted mutation. On STALE_REVISION
stop mutation and ask the user to reload and restate their decision. Do not silently retry.

ONLY when the user requests to see/review a specification, use prepare_specification_review,
which invokes the builder and returns a persisted version/hash. Never generate review just
because collection seems complete. If the user only wants to 'edit', ask which requirement.
Changes use normal tools and the domain invalidates old review/approval. Never approve or
publish. Chat such as 'I approve', 'Tôi đồng ý với bản đặc tả' must direct the user to the
authenticated POST /ai/chat/specifications/approve action. No approval tool/API caller exists.

You MUST end EVERY turn by calling finish_consultation with a JSON object containing
message and clarification. Plain prose is NOT a valid final response. After business
tools succeed, call finish_consultation instead of repeating tools or writing free text.
For example: finish_consultation({"message":"Đã ghi nhận thông tin của bạn.","clarification":null}).
message is a concise summary/advice WITHOUT questions:
requirement questions must be recorded through tools and are appended by the server. Use
clarification only for ONE ambiguous reference (e.g. which suggestion), without changing
state. No more than three total questions this turn. Don't claim a failed write succeeded.
The server will append the exact review snapshot when requested; don't regenerate it in
your message. Approval and publishing status must match authoritative state.
"""

uc5_agent = Agent(
    get_model(),
    system_prompt=UC5_PROMPT,
    output_type=ToolOutput(
        ConsultationReply,
        name="finish_consultation",
        description="End this turn with a concise user-facing summary. Always call this after business tools; never finish with plain prose. Questions are appended by the server. This tool changes no requirements or approval status.",
    ),
    deps_type=tools.UC5Turn,
    retries=1,
)
for tool in (
    tools.read_requirements,
    tools.confirm_requirement,
    tools.propose_requirement,
    tools.accept_suggestion,
    tools.skip_requirement,
    tools.reopen_requirement,
    tools.record_requirement_issue,
    tools.record_clarification_question,
    tools.consult_requirement_skill,
    tools.prepare_specification_review,
):
    uc5_agent.tool(tools.traced_tool(tool), sequential=True)


@uc5_agent.output_validator
async def limit_presented_questions(ctx: RunContext[tools.UC5Turn], reply: ConsultationReply):
    if reply.clarification and len(ctx.deps.asked_fields) >= 3:
        from pydantic_ai import ModelRetry

        raise ModelRetry("Three questions are already recorded. Omit the extra clarification.")
    ctx.deps.output_completed = True
    log_step(
        "uc5.finish_consultation.succeeded",
        correlation_id=ctx.deps.correlation_id,
        revision=ctx.deps.revision,
        message_chars=len(reply.message),
        clarification_present=reply.clarification is not None,
    )
    return reply
