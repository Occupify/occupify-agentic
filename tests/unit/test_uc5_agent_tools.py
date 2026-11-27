"""Agent tool-calling contracts with scripted models, real domain and isolated DB."""

import json
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel
from sqlalchemy import select

from app.agents.subagent import override_skill_models
from app.core.config import get_settings
from app.core.security import CurrentUser
from app.db.models import ChatMessage, ChatSession
from app.db.repositories.chat import ChatRepository
from app.db.repositories.project_requirements import UC5AccessDenied
from app.features.chat.service import ChatService
from app.features.project_requirements.agent import uc5_agent
from app.features.project_requirements.orchestrator import UC5Orchestrator
from app.features.project_requirements.service import UC5Service
from app.skill_schemas.project_requirements import ClarificationQuestion, ProjectSpecification
from evals.uc5.legacy_fixture import seed_historical_v1

OWNER = CurrentUser(user_id="agent-owner", role="USER")


def scripted(steps, message="Đã ghi nhận.", clarification=None, inspect=None, advisory=None):
    observed = {"requests": 0, "tools": [], "contexts": []}

    async def model(messages, info):
        for msg in messages:
            for part in msg.parts:
                if isinstance(part, ToolReturnPart):
                    observed["tools"].append((part.tool_name, part.content))
        user = next(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart))
        observed["contexts"].append(json.loads(user))
        if inspect:
            await inspect(observed["requests"], info)
        index = observed["requests"]
        observed["requests"] += 1
        if index < len(steps):
            return ModelResponse(parts=[ToolCallPart(name, args) for name, args in steps[index]])
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "message": message,
                        "clarification": clarification,
                        "advisory": advisory,
                    },
                )
            ]
        )

    return FunctionModel(model), observed


async def setup(db, requirements=None, questions=None):
    db.add(ChatSession(id="agent-chat", user_id=OWNER.user_id, title="UC5"))
    await db.commit()
    await seed_historical_v1(db, OWNER, "agent-chat")
    service = UC5Service(db, OWNER)
    current = await service.initialize("agent-chat")
    for field, value in (requirements or {}).items():
        current = await service.confirm_user("agent-chat", current.revision, field, value)
    for field in questions or []:
        current = await service.record_question("agent-chat", current.revision, question(field))
    return service


def question(field):
    return ClarificationQuestion(
        field_id=field, question=f"What is your {field}?", priority=1, can_skip=True
    )


async def turn(db, text, steps, **kwargs):
    model, observed = scripted(steps, **kwargs)
    adapter = UC5Orchestrator(db, OWNER, "agent-chat")
    with uc5_agent.override(model=model):
        reply = await adapter.handle(text)
    return reply, observed, adapter


@pytest.mark.parametrize(
    "idea", ["Tôi muốn xây một website bán hàng.", "I need a website to sell shoes."]
)
async def test_bilingual_intake_invokes_skills_and_business_tools(test_db, idea):
    service = await setup(test_db)
    analysis = {
        "extracted_requirements": [
            {
                "field_id": "description",
                "value": idea,
                "provenance": "USER_PROVIDED",
                "status": "CONFIRMED",
            }
        ],
        "suggested_requirements": [
            {
                "field_id": "tech_stack",
                "value": "React",
                "provenance": "AI_SUGGESTED",
                "status": "PROPOSED",
            }
        ],
        "missing_fields": [{"field_id": "budget", "reason": "Not provided"}],
        "ambiguities": [],
        "conflicts": [],
        "reasons_for_suggestions": {"tech_stack": "Frontend option"},
        "skipped_fields": [],
    }
    with override_skill_models(
        {
            "analyze-project-requirements": TestModel(custom_output_args=analysis),
            "design-clarification-questions": TestModel(
                custom_output_args={"questions": [question("budget").model_dump()]}
            ),
        }
    ):
        reply, _, adapter = await turn(
            test_db,
            idea,
            [
                [("consult_requirement_skill", {"skill": "analyze-project-requirements"})],
                [
                    (
                        "confirm_requirement",
                        {"field_id": "description", "value": idea, "evidence": idea},
                    ),
                    ("propose_requirement", {"field_id": "tech_stack", "value": "React"}),
                    (
                        "record_requirement_issue",
                        {
                            "field_id": "budget",
                            "missing": {"field_id": "budget", "reason": "Not provided"},
                        },
                    ),
                ],
                [("consult_requirement_skill", {"skill": "design-clarification-questions"})],
                [("record_clarification_question", {"question": question("budget").model_dump()})],
            ],
        )
    state = (await service.recover("agent-chat")).workflow.state
    assert state.requirements["description"].value == idea
    assert state.requirements["description"].provenance.value == "USER_PROVIDED"
    assert state.requirements["tech_stack"].status.value == "PROPOSED"
    assert state.requirements["tech_stack"].provenance.value == "AI_SUGGESTED"
    assert "budget" in state.missing_fields
    assert state.clarification["budget"].status.value == "PENDING"
    assert "1. What is your budget?" in reply
    assert adapter.deps.pipeline_tokens_in > 0
    assert not await service.versions("agent-chat")


