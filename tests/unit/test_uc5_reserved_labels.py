"""Reserved identifier grammar; no semantic classification or sanitizing repair."""

import json

import pytest
from pydantic import ValidationError

from app.features.chat.service import ChatService
from app.features.project_requirements.agent import uc5_agent
from app.features.project_requirements.diagnostics import synthetic_evidence
from app.features.project_requirements.presentation import Advisory, AdvisoryOption, render_advisory
from tests.unit.test_uc5_agent_tools import OWNER, scripted, setup
from tests.unit.test_uc5_trace_evidence import json_trace as _json_trace

json_trace = _json_trace


def advisory(label):
    return {
        "topic": "budget",
        "options": [{"label": label, "considerations": ["lower_initial_cost"]}],
    }


@pytest.mark.parametrize(
    "label",
    [
        "Approved",
        "Saved",
        "Published",
        "saved-successfully",
        "aPpRoVeD",
        "Review",
        "Approval",
        "Confirm",
        "Accepted",
        "Created",
        "Completed",
        "Persisted",
        "Submitting",
        "Done",
        "Success",
        "VueApproved",
        *[f"Ap{separator}prov{separator}ed" for separator in ".+#/_-"],
        "Vue/s.a.v.e.d",
        "P.U+B#L/I_S-H.E.D",
        "React/approved-successfully",
    ],
)
def test_schema_rejects_reserved_labels(label):
    with pytest.raises(ValidationError, match="reserved"):
        Advisory.model_validate(advisory(label))


@pytest.mark.parametrize(
    "label", ["Vue", "React", "Node.js", "C++", "C#", "Next.js", "PostgreSQL", "100VND"]
)
def test_valid_advice_identifiers_still_render(label):
    result = render_advisory(Advisory.model_validate(advisory(label)))
    assert f"`{label}`" in result and "Unconfirmed advice" in result


@pytest.mark.parametrize("bypass", ["mutation", "copy", "construct"])
def test_renderer_revalidates_mutated_model_instead_of_emitting_reserved_label(bypass):
    data = Advisory.model_validate(advisory("Vue"))
    if bypass == "mutation":
        data.options[0].label = "Approved"
    elif bypass == "copy":
        data.options[0] = data.options[0].model_copy(update={"label": "Approved"})
    else:
        data.options[0] = AdvisoryOption.model_construct(
            label="Approved", considerations=["quick_setup"]
        )
    with pytest.raises(ValidationError, match="reserved"):
        render_advisory(data)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "label", ["Approved", "Saved", "Published", "saved-successfully", "Vue/s.a.v.e.d"]
)
async def test_reserved_output_fails_without_losing_partial_commit_or_raw_evidence(
    test_db, json_trace, stream, label
):
    service = await setup(test_db)
    evidence = []
    model, observed = scripted(
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "100 VND", "evidence": "100 VND"},
                )
            ]
        ],
        message="Private original narrative",
        advisory=advisory(label),
    )
    with (
        synthetic_evidence(
            case_id="reserved", case_run_id="execution01", sink=evidence.append, synthetic_data=True
        ),
        uc5_agent.override(model=model),
    ):
        chat = ChatService(test_db)
        if stream:
            chunks = []
            async for chunk in chat.stream_chat_turn(OWNER, "100 VND", session_id="agent-chat"):
                if chunk.startswith("event: delta"):
                    assert any(row["event"] == "uc5.verifier.verdict" for row in json_trace())
                chunks.append(chunk)
            reply = "\n".join(
                json.loads(chunk.split("data: ", 1)[1])["text"]
                for chunk in chunks
                if chunk.startswith("event: delta")
            )
        else:
            reply = (await chat.send_message(OWNER, "100 VND", session_id="agent-chat")).reply
    verdict = next(row for row in json_trace() if row["event"] == "uc5.verifier.verdict")
    assert not verdict["passed"] and not verdict["evidence"]["output_completed"]
    assert verdict["case_id"] == "reserved"
    assert "OUTPUT_INCOMPLETE" in str(verdict["failures"])
    assert f"`{label}`" not in reply and "Private original narrative" not in reply
    assert "Saved changes remain" in reply
    current = await service.get_state("agent-chat")
    assert current.revision == 2 and current.state.requirements["budget"].value == "100 VND"
    assert current.state.stage == "COLLECTING" and current.state.approved_by is None
    assert not await service.versions("agent-chat")
    assert observed["requests"] >= 3  # Business call, invalid finish, output retry.
    raw = next(row for row in evidence if row["event"] == "uc5.model_messages")
    assert label in json.dumps(raw) and "Private original narrative" in json.dumps(raw)
    assert "Private original narrative" not in json.dumps(json_trace())
