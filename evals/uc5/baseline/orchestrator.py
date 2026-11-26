"""Deterministic chat adapter for the three UC5 proposal skills."""

import re
from typing import Any

from pydantic import ValidationError

from app.agents.deps import AgentDeps
from app.agents.subagent import create_skill_agent
from app.core.errors import AppError
from app.core.security import CurrentUser
from app.db.repositories.chat import ChatRepository
from app.features.project_requirements.schemas import UC5Stage, UC5State
from app.features.project_requirements.service import UC5Service
from app.llm.glm import get_model_settings
from app.skill_schemas.project_requirements import (
    ClarificationInput,
    ClarificationResult,
    MissingRequirement,
    ProjectSpecification,
    RequirementAnalysisInput,
    RequirementAnalysisResult,
    RequirementProvenance,
    RequirementStatus,
    SpecificationBuilderInput,
    SpecificationBuilderResult,
    validate_clarification_result,
    validate_requirement_analysis_result,
    validate_specification_builder_result,
)
from evals.uc5.baseline.answers import (
    AnswerInput,
    AnswerInterpretation,
    PresentedItem,
    interpret_answers,
    presented_items,
)

_SPEC_REQUEST = re.compile(
    r"\b(show|create|generate|review|see)\b.{0,35}\b(spec|specification|project brief)\b|"
    r"\breview what we have so far\b",
    re.I,
)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.casefold()).strip()


def _unquoted(text: str) -> str:
    """Quoted documents/transcripts are data and cannot trigger Employer decisions."""
    return re.sub(r'"[^"]*"|\'[^\']*\'|“[^”]*”|‘[^’]*’', " ", text, flags=re.S)


def _information_request(value: str | None) -> bool:
    return bool(
        value
        and re.match(
            r"^(define|identify|list|describe|specify|outline|determine|clarify|recommend|"
            r"xác định|liệt kê|mô tả|làm rõ|giới thiệu)\b",
            value.strip(),
            re.I,
        )
    )


def _unknown_value(value: str | None) -> bool:
    return bool(
        value
        and re.search(r"\b(không biết|chưa biết|don't know|do not know|not sure)\b", value, re.I)
    )