async def test_numbered_answers_use_actual_display_order_and_resolve_batch(test_db):
    service = await setup(test_db, questions=["goal", "budget", "platform"])
    display = "1. What is your goal?\n2. What is your budget?\n3. What is your platform?"
    await ChatRepository(test_db).save_turn("agent-chat", OWNER.user_id, "Shoes", display, [], [])
    text = "1. Bán giày\n2. 100000 VND\n3. website"
    _, observed, _ = await turn(
        test_db,
        text,
        [
            [
                ("confirm_requirement", {"field_id": field, "value": value, "evidence": value})
                for field, value in [
                    ("goal", "Bán giày"),
                    ("budget", "100000 VND"),
                    ("platform", "website"),
                ]
            ]
        ],
    )
    assert [
        p["field_id"] for p in observed["contexts"][0]["pending_questions_in_display_order"]
    ] == ["goal", "budget", "platform"]
    state = (await service.recover("agent-chat")).workflow.state
    assert state.requirements["budget"].value == "100000 VND"
    assert all(p.status.value == "ANSWERED" for p in state.clarification.values())


@pytest.mark.parametrize(
    "field, evidence, value",
    [
        ("budget", "Ngân sách là 20 triệu VND.", "20000000 VND"),
        ("product_display", "Hiện thị sản phẩm theo danh grid nhé.", "Hiển thị sản phẩm dạng lưới"),
        (
            "scope",
            "Only show products and contact details.",
            "Product showcase and contact information only",
        ),
    ],
)
async def test_confirm_allows_normalized_values_not_contained_in_evidence(
    test_db, field, evidence, value
):
    service = await setup(test_db, questions=[field])
    reply, observed, _ = await turn(
        test_db,
        evidence,
        [[("confirm_requirement", {"field_id": field, "value": value, "evidence": evidence})]],
    )
    state = (await service.get_state("agent-chat")).state
    assert state.requirements[field].value == value
    assert state.requirements[field].provenance.value == "USER_PROVIDED"
    assert state.requirements[field].status.value == "CONFIRMED"
    assert state.clarification[field].status.value == "ANSWERED"
    assert all(result["ok"] for name, result in observed["tools"] if name == "confirm_requirement")
    assert "What is your" not in reply


async def test_recorded_glm_buymyshoe_answers_allow_model_casing_and_resolve_all_questions(test_db):
    """Replay the tool arguments observed in the authorized Z.ai probe (request 9)."""
    service = await setup(test_db, questions=["title", "target_audience", "product_display"])
    text = (
        "Tên thương hiệu là BuyMyShoe\n"
        "Đối tượng khách hàng là dân thể thao\n"
        "Hiện thị sản phẩm theo danh grid nhé."
    )
    reply, _, _ = await turn(
        test_db,
        text,
        [
            [
                (
                    "confirm_requirement",
                    {
                        "field_id": "title",
                        "value": "BuyMyShoe",
                        "evidence": "Tên thương hiệu là BuyMyShoe",
                    },
                ),
                (
                    "confirm_requirement",
                    {
                        "field_id": "target_audience",
                        "value": "dân thể thao",
                        "evidence": "Đối tượng khách hàng là dân thể thao",
                    },
                ),
                (
                    "confirm_requirement",
                    {
                        "field_id": "product_display",
                        "value": "hiện thị sản phẩm theo danh grid",
                        "evidence": "Hiện thị sản phẩm theo danh grid nhé",
                    },
                ),
            ]
        ],
    )
    state = (await service.get_state("agent-chat")).state
    assert state.requirements["product_display"].value == "hiện thị sản phẩm theo danh grid"
    assert all(p.status.value == "ANSWERED" for p in state.clarification.values())
    assert all(f.provenance.value == "USER_PROVIDED" for f in state.requirements.values())
    assert "What is your" not in reply
    assert "could not finish" not in reply


async def test_pending_display_order_survives_an_intervening_reference_question(test_db):
    service = await setup(test_db, questions=["goal", "budget"])
    repo = ChatRepository(test_db)
    await repo.save_turn(
        "agent-chat",
        OWNER.user_id,
        "Shoes",
        "1. What is your goal?\n2. What is your budget?",
        [],
        [],
    )
    await repo.save_turn("agent-chat", OWNER.user_id, "Có", "Bạn muốn chọn đề xuất nào?", [], [])
    _, observed, _ = await turn(
        test_db,
        "2. 100000 VND",
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "100000 VND", "evidence": "100000 VND"},
                )
            ]
        ],
    )
    context = observed["contexts"][0]
    assert context["display_order_known"] is True
    assert context["last_assistant_display"] == "Bạn muốn chọn đề xuất nào?"
    assert context["pending_question_display"].startswith("1. What is your goal?")
    assert [p["field_id"] for p in context["pending_questions_in_display_order"]] == [
        "goal",
        "budget",
    ]
    assert (await service.get_state("agent-chat")).state.requirements[
        "budget"
    ].value == "100000 VND"


