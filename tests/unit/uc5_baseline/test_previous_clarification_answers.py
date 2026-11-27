"""Regression cases from the numbered Vietnamese consultation."""

import json
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from app.core.security import CurrentUser
from app.db.models import ChatSession
from app.db.repositories.chat import ChatRepository
from app.features.project_requirements.service import UC5Service
from app.skill_schemas.project_requirements import (
    ClarificationQuestion,
    ClarificationResult,
    RequirementAnalysisResult,
)
from evals.uc5.baseline.answers import (
    Answer,
    AnswerInterpretation,
    answer_agent,
    presented_items,
)
from evals.uc5.baseline.orchestrator import UC5Orchestrator
from evals.uc5.legacy_fixture import seed_historical_v1

USER = CurrentUser(user_id="answer-owner")


async def consultation(db, fields, questions=True):
    db.add(ChatSession(id="answers", user_id=USER.user_id, title="Shoes"))
    await db.commit()
    await seed_historical_v1(db, USER, "answers")
    service = UC5Service(db, USER)
    current = await service.initialize("answers")
    lines = []
    for i, field in enumerate(fields, 1):
        if questions:
            question = ClarificationQuestion(
                field_id=field, question=f"What is your {field}?", priority=1, can_skip=True
            )
            current = await service.record_question("answers", current.revision, question)
            lines.append(f"{i}. {question.question}")
        else:
            value = f"Define the {field}"
            current = await service.propose_ai("answers", current.revision, field, value)
            lines.append(f"• {field}: {value}")
    await ChatRepository(db).save_turn(
        "answers", USER.user_id, "A landing page for shoes", "\n".join(lines), [], []
    )
    return service, UC5Orchestrator(db, USER, "answers")


def quiet_analysis(orchestrator, service, monkeypatch):
    async def skill(name, data, output):
        if name == "design-clarification-questions":
            return ClarificationResult(questions=[])
        current = await service.get_state("answers")
        return RequirementAnalysisResult(
            extracted_requirements=list(current.state.requirements.values()),
            suggested_requirements=[],
            missing_fields=[],
            ambiguities=[],
            conflicts=[],
            reasons_for_suggestions={},
            skipped_fields=[],
        )

    monkeypatch.setattr(orchestrator, "_skill", skill)


async def test_numbered_answers_resolve_actual_display_order_after_reconnect(test_db, monkeypatch):
    # Dict order is deliberately different from the field's alphabetical order.
    fields = ["landing_page_objective", "budget", "technical_requirements"]
    service, orchestrator = await consultation(test_db, fields)
    answers = ["Bán giày", "100000 VND", "website"]
    plan = AnswerInterpretation(
        language="vi",
        answers=[
            Answer(field_id=field, kind="provide", value=value, evidence=value, answer_number=i)
            for i, (field, value) in enumerate(zip(fields, answers), 1)
        ],
    )
    monkeypatch.setattr(orchestrator, "_interpret_answers", AsyncMock(return_value=plan))
    quiet_analysis(orchestrator, service, monkeypatch)
    reply = await orchestrator.handle("1. Bán giày\n2. 100000 VND\n3. website")
    state = (await service.recover("answers")).workflow.state
    for field, value in zip(fields, answers):
        assert state.requirements[field].value == value
        assert state.requirements[field].status.value == "CONFIRMED"
        assert state.requirements[field].provenance.value == "USER_PROVIDED"
        assert state.clarification[field].status.value == "ANSWERED"
        assert state.clarification[field].asked_count == 1
    assert "100000 VND" in reply
    assert "What is your" not in reply