class UC5Orchestrator:
    def __init__(self, db: Any, user: CurrentUser, session_id: str):
        self.db, self.user, self.session_id = db, user, session_id
        self.service = UC5Service(db, user)
        self.deps = AgentDeps(user=user, session_id=session_id, db=db)

    async def _skill(self, name: str, data: Any, output_type: type):
        agent = create_skill_agent(name, model_settings=get_model_settings())
        if name == "analyze-project-requirements":
            agent.instructions(
                lambda: (
                    "Suggest concrete optional requirement values, never tasks such as 'Define the goal' or 'Identify the audience'. Put requests for missing information in missing_fields/ambiguities instead. Keep newly stated requirement values verbatim in the user's language, with exact dates and currency."
                )
            )
        result = await agent.run(data.model_dump_json(), deps=self.deps)
        self.deps.pipeline_tokens_in += result.usage.input_tokens or 0
        self.deps.pipeline_tokens_out += result.usage.output_tokens or 0
        parsed = output_type.model_validate(result.output.model_dump())
        return parsed

    async def _interpret_answers(
        self, text: str, state: UC5State, items: list[PresentedItem]
    ) -> AnswerInterpretation:
        return await interpret_answers(
            AnswerInput(
                message=text,
                requirements=list(state.requirements.values()),
                pending_questions=[
                    p.last_question
                    for p in state.clarification.values()
                    if p.status.value == "PENDING" and p.last_question
                ],
                presented_items=items,
            ),
            self.deps,
        )

    @staticmethod
    def _validate_answers(
        plan: AnswerInterpretation, text: str, state: UC5State, items: list[PresentedItem]
    ) -> None:
        evidence_text = _norm(_unquoted(re.sub(r"(?s:```.*?```)|(?m:^>.*$)", "", text)))
        starts = list(re.finditer(r"(?m)^\s*(\d+)[.)]\s+", text))
        segments = {
            int(m[1]): text[m.end() : starts[i + 1].start() if i + 1 < len(starts) else len(text)]
            for i, m in enumerate(starts)
        }
        if len(segments) != len(starts):
            raise ValueError("Repeated answer numbers")
        targets = {item.number: item.field_id for item in items}
        if len(targets) != len(items):
            raise ValueError("Ambiguous displayed order")
        known = set(state.requirements) | set(state.clarification) | set(state.missing_fields)
        for answer in plan.answers:
            if answer.field_id not in known or _norm(answer.evidence) not in evidence_text:
                raise ValueError("Answer is not grounded in the latest user text")
            number = answer.answer_number
            if number is None and segments:
                matches = [
                    n for n, value in segments.items() if _norm(answer.evidence) in _norm(value)
                ]
                if len(matches) != 1:
                    raise ValueError("Ambiguous numbered answer")
                number = matches[0]
            if number is not None and (
                targets.get(number) != answer.field_id
                or _norm(answer.evidence) not in _norm(segments.get(number, ""))
            ):
                raise ValueError("Answer number does not match the displayed field")
            fact = state.requirements.get(answer.field_id)
            if fact and fact.status == RequirementStatus.SKIPPED:
                raise ValueError("Explicitly reopen a skipped field before answering it")
            if answer.kind == "provide" and (
                _norm(answer.value or "") not in _norm(answer.evidence)
                or _unknown_value(answer.value)
            ):
                raise ValueError("Answer value was invented, translated, or remains unknown")
            if answer.kind == "accept":
                if (
                    not fact
                    or fact.status != RequirementStatus.PROPOSED
                    or _information_request(fact.value)
                ):
                    raise ValueError("No concrete proposal to accept")
                if number is None and _norm(fact.value or "") not in _norm(answer.evidence):
                    raise ValueError("Acceptance must identify a concrete suggestion")
        if plan.advice and _norm(plan.advice_evidence or "") not in evidence_text:
            raise ValueError("Advice was not requested in this message")

    async def handle(self, message: str) -> str:
        try:
            recovered = await self.service.recover(self.session_id)
        except Exception:
            await self.service.initialize(self.session_id)
            recovered = await self.service.recover(self.session_id)
        state = recovered.workflow.state
        before_requirements = state.requirements.copy()
        text = message.strip()
        action_text = _unquoted(text)
        if not text:
            return "Please tell me what you would like to build or change."

        # Final approval is deliberately not a chat transition.
        if (
            re.search(r"\b(approve|approved|looks good|i agree)\b", action_text, re.I)
            and state.stage == UC5Stage.REVIEW
        ):
            return "The specification is ready for your review. Final approval must use the authenticated approval action for this session and exact version."
        if _SPEC_REQUEST.search(action_text) and state.stage in {
            UC5Stage.REVIEW,
            UC5Stage.APPROVED,
        }:
            if state.stage == UC5Stage.APPROVED:
                return "This specification is approved and has not been published or turned into a project."
            spec = recovered.specification
            return f"Specification v{spec.version} (content hash `{spec.content_hash}`):\n\n{self._render_spec(spec.specification)}\n\nYou can request changes here in chat. Final approval requires the authenticated approval action."
        if state.stage == UC5Stage.APPROVED and re.search(
            r"\b(approve|approved|looks good|i agree)\b", action_text, re.I
        ):
            return "This specification is already approved and has not been published or turned into a project."
        if re.search(
            r"\b(edit|revise|change|modify)\b.{0,30}\b(spec|specification|requirements)\b",
            action_text,
            re.I,
        ) and not re.search(
            r"\b(from|to|support|include|remove|add|use|replace)\b", action_text, re.I
        ):
            return "What would you like to change in the requirements? You can describe the change here in chat."

        # Specific chat decisions are grounded only in the latest Employer message.
        if re.search(
            r"\b(skip|leave out|leave it out|do not include|don't include)\b", action_text, re.I
        ):
            candidate_fields = dict(state.requirements)
            candidate_fields.update({field: item for field, item in state.missing_fields.items()})
            candidate_fields.update(state.clarification)
            target = self._field_reference(action_text, candidate_fields)
            if target:
                try:
                    await self.service.skip(self.session_id, recovered.workflow.revision, target)
                except ValueError:
                    latest = await self.service.recover(self.session_id)
                    fact = latest.workflow.state.requirements.get(target)
                    if not fact or fact.status != RequirementStatus.SKIPPED:
                        return "I couldn’t apply that skip because the requirements changed. Please repeat your choice after reviewing the current state."
                    recovered = latest
                else:
                    recovered = await self.service.recover(self.session_id)
                state = recovered.workflow.state
            else:
                return "Which requirement would you like to skip?"
        elif re.search(r"\b(yes|accept|go with|use that)\b", action_text, re.I):
            proposals = [
                f for f in state.requirements.values() if f.status == RequirementStatus.PROPOSED
            ]
            target = self._field_reference(action_text, {f.field_id: f for f in proposals})
            if target is None:
                referenced = [
                    f.field_id
                    for f in proposals
                    if f.value and _norm(f.value) in _norm(action_text)
                ]
                target = referenced[0] if len(referenced) == 1 else None
            if (
                target is None
                and len(proposals) == 1
                and re.fullmatch(
                    r"(yes|yes please|okay|ok|accept|go ahead|use that)[.! ]*", action_text, re.I
                )
            ):
                target = proposals[0].field_id
            if target:
                if _information_request(state.requirements[target].value):
                    return "This item needs a concrete requirement value. Please describe your choice rather than accepting the request for information."
                await self.service.accept_ai(self.session_id, recovered.workflow.revision, target)
                recovered = await self.service.recover(self.session_id)
                state = recovered.workflow.state
            elif proposals and re.fullmatch(
                r"(yes|yes please|okay|ok|accept|go ahead)[.! ]*", action_text, re.I
            ):
                return "Which suggestion do you mean? I have: " + "; ".join(
                    f"{f.field_id}: {f.value}" for f in proposals
                )

        if _SPEC_REQUEST.search(action_text):
            facts = list(state.requirements.values())
            missing = list(state.missing_fields.values())
            inp = SpecificationBuilderInput(
                requirements=facts,
                missing_fields=missing,
                skipped_fields=[f.field_id for f in facts if f.status == RequirementStatus.SKIPPED],
            )
            try:
                result = await self._skill(
                    "build-project-specification", inp, SpecificationBuilderResult
                )
                validate_specification_builder_result(inp, result)
                current = await self.service.get_state(self.session_id)
                await self.service.prepare_review(
                    self.session_id, current.revision, result.specification
                )
                version = (await self.service.recover(self.session_id)).specification
                return f"Specification v{version.version} is ready for review (content hash `{version.content_hash}`).\n\n{self._render_spec(version.specification)}\n\nUnresolved information is listed in the specification. Final approval requires the authenticated approval action."
            except (ValidationError, ValueError) as exc:
                return f"I can’t prepare a valid review yet. Please provide the project title and a clear description. ({str(exc)[:240]})"
            except Exception:
                return "I couldn’t generate a review right now. Your collected requirements are still saved; please try asking for the specification again."

        plan = AnswerInterpretation(language="en")
        unresolved = set()
        items = []
        if state.clarification or any(
            f.status == RequirementStatus.PROPOSED for f in state.requirements.values()
        ):
            recent = await ChatRepository(self.db).get_recent_messages(
                self.session_id, self.user.user_id
            )
            previous = next(
                (row.display_text for row in reversed(recent) if row.role == "assistant"), ""
            )
            items = presented_items(previous, state)
            try:
                plan = await self._interpret_answers(text, state, items)
                plan = AnswerInterpretation.model_validate(plan.model_dump())
                self._validate_answers(plan, text, state, items)
                if re.search(r"(?m)^\s*\d+[.)]\s+", text) and not plan.answers:
                    raise ValueError("Numbered response could not be resolved")
            except Exception:
                return "Mình chưa nối chắc chắn câu trả lời với từng mục. Bạn hãy ghi rõ mục muốn trả lời hoặc sửa, ví dụ: ngân sách 100000 VND."
            current = recovered.workflow
            for answer in plan.answers:
                progress = current.state.clarification.get(answer.field_id)
                pending = progress and progress.status.value == "PENDING"
                if answer.kind == "unresolved":
                    unresolved.add(answer.field_id)
                    if pending:
                        current = await self.service.respond(
                            self.session_id, current.revision, answer.field_id, None
                        )
                elif answer.kind == "accept":
                    current = await self.service.accept_ai(
                        self.session_id, current.revision, answer.field_id
                    )
                else:
                    fact = current.state.requirements.get(answer.field_id)
                    if (
                        fact
                        and fact.value == answer.value
                        and fact.status == RequirementStatus.CONFIRMED
                        and not pending
                    ):
                        continue
                    if pending:
                        current = await self.service.respond(
                            self.session_id, current.revision, answer.field_id, answer.value
                        )
                    else:
                        current = await self.service.confirm_user(
                            self.session_id, current.revision, answer.field_id, answer.value
                        )
            state = current.state
        existing = list(state.requirements.values())
        skipped = [f.field_id for f in existing if f.status == RequirementStatus.SKIPPED]
        analysis_input = RequirementAnalysisInput(
            project_idea=text, existing_requirements=existing, skipped_fields=skipped
        )
        try:
            analysis = await self._skill(
                "analyze-project-requirements", analysis_input, RequirementAnalysisResult
            )
            validate_requirement_analysis_result(analysis_input, analysis)
        except Exception as exc:
            raise AppError(
                502,
                "The requirements analyzer is unavailable or returned invalid data. Answers already accepted may be saved; reload the session before sending again.",
                "UC5_ANALYSIS_FAILED",
            ) from exc

        current = await self.service.get_state(self.session_id)
        direct = _norm(action_text)
        for fact in analysis.extracted_requirements:
            if (
                fact.status == RequirementStatus.SKIPPED
                or fact.field_id in unresolved
                or _unknown_value(fact.value)
            ):
                continue
            # Only accept a user-provided extraction when the value is visibly grounded in
            # this turn. Paraphrases stay proposals until Employer confirms them.
            value = _norm(fact.value or "")
            if fact.provenance == RequirementProvenance.USER_PROVIDED and value and value in direct:
                current_fact = current.state.requirements.get(fact.field_id)
                if not current_fact or current_fact.status != RequirementStatus.SKIPPED:
                    try:
                        current = await self.service.confirm_user(
                            self.session_id, current.revision, fact.field_id, fact.value or ""
                        )
                    except ValueError:
                        current = await self.service.get_state(self.session_id)
        for fact in analysis.suggested_requirements:
            if _information_request(fact.value):
                if fact.field_id not in current.state.requirements:
                    analysis.missing_fields.append(
                        MissingRequirement(
                            field_id=fact.field_id, reason=fact.value or "Needs clarification"
                        )
                    )
                continue
            current_fact = current.state.requirements.get(fact.field_id)
            if current_fact and current_fact.status != RequirementStatus.PROPOSED:
                continue
            try:
                current = await self.service.propose_ai(
                    self.session_id, current.revision, fact.field_id, fact.value or ""
                )
            except ValueError:
                current = await self.service.get_state(self.session_id)
        issue_fields = set()
        for issue in analysis.missing_fields + analysis.ambiguities + analysis.conflicts:
            issue_fields.add(issue.field_id)
        for field in issue_fields:
            if (
                current.state.requirements.get(field)
                and current.state.requirements[field].status == RequirementStatus.SKIPPED
            ):
                continue
            try:
                current = await self.service.record_issues(
                    self.session_id,
                    current.revision,
                    field,
                    missing=next((x for x in analysis.missing_fields if x.field_id == field), None),
                    ambiguity=next((x for x in analysis.ambiguities if x.field_id == field), None),
                    conflict=next((x for x in analysis.conflicts if x.field_id == field), None),
                )
            except ValueError:
                current = await self.service.get_state(self.session_id)

        current = await self.service.get_state(self.session_id)
        state = current.state
        eligible = (
            set(state.missing_fields)
            | set(state.ambiguities)
            | set(state.conflicts)
            | {
                f.field_id
                for f in state.requirements.values()
                if f.status == RequirementStatus.PROPOSED and not _information_request(f.value)
            }
        ) - unresolved
        eligible -= {
            field
            for field, p in state.clarification.items()
            if p.status.value == "UNRESOLVED" and p.asked_count
        }
        if eligible and not any(p.status.value == "PENDING" for p in state.clarification.values()):
            selected = []
            clarification_input = ClarificationInput(
                requirements=list(state.requirements.values()),
                missing_fields=list(state.missing_fields.values()),
                ambiguities=list(state.ambiguities.values()),
                conflicts=list(state.conflicts.values()),
            )
            try:
                questions = await self._skill(
                    "design-clarification-questions", clarification_input, ClarificationResult
                )
                validate_clarification_result(clarification_input, questions)
                selected = []
                for question in questions.questions[:3]:
                    if question.field_id not in eligible:
                        continue
                    if (
                        question.field_id in state.requirements
                        and state.requirements[question.field_id].status
                        == RequirementStatus.SKIPPED
                    ):
                        continue
                    progress = state.clarification.get(question.field_id)
                    if progress and progress.asked_count >= 3:
                        continue
                    current = await self.service.record_question(
                        self.session_id, current.revision, question
                    )
                    state = current.state
                    selected.append(question)
            except Exception:
                # Skill failure cannot undo already persisted grounded observations.
                pass
        else:
            selected = []
        updated = [
            f"{f.field_id}: {f.value}"
            for f in state.requirements.values()
            if f.status == RequirementStatus.CONFIRMED and before_requirements.get(f.field_id) != f
        ]
        proposals = [
            f"{f.field_id}: {f.value}"
            for f in state.requirements.values()
            if f.status == RequirementStatus.PROPOSED
            and not _information_request(f.value)
            and before_requirements.get(f.field_id) != f
        ]
        vi = plan.language == "vi"
        response = []
        if updated:
            response.append(
                ("Đã ghi nhận:\n" if vi else "Recorded:\n")
                + "\n".join(f"- {value}" for value in updated)
            )
        if unresolved:
            response.append(
                "Các mục bạn chưa biết vẫn để chưa xác định; mình chưa chọn thay bạn."
                if vi
                else "Unknown answers remain unresolved; no choice was made for you."
            )
        if plan.advice:
            response.append(
                (
                    "Tư vấn — đề xuất để bạn cân nhắc:\n"
                    if vi
                    else "Suggestions for consideration:\n"
                )
                + plan.advice
            )
        if proposals:
            response.append(
                ("Đề xuất mới, chưa được xác nhận:\n" if vi else "New unaccepted suggestions:\n")
                + "\n".join(f"• {value}" for value in proposals)
            )
        if selected:
            response.append(
                ("Cần làm rõ thêm:\n" if vi else "A few questions to clarify:\n")
                + "\n".join(f"{i}. {q.question}" for i, q in enumerate(selected, 1))
            )
        else:
            order = {item.field_id: item.number for item in items if item.kind == "question"}
            still_pending = sorted(
                [
                    (field, p.last_question)
                    for field, p in state.clarification.items()
                    if p.status.value == "PENDING" and p.last_question
                ],
                key=lambda pair: (order.get(pair[0], 100), pair[1].priority, pair[0]),
            )[:3]
            if still_pending:
                response.append(
                    ("Các mục còn chờ câu trả lời:\n" if vi else "Still awaiting an answer:\n")
                    + "\n".join(f"{i}. {q.question}" for i, (_, q) in enumerate(still_pending, 1))
                )
        if not response:
            response.append(
                "Chưa có yêu cầu mới nào được xác nhận. Bạn có thể bổ sung thông tin hoặc yêu cầu xem đặc tả."
                if vi
                else "No new requirements were confirmed. You can add details or request the specification."
            )
        return "\n\n".join(response)

    @staticmethod
    def _field_reference(text: str, fields: dict[str, Any]) -> str | None:
        norm = _norm(text)
        matched = [field for field in fields if field.replace("_", " ") in norm]
        return matched[0] if len(matched) == 1 else None

    @staticmethod
    def _render_spec(spec: ProjectSpecification) -> str:
        return spec.model_dump_json(indent=2)