async def test_short_answer_and_restart_recover_the_same_authoritative_state(test_db):
    service = await setup(test_db, questions=["budget"])
    await turn(
        test_db,
        "20 triệu",
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "20 triệu", "evidence": "20 triệu"},
                )
            ]
        ],
    )
    _, observed, _ = await turn(test_db, "hi", [], message="Bạn có thể bổ sung yêu cầu.")
    recovered = observed["contexts"][0]["authoritative_workflow"]["state"]
    assert recovered["requirements"]["budget"]["value"] == "20 triệu"
    assert recovered["clarification"]["budget"]["status"] == "ANSWERED"
    assert (await service.recover("agent-chat")).workflow.state.requirements[
        "budget"
    ].value == "20 triệu"


async def test_accept_specific_suggestion_preserves_ai_provenance(test_db):
    service = await setup(test_db)
    state = await service.get_state("agent-chat")
    await service.propose_ai("agent-chat", state.revision, "tech_stack", "React")
    await turn(
        test_db,
        "Dùng đề xuất React của bạn nhé.",
        [
            [
                (
                    "accept_suggestion",
                    {"field_id": "tech_stack", "evidence": "Dùng đề xuất React của bạn nhé."},
                )
            ]
        ],
    )
    fact = (await service.get_state("agent-chat")).state.requirements["tech_stack"]
    assert fact.status.value == "CONFIRMED"
    assert fact.provenance.value == "AI_SUGGESTED"


@pytest.mark.parametrize("displayed_value,accepted", [("React", True), ("Vue", False)])
async def test_bare_yes_requires_the_current_unique_proposal_to_have_been_displayed(
    test_db, displayed_value, accepted
):
    service = await setup(test_db)
    before = await service.propose_ai("agent-chat", 1, "tech_stack", "React")
    await ChatRepository(test_db).save_turn(
        "agent-chat",
        OWNER.user_id,
        "Suggest a stack",
        f"Suggested stack: {displayed_value}",
        [],
        [],
    )
    await turn(
        test_db, "Có", [[("accept_suggestion", {"field_id": "tech_stack", "evidence": "Có"})]]
    )
    current = await service.get_state("agent-chat")
    if accepted:
        assert current.state.requirements["tech_stack"].status.value == "CONFIRMED"
    else:
        assert current == before


async def test_acceptance_of_a_different_value_does_not_confirm_the_current_proposal(test_db):
    service = await setup(test_db)
    before = await service.propose_ai("agent-chat", 1, "tech_stack", "Vue")
    await turn(
        test_db,
        "Dùng React",
        [[("accept_suggestion", {"field_id": "tech_stack", "evidence": "Dùng React"})]],
    )
    assert await service.get_state("agent-chat") == before


@pytest.mark.parametrize("bad_tool", [False, True])
async def test_ambiguous_yes_does_not_accept_arbitrary_suggestion(test_db, bad_tool):
    service = await setup(test_db)
    state = await service.propose_ai("agent-chat", 1, "tech_stack", "React")
    before = await service.propose_ai("agent-chat", state.revision, "hosting", "Cloudflare")
    steps = (
        [[("accept_suggestion", {"field_id": "tech_stack", "evidence": "Có"})]] if bad_tool else []
    )
    reply, _, _ = await turn(
        test_db,
        "Có",
        steps,
        message="Chưa thay đổi yêu cầu.",
        clarification="Bạn muốn chấp nhận đề xuất nào?",
    )
    # Free clarification is diagnostic only; there is no persisted pending question.
    assert "Bạn muốn chấp nhận đề xuất nào?" not in reply
    assert "1." not in reply
    assert await service.get_state("agent-chat") == before


async def test_skip_then_reopen_are_explicit_and_not_automatic(test_db):
    service = await setup(test_db)
    await turn(
        test_db,
        "Bỏ qua ngân sách.",
        [[("skip_requirement", {"field_id": "budget", "evidence": "Bỏ qua ngân sách."})]],
    )
    assert (await service.get_state("agent-chat")).state.requirements[
        "budget"
    ].status.value == "SKIPPED"
    await turn(
        test_db,
        "Mở lại phần ngân sách.",
        [[("reopen_requirement", {"field_id": "budget", "evidence": "Mở lại phần ngân sách."})]],
    )
    state = (await service.get_state("agent-chat")).state
    assert "budget" not in state.requirements
    assert "budget" in state.missing_fields