async def test_eight_answers_replace_placeholder_proposals_without_repeating_them(
    test_db, monkeypatch
):
    fields = [
        "landing_page_objective",
        "target_audience",
        "key_features",
        "design_requirements",
        "content_requirements",
        "technical_requirements",
        "timeline",
        "business_model",
    ]
    values = [
        "Quảng bá",
        "người mua là giới trẻ",
        "giới thiệu về shop",
        "màu xanh dương",
        "image và text",
        "tôi không biết",
        "31/12/2026",
        "Website quảng bá thôi nên là không có bán ở đây",
    ]
    service, orchestrator = await consultation(test_db, fields, questions=False)
    plan = AnswerInterpretation(
        language="vi",
        answers=[
            Answer(
                field_id=field,
                kind="unresolved" if i == 6 else "provide",
                value=None if i == 6 else value,
                evidence=value,
                answer_number=i,
            )
            for i, (field, value) in enumerate(zip(fields, values), 1)
        ],
    )
    monkeypatch.setattr(orchestrator, "_interpret_answers", AsyncMock(return_value=plan))
    quiet_analysis(orchestrator, service, monkeypatch)
    reply = await orchestrator.handle(
        "\n".join(f"{i}. {value}" for i, value in enumerate(values, 1))
    )
    state = (await service.recover("answers")).workflow.state
    assert state.requirements["timeline"].value == "31/12/2026"
    assert state.requirements["design_requirements"].value == "màu xanh dương"
    assert state.requirements["technical_requirements"].status.value == "PROPOSED"
    assert "Define the" not in reply
    assert "31/12/2026" in reply


@pytest.mark.parametrize(
    "answer",
    [
        Answer(
            field_id="budget",
            kind="provide",
            value="1000000 VND",
            evidence="100000 VND",
            answer_number=1,
        ),
        Answer(
            field_id="budget",
            kind="provide",
            value="100000 VND",
            evidence="100000 VND",
            answer_number=2,
        ),
        Answer(
            field_id="invented",
            kind="provide",
            value="100000 VND",
            evidence="100000 VND",
            answer_number=1,
        ),
    ],
)
async def test_invalid_interpretation_cannot_confirm_or_resolve_anything(
    test_db, monkeypatch, answer
):
    service, orchestrator = await consultation(test_db, ["budget"])
    before = await service.get_state("answers")
    monkeypatch.setattr(
        orchestrator,
        "_interpret_answers",
        AsyncMock(return_value=AnswerInterpretation(language="vi", answers=[answer])),
    )
    quiet_analysis(orchestrator, service, monkeypatch)
    await orchestrator.handle("1. 100000 VND")
    assert await service.get_state("answers") == before


async def test_unknown_response_is_not_fabricated_or_immediately_reasked(test_db, monkeypatch):
    service, orchestrator = await consultation(test_db, ["budget"])
    monkeypatch.setattr(
        orchestrator,
        "_interpret_answers",
        AsyncMock(
            return_value=AnswerInterpretation(
                language="vi",
                answers=[Answer(field_id="budget", kind="unresolved", evidence="Chưa biết")],
            )
        ),
    )
    quiet_analysis(orchestrator, service, monkeypatch)
    await orchestrator.handle("Chưa biết")
    state = (await service.recover("answers")).workflow.state
    assert "budget" not in state.requirements
    assert state.clarification["budget"].status.value == "UNRESOLVED"
    assert state.clarification["budget"].asked_count == 1


@pytest.mark.parametrize(
    "text,value,language",
    [
        ("1. Bán giày", "Bán giày", "vi"),
        ("1. Promote my shoe shop", "Promote my shoe shop", "en"),
    ],
)
async def test_scripted_answer_agent_receives_actual_question_context(
    test_db, monkeypatch, text, value, language
):
    service, orchestrator = await consultation(test_db, ["goal"])
    quiet_analysis(orchestrator, service, monkeypatch)

    async def model(messages, info):
        data = json.loads(
            next(p.content for p in messages[-1].parts if isinstance(p, UserPromptPart))
        )
        assert data["message"] == text
        assert data["pending_questions"][0]["field_id"] == "goal"
        assert data["presented_items"][0]["number"] == 1
        assert not info.function_tools
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "language": language,
                        "answers": [
                            {
                                "field_id": "goal",
                                "kind": "provide",
                                "value": value,
                                "evidence": value,
                                "answer_number": 1,
                            }
                        ],
                    },
                )
            ]
        )

    with answer_agent.override(model=FunctionModel(model)):
        await orchestrator.handle(text)
    state = (await service.recover("answers")).workflow.state
    assert state.requirements["goal"].value == value
    assert orchestrator.deps.pipeline_tokens_in > 0