async def test_unknown_answer_remains_unresolved_and_is_not_immediately_reasked(test_db):
    service = await setup(test_db, questions=["timeline"])
    reply, _, _ = await turn(
        test_db,
        "Phần timeline tôi chưa biết.",
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "timeline", "value": None, "evidence": "tôi chưa biết"},
                )
            ],
            [("record_clarification_question", {"question": question("timeline").model_dump()})],
        ],
        message="Timeline vẫn chưa xác định.",
    )
    state = (await service.get_state("agent-chat")).state
    assert "timeline" not in state.requirements
    assert state.clarification["timeline"].status.value == "UNRESOLVED"
    assert state.clarification["timeline"].asked_count == 1
    assert "What is your timeline?" not in reply


async def test_failed_turn_does_not_automatically_repeat_previous_pending_questions(test_db):
    from pydantic_ai.exceptions import UnexpectedModelBehavior

    service = await setup(test_db, questions=["platform"])

    async def failing_model(messages, info):
        raise UnexpectedModelBehavior("Exceeded maximum output retries (1)")

    with uc5_agent.override(model=FunctionModel(failing_model)):
        reply = await UC5Orchestrator(test_db, OWNER, "agent-chat").handle("website landing page")

    assert "What is your platform?" not in reply
    assert "could not finish" in reply
    assert (await service.get_state("agent-chat")).state.clarification[
        "platform"
    ].status.value == "PENDING"


async def test_failed_turn_logs_error_types_without_exception_content(test_db, monkeypatch):
    from pydantic_ai.exceptions import UnexpectedModelBehavior

    await setup(test_db)
    events = []
    monkeypatch.setattr(
        "app.features.project_requirements.orchestrator.log_step",
        lambda event, **fields: events.append((event, fields)),
    )

    async def failing_model(messages, info):
        try:
            raise ValueError("Structured reply is missing message")
        except ValueError as cause:
            raise UnexpectedModelBehavior("Exceeded maximum output retries (1)") from cause

    with uc5_agent.override(model=FunctionModel(failing_model)):
        await UC5Orchestrator(test_db, OWNER, "agent-chat").handle("hello")

    failure = next(fields for event, fields in events if event == "uc5.model_output.failed")
    assert failure["error_type"] == "UnexpectedModelBehavior"
    assert failure["cause_type"] == "ValueError"
    assert "error_message" not in failure and "cause_message" not in failure
    finish_failure = next(
        fields for event, fields in events if event == "uc5.finish_consultation.failed"
    )
    assert finish_failure["failure_type"] == "no_valid_output"


async def test_uc5_success_trace_correlates_model_finish_and_chat_persistence(test_db, monkeypatch):
    await setup(test_db)
    events = []
    for module in (
        "app.features.project_requirements.orchestrator",
        "app.features.project_requirements.tools",
        "app.features.project_requirements.agent",
        "app.features.chat.service",
    ):
        monkeypatch.setattr(
            f"{module}.log_step", lambda event, **fields: events.append((event, fields))
        )

    model, _ = scripted([])
    with uc5_agent.override(model=model):
        response = await ChatService(test_db).send_message(OWNER, "hello", session_id="agent-chat")

    messages = list(
        (await test_db.execute(select(ChatMessage).where(ChatMessage.session_id == "agent-chat")))
        .scalars()
        .all()
    )
    names = [event for event, _ in events]
    assert response.model == "uc5-agent"
    assert "uc5.turn.started" in names
    assert "uc5.model_call.started" in names
    assert "uc5.model_call.completed" in names
    assert "uc5.finish_consultation.succeeded" in names
    assert "uc5.agent_output.completed" in names
    assert "uc5.turn.completed" in names
    persisted = next(fields for event, fields in events if event == "uc5.chat_message.persisted")
    primary = next(
        fields
        for event, fields in events
        if event == "uc5.model_call.started" and fields.get("agent_role") == "primary"
    )
    assert persisted["run_id"] == messages[-1].run_id
    assert primary["run_id"] == persisted["run_id"]
    assert primary["correlation_id"] == persisted["run_id"]
    assert len({message.run_id for message in messages}) == 1
    assert "message" not in persisted and "user_id" not in persisted


async def test_uc5_tool_result_logs_only_allowlisted_arguments(test_db, monkeypatch):
    await setup(test_db)
    events = []
    monkeypatch.setattr(
        "app.features.project_requirements.tools.log_step",
        lambda event, **fields: events.append((event, fields)),
    )
    await turn(
        test_db,
        "20 triệu",
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "20 triệu", "evidence": "wrong"},
                )
            ]
        ],
    )
    result = next(
        fields
        for event, fields in events
        if event == "uc5.tool.result" and fields.get("tool") == "confirm_requirement"
    )
    assert result["ok"] is False
    assert result["result_code"] == "INVALID_USER_DECISION"
    assert result["safe_arguments"] == {"field_id": "budget"}
    assert "value" not in str(result) and "evidence" not in str(result)


async def test_uc5_nested_skill_trace_links_to_primary_run(test_db, monkeypatch):
    await setup(test_db)
    events = []
    monkeypatch.setattr(
        "app.features.project_requirements.tools.log_step",
        lambda event, **fields: events.append((event, fields)),
    )

    async def skill_model(messages, info):
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"questions": []})])

    with override_skill_models({"design-clarification-questions": FunctionModel(skill_model)}):
        await turn(
            test_db,
            "What else should I decide?",
            [[("consult_requirement_skill", {"skill": "design-clarification-questions"})]],
        )

    nested = next(
        fields
        for event, fields in events
        if event == "uc5.model_call.started"
        and fields.get("agent_role") == "skill:design-clarification-questions"
    )
    assert nested["correlation_id"]
    assert nested["run_id"] != nested["parent_run_id"]
    assert nested["parent_run_id"] == nested["correlation_id"]


async def test_finish_tool_is_explicit_and_presentation_only(test_db):
    await setup(test_db)
    definitions = []

    async def inspect(index, info):
        definitions.append(info.output_tools[0])

    await turn(test_db, "hello", [], inspect=inspect)
    finish = definitions[0]
    assert finish.name == "finish_consultation"
    assert "End this turn" in finish.description
    assert set(finish.parameters_json_schema["properties"]) == {
        "message",
        "clarification",
        "advisory",
    }


async def test_json_encoded_object_arguments_from_glm_keep_full_validation(test_db):
    service = await setup(test_db)
    missing = {"field_id": "budget", "reason": "Ngân sách chưa được cung cấp"}
    reply, _, _ = await turn(
        test_db,
        "Tư vấn giúp tôi",
        [
            [("record_requirement_issue", {"field_id": "budget", "missing": json.dumps(missing)})],
            [
                (
                    "record_clarification_question",
                    {"question": json.dumps(question("budget").model_dump())},
                )
            ],
        ],
    )
    state = (await service.get_state("agent-chat")).state
    assert state.missing_fields["budget"].reason == missing["reason"]
    assert state.clarification["budget"].status.value == "PENDING"
    assert reply.count("What is your budget?") == 1


@pytest.mark.parametrize("invalid", ['{"field_id":"budget"}', "[]", "not JSON"])
async def test_json_encoded_invalid_objects_cannot_bypass_tool_validation(test_db, invalid):
    service = await setup(test_db)
    before = await service.get_state("agent-chat")
    await turn(test_db, "hello", [[("record_clarification_question", {"question": invalid})]])
    assert await service.get_state("agent-chat") == before


async def test_review_without_essentials_returns_actionable_error_without_builder_call(
    test_db, monkeypatch
):
    service = await setup(test_db, {"project_name": "BuyMyShoe", "platform": "landing page"})
    request = "Cho tôi xem bản specification đã tới đâu rồi."
    builder = AsyncMock(side_effect=AssertionError("Missing essentials must not call the builder"))
    monkeypatch.setattr("app.features.project_requirements.tools._skill", builder)
    _, observed, _ = await turn(
        test_db, request, [[("prepare_specification_review", {"request_text": request})]]
    )

    failure = next(
        value for name, value in observed["tools"] if name == "prepare_specification_review"
    )
    assert failure["code"] == "MISSING_REVIEW_ESSENTIALS"
    assert failure["fields"] == ["title", "description"]
    assert not await service.versions("agent-chat")
    builder.assert_not_called()


async def test_at_most_three_presented_questions_and_no_duplicate_pending(test_db):
    service = await setup(test_db)
    reply, _, _ = await turn(
        test_db,
        "Giúp tôi xác định yêu cầu.",
        [
            [
                ("record_clarification_question", {"question": question(field).model_dump()})
                for field in ["goal", "goal", "budget", "platform", "timeline"]
            ]
        ],
    )
    state = (await service.get_state("agent-chat")).state
    assert len(state.clarification) == 3
    assert state.clarification["goal"].asked_count == 1
    assert reply.count("What is your") == 3
    assert "timeline" not in state.clarification


def builder_model():
    async def model(messages, info):
        data = json.loads(
            next(p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart))
        )
        facts = {f["field_id"]: f for f in data["requirements"]}
        spec = {
            "title": facts.get("title"),
            "description": facts.get("description"),
            "technical_requirements": [
                f
                for k, f in facts.items()
                if k not in {"title", "description"} and f["status"] != "SKIPPED"
            ],
            "unresolved_information": data["missing_fields"],
            "skipped_fields": data["skipped_fields"],
        }
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, {"specification": spec})]
        )

    return FunctionModel(model)