async def test_display_order_does_not_depend_on_state_dictionary_order(test_db):
    service, _ = await consultation(test_db, ["goal", "budget", "platform"])
    state = (await service.get_state("answers")).state
    state.clarification = dict(sorted(state.clarification.items()))
    display = "1. What is your goal?\n2. What is your budget?\n3. What is your platform?"
    assert [(item.number, item.field_id) for item in presented_items(display, state)] == [
        (1, "goal"),
        (2, "budget"),
        (3, "platform"),
    ]


async def test_answer_from_quoted_document_is_not_confirmed(test_db, monkeypatch):
    service, orchestrator = await consultation(test_db, ["budget"])
    before = await service.get_state("answers")
    monkeypatch.setattr(
        orchestrator,
        "_interpret_answers",
        AsyncMock(
            return_value=AnswerInterpretation(
                language="vi",
                answers=[
                    Answer(
                        field_id="budget",
                        kind="provide",
                        value="100000 VND",
                        evidence="100000 VND",
                        answer_number=1,
                    )
                ],
            )
        ),
    )
    quiet_analysis(orchestrator, service, monkeypatch)
    await orchestrator.handle('Tài liệu ghi: "1. 100000 VND"')
    assert await service.get_state("answers") == before


async def test_placeholder_tasks_are_not_persisted_as_ai_requirements(test_db, monkeypatch):
    service, orchestrator = await consultation(test_db, [])

    async def skill(name, data, output):
        if name == "design-clarification-questions":
            return ClarificationResult(questions=[])
        return RequirementAnalysisResult(
            extracted_requirements=[],
            suggested_requirements=[
                {
                    "field_id": "target_audience",
                    "value": "Identify the target audience",
                    "provenance": "AI_SUGGESTED",
                    "status": "PROPOSED",
                }
            ],
            reasons_for_suggestions={"target_audience": "Need an audience"},
            missing_fields=[],
            ambiguities=[],
            conflicts=[],
            skipped_fields=[],
        )

    monkeypatch.setattr(orchestrator, "_skill", skill)
    reply = await orchestrator.handle("A promotional website for shoes")
    state = (await service.get_state("answers")).state
    assert "target_audience" not in state.requirements
    assert "target_audience" in state.missing_fields
    assert "Identify the target audience" not in reply


async def test_short_unnumbered_answer_resolves_one_pending_question(test_db, monkeypatch):
    service, orchestrator = await consultation(test_db, ["platform"])
    monkeypatch.setattr(
        orchestrator,
        "_interpret_answers",
        AsyncMock(
            return_value=AnswerInterpretation(
                language="vi",
                answers=[
                    Answer(field_id="platform", kind="provide", value="website", evidence="website")
                ],
            )
        ),
    )
    quiet_analysis(orchestrator, service, monkeypatch)
    await orchestrator.handle("website")
    state = (await service.recover("answers")).workflow.state
    assert state.requirements["platform"].value == "website"
    assert state.clarification["platform"].status.value == "ANSWERED"


async def test_partial_answer_only_displays_remaining_pending_questions(test_db, monkeypatch):
    service, orchestrator = await consultation(test_db, ["goal", "budget"])
    monkeypatch.setattr(
        orchestrator,
        "_interpret_answers",
        AsyncMock(
            return_value=AnswerInterpretation(
                language="vi",
                answers=[
                    Answer(
                        field_id="goal",
                        kind="provide",
                        value="Quảng bá",
                        evidence="Quảng bá",
                        answer_number=1,
                    )
                ],
            )
        ),
    )
    quiet_analysis(orchestrator, service, monkeypatch)
    reply = await orchestrator.handle("1. Quảng bá")
    state = (await service.recover("answers")).workflow.state
    assert "What is your goal?" not in reply
    assert "What is your budget?" in reply
    assert state.clarification["goal"].status.value == "ANSWERED"
    assert state.clarification["budget"].status.value == "PENDING"
    assert state.clarification["budget"].asked_count == 1


async def test_explicit_question_numbers_override_unnumbered_suggestion_bullets(test_db):
    service, _ = await consultation(test_db, ["goal"])
    current = await service.get_state("answers")
    current = await service.propose_ai("answers", current.revision, "tech_stack", "Vue")
    items = presented_items("• tech_stack: Vue\n1. What is your goal?", current.state)
    assert [(item.number, item.field_id) for item in items] == [(1, "goal")]