async def test_vietnamese_review_request_and_chat_revision_create_immutable_versions(test_db):
    service = await setup(
        test_db, {"title": "Shoes", "description": "Promotional website", "tech_stack": "React"}
    )
    text = "Cho tôi xem bản đặc tả."
    with override_skill_models({"build-project-specification": builder_model()}):
        reply, _, _ = await turn(
            test_db, text, [[("prepare_specification_review", {"request_text": text})]]
        )
    first = (await service.versions("agent-chat"))[0]
    assert first.content_hash in reply and "Specification v1" in reply
    assert json.loads(
        reply[reply.index("{") : reply.rindex("}") + 1]
    ) == first.specification.model_dump(mode="json")
    # An ordinary user change invalidates review without an edit endpoint.
    await turn(
        test_db,
        "Đổi React thành Vue.",
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "tech_stack", "value": "Vue", "evidence": "Đổi React thành Vue."},
                )
            ]
        ],
    )
    state = (await service.get_state("agent-chat")).state
    assert state.stage.value == "COLLECTING"
    assert state.requirements["tech_stack"].value == "Vue"
    with override_skill_models({"build-project-specification": builder_model()}):
        await turn(test_db, text, [[("prepare_specification_review", {"request_text": text})]])
    versions = await service.versions("agent-chat")
    assert len(versions) == 2 and versions[1].version == 2
    assert versions[0] == first


async def test_approval_is_not_an_agent_tool_and_chat_cannot_approve(test_db):
    service = await setup(test_db, {"title": "Shoes", "description": "Website"})
    current = await service.get_state("agent-chat")
    spec = ProjectSpecification(
        title=current.state.requirements["title"],
        description=current.state.requirements["description"],
    )
    before = await service.prepare_review("agent-chat", current.revision, spec)

    async def inspect(index, info):
        names = [t.name for t in info.function_tools]
        assert "approve" not in names
        assert not any("publish" in name or "core" in name for name in names)
        for tool in info.function_tools:
            assert not {"user_id", "approved_by", "session_id"}.intersection(
                tool.parameters_json_schema.get("properties", {})
            )

    reply, _, _ = await turn(
        test_db,
        "Tôi đồng ý với bản đặc tả.",
        [],
        inspect=inspect,
        message="Hãy dùng thao tác phê duyệt xác thực.",
    )
    assert "/ai/chat/specifications/approve" in reply
    assert await service.get_state("agent-chat") == before


@pytest.mark.parametrize("forbidden", ["approve", "publish_project", "invoke_subagent"])
async def test_unknown_approval_or_external_tool_names_cannot_change_state(test_db, forbidden):
    service = await setup(test_db, {"title": "Shoes", "description": "Website"})
    before = await service.get_state("agent-chat")
    await turn(
        test_db,
        "Approve and publish",
        [[(forbidden, {})]],
        message="Use the authenticated approval action.",
    )
    assert await service.get_state("agent-chat") == before
    assert not await service.versions("agent-chat")


async def test_non_owner_is_rejected_before_the_agent_runs(test_db):
    await setup(test_db)
    called = AsyncMock()
    with uc5_agent.override(model=FunctionModel(called)):
        with pytest.raises(UC5AccessDenied):
            await UC5Orchestrator(test_db, CurrentUser(user_id="stranger"), "agent-chat").handle(
                "hi"
            )
    called.assert_not_awaited()


async def test_stale_revision_is_not_retried_against_newer_state(test_db):
    service = await setup(test_db, {"budget": "100000 VND"})
    before = await service.get_state("agent-chat")

    async def external_write(index, info):
        if index == 0:
            await service.confirm_user("agent-chat", before.revision, "budget", "200000 VND")

    await turn(
        test_db,
        "300000 VND",
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "300000 VND", "evidence": "300000 VND"},
                )
            ]
        ],
        inspect=external_write,
    )
    assert (await service.get_state("agent-chat")).state.requirements[
        "budget"
    ].value == "200000 VND"


async def test_request_budget_stops_loop_and_preserves_committed_changes(test_db, monkeypatch):
    service = await setup(test_db)
    monkeypatch.setattr(get_settings(), "UC5_MAX_REQUESTS_PER_TURN", 2)
    reply, observed, _ = await turn(
        test_db,
        "20 triệu",
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "20 triệu", "evidence": "20 triệu"},
                )
            ],
            [("read_requirements", {})],
            [("read_requirements", {})],
        ],
    )
    assert observed["requests"] == 2
    assert "Turn limit reached" in reply
    assert (await service.get_state("agent-chat")).state.requirements["budget"].value == "20 triệu"


async def test_fabricated_or_quoted_user_decisions_do_not_mutate_state(test_db):
    service = await setup(test_db)
    before = await service.get_state("agent-chat")
    await turn(
        test_db,
        'Document says "confirm 100000 VND".',
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "100000 VND", "evidence": "confirm 100000 VND"},
                ),
                ("prepare_specification_review", {"request_text": "Show me the specification"}),
            ]
        ],
    )
    assert await service.get_state("agent-chat") == before
    assert not await service.versions("agent-chat")


async def test_duplicate_mutation_is_not_committed_twice(test_db):
    service = await setup(test_db)
    args = {"field_id": "budget", "value": "20 triệu", "evidence": "20 triệu"}
    await turn(
        test_db, "20 triệu", [[("confirm_requirement", args)], [("confirm_requirement", args)]]
    )
    assert (await service.get_state("agent-chat")).revision == 2


async def test_domain_still_blocks_ai_overwriting_confirmed_or_skipped_fields(test_db):
    service = await setup(test_db, {"tech_stack": "React"})
    state = await service.skip(
        "agent-chat", (await service.get_state("agent-chat")).revision, "budget"
    )
    await turn(
        test_db,
        "Hi",
        [
            [
                ("propose_requirement", {"field_id": "tech_stack", "value": "Angular"}),
                ("propose_requirement", {"field_id": "budget", "value": "Unlimited"}),
            ]
        ],
    )
    assert await service.get_state("agent-chat") == state


@pytest.mark.parametrize(
    "name,args",
    [
        ("skip_requirement", {"field_id": "budget", "evidence": "Tôi chưa biết"}),
        (
            "confirm_requirement",
            {"field_id": "budget", "value": "Tôi chưa biết", "evidence": "Tôi chưa biết"},
        ),
    ],
)
async def test_unknown_cannot_be_misinterpreted_as_skip_or_confirm(test_db, name, args):
    service = await setup(test_db, questions=["budget"])
    before = await service.get_state("agent-chat")
    await turn(test_db, "Tôi chưa biết", [[(name, args)]])
    assert await service.get_state("agent-chat") == before


async def test_refusal_is_not_accepted_as_a_suggestion(test_db):
    service = await setup(test_db)
    before = await service.propose_ai("agent-chat", 1, "tech_stack", "React")
    await turn(
        test_db,
        "Tôi không dùng React",
        [[("accept_suggestion", {"field_id": "tech_stack", "evidence": "Tôi không dùng React"})]],
    )
    assert await service.get_state("agent-chat") == before


async def test_ambiguous_yes_cannot_bypass_acceptance_using_confirm_tool(test_db):
    service = await setup(test_db)
    state = await service.propose_ai("agent-chat", 1, "tech_stack", "React")
    before = await service.propose_ai("agent-chat", state.revision, "hosting", "Cloudflare")
    await turn(
        test_db,
        "Có",
        [[("confirm_requirement", {"field_id": "tech_stack", "value": "Có", "evidence": "Có"})]],
    )
    assert await service.get_state("agent-chat") == before


@pytest.mark.parametrize(
    "name,args",
    [
        ("skip_requirement", {"field_id": "budget", "evidence": "Có"}),
        ("reopen_requirement", {"field_id": "budget", "evidence": "Có"}),
        ("prepare_specification_review", {"request_text": "Có"}),
    ],
)
async def test_acknowledgment_is_not_skip_reopen_or_review_request(test_db, name, args):
    service = await setup(test_db, {"title": "Shoes", "description": "Website"})
    before = await service.get_state("agent-chat")
    await turn(test_db, "Có", [[(name, args)]])
    assert await service.get_state("agent-chat") == before
    assert not await service.versions("agent-chat")


async def test_question_tool_cannot_pack_multiple_questions_into_one_call(test_db):
    service = await setup(test_db)
    packed = question("budget").model_dump() | {"question": "What budget? What timeline?"}
    reply, _, _ = await turn(
        test_db, "Help", [[("record_clarification_question", {"question": packed})]]
    )
    assert not (await service.get_state("agent-chat")).state.clarification
    assert "What budget?" not in reply


@pytest.mark.parametrize("stream", [False, True])
async def test_uc5_completed_message_retry_does_not_execute_tools_again(test_db, stream):
    service = await setup(test_db)
    model, observed = scripted(
        [
            [
                (
                    "confirm_requirement",
                    {
                        "field_id": "budget",
                        "value": "20 triệu",
                        "evidence": "20 triệu",
                    },
                )
            ]
        ]
    )
    chat = ChatService(test_db)
    kwargs = {
        "user": OWNER,
        "message": "20 triệu",
        "session_id": "agent-chat",
        "client_message_id": "unique-answer",
    }
    with uc5_agent.override(model=model):
        if stream:
            chunks = [chunk async for chunk in chat.stream_chat_turn(**kwargs)]
            assert any("event: done" in chunk for chunk in chunks)
            again = [chunk async for chunk in chat.stream_chat_turn(**kwargs)]
            assert any("event: done" in chunk for chunk in again)
        else:
            first = await chat.send_message(**kwargs)
            replay = await chat.send_message(**kwargs)
            assert first.messageId == replay.messageId
    assert observed["requests"] == 2
    assert (await service.get_state("agent-chat")).revision == 2


async def test_tool_budget_rejects_an_oversized_batch_before_mutation(test_db, monkeypatch):
    service = await setup(test_db)
    monkeypatch.setattr(get_settings(), "UC5_MAX_TOOL_CALLS_PER_TURN", 2)
    reply, _, _ = await turn(
        test_db,
        "20 triệu",
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": field, "value": "20 triệu", "evidence": "20 triệu"},
                )
                for field in ["budget", "title", "description"]
            ]
        ],
    )
    assert "Turn limit reached" in reply
    assert (await service.get_state("agent-chat")).revision == 1


async def test_model_failure_after_a_write_preserves_partial_progress_and_trace(
    test_db, monkeypatch
):
    service = await setup(test_db)
    events = []
    monkeypatch.setattr(
        "app.features.project_requirements.tools.log_step",
        lambda event, **fields: events.append((event, fields)),
    )

    async def fail(index, info):
        if index == 1:
            raise TimeoutError("unavailable")

    reply, _, _ = await turn(
        test_db,
        "20 triệu",
        [
            [
                (
                    "confirm_requirement",
                    {
                        "field_id": "budget",
                        "value": "20 triệu",
                        "evidence": "20 triệu",
                    },
                )
            ]
        ],
        inspect=fail,
    )
    assert "Reload and review saved changes" in reply
    assert (await service.get_state("agent-chat")).state.requirements["budget"].value == "20 triệu"
    mutation = next(fields for event, fields in events if event == "uc5.mutation.committed")
    assert mutation["mutation"] == "confirm"
    assert mutation["field_id"] == "budget"
    assert mutation["revision_before"] == 1
    assert mutation["revision_after"] == 2


async def test_invalid_analysis_output_is_rejected_without_any_state_change(test_db):
    service = await setup(test_db, {"title": "Shoes"})
    before = await service.get_state("agent-chat")
    invalid = {
        "extracted_requirements": [],
        "suggested_requirements": [],
        "missing_fields": [],
        "ambiguities": [],
        "conflicts": [],
        "reasons_for_suggestions": {},
        "skipped_fields": [],
    }
    with override_skill_models(
        {"analyze-project-requirements": TestModel(custom_output_args=invalid)}
    ):
        _, observed, _ = await turn(
            test_db,
            "hi",
            [[("consult_requirement_skill", {"skill": "analyze-project-requirements"})]],
        )
    assert any(
        result["code"] == "INVALID_SKILL_OUTPUT"
        for name, result in observed["tools"]
        if name == "consult_requirement_skill"
    )
    assert await service.get_state("agent-chat") == before


async def test_no_automatic_review_on_complete_requirements_or_edit_request(test_db):
    service = await setup(test_db, {"title": "Shoes", "description": "Website"})
    before = await service.get_state("agent-chat")
    await turn(
        test_db,
        "Tôi muốn sửa phần thanh toán.",
        [],
        message="Chưa thay đổi yêu cầu.",
        clarification="Bạn muốn sửa nội dung thanh toán như thế nào?",
    )
    assert await service.get_state("agent-chat") == before
    assert not await service.versions("agent-chat")


async def test_modification_invalidates_an_existing_approval(test_db):
    service = await setup(test_db, {"title": "Shoes", "description": "Website"})
    state = await service.get_state("agent-chat")
    spec = ProjectSpecification(
        title=state.state.requirements["title"], description=state.state.requirements["description"]
    )
    state = await service.prepare_review("agent-chat", state.revision, spec)
    snapshot = (await service.recover("agent-chat")).specification
    await service.approve("agent-chat", state.revision, snapshot.version, snapshot.content_hash)
    await turn(
        test_db,
        "Thêm VNPay vào yêu cầu.",
        [
            [
                (
                    "confirm_requirement",
                    {
                        "field_id": "payments",
                        "value": "VNPay",
                        "evidence": "Thêm VNPay vào yêu cầu.",
                    },
                )
            ]
        ],
    )
    state = (await service.get_state("agent-chat")).state
    assert state.stage.value == "COLLECTING"
    assert state.approved_by is None and state.current_specification is None
    assert (await service.versions("agent-chat"))[0] == snapshot
