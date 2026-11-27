"""Run the same persistence contract on file SQLite and optional PostgreSQL.

The PostgreSQL fixture creates only UC5/chat/checkpoint tables in a unique schema;
it never resets or truncates an existing application database.
"""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.security import CurrentUser
from app.db.models import (
    Base,
    ChatSession,
    TaskCheckpoint,
    UC5RequirementChange,
    UC5RequirementSession,
)
from app.db.repositories.project_requirements import (
    UC5AccessDenied,
    UC5ConcurrentUpdate,
    UC5Repository,
)
from app.features.project_drafts.routing import DraftConflict
from app.features.project_requirements.domain import UC5Workflow, content_hash
from app.features.project_requirements.schemas import UC5Stage
from app.features.project_requirements.service import UC5Service
from app.skill_schemas.project_requirements import ClarificationQuestion, ProjectSpecification
from evals.uc5.legacy_fixture import seed_historical_v1

pytestmark = pytest.mark.integration
EMPLOYER = CurrentUser(user_id="employer-a", role="USER")
OTHER = CurrentUser(user_id="employer-b", role="ROLE_USER")


@pytest.fixture(params=["sqlite", "postgresql"])
async def uc5_maker(request, tmp_path):
    schema = "uc5_test_" + uuid.uuid4().hex
    if request.param == "postgresql":
        url = os.environ.get("TEST_PG_URL")
        if not url:
            pytest.skip("TEST_PG_URL not set")
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'uc5.db'}")

        @event.listens_for(engine.sync_engine, "connect")
        def foreign_keys(connection, record):
            connection.execute("PRAGMA foreign_keys=ON")

    tables = [
        Base.metadata.tables[name]
        for name in (
            "chat_sessions",
            "project_drafts",
            "task_checkpoints",
            "uc5_requirement_sessions",
            "uc5_requirement_changes",
            "uc5_specification_versions",
        )
    ]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add_all(
            [
                ChatSession(id="chat-a", user_id=EMPLOYER.user_id, title="Project A"),
                ChatSession(id="chat-b", user_id=EMPLOYER.user_id, title="Project B"),
                ChatSession(id="chat-other", user_id=OTHER.user_id, title="Other project"),
            ]
        )
        await db.commit()
    yield maker
    if request.param == "postgresql":
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await engine.dispose()


def question(field="budget", can_skip=True):
    return ClarificationQuestion(
        field_id=field, question="What is the budget?", priority=1, can_skip=can_skip
    )


async def initialized(maker):
    async with maker() as db:
        await seed_historical_v1(db, EMPLOYER, "chat-a")
        return await UC5Service(db, EMPLOYER).initialize("chat-a")


async def review_ready(service, current):
    current = await service.confirm_user("chat-a", current.revision, "title", "Project Alpha")
    current = await service.confirm_user(
        "chat-a", current.revision, "description", "Build an application"
    )
    spec = ProjectSpecification(
        title=current.state.requirements["title"],
        description=current.state.requirements["description"],
    )
    return current, spec


async def test_initialization_ownership_isolation(uc5_maker):
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        await seed_historical_v1(db, EMPLOYER, "chat-a")
        first = await service.initialize("chat-a")
        assert first.revision == 1 and first.state.stage == UC5Stage.COLLECTING
        assert (await service.initialize("chat-a")) == first
        await service.propose_ai("chat-a", 1, "tech_stack", "React")
        await seed_historical_v1(db, EMPLOYER, "chat-b")
        second = await service.initialize("chat-b")
        assert second.state.requirements == {}
        assert second.state.session_id != first.state.session_id
        for action in (
            service.initialize,
            service.get_state,
            service.history,
            service.versions,
            service.recover,
        ):
            with pytest.raises(UC5AccessDenied):
                await action("chat-other")
        with pytest.raises(UC5AccessDenied):
            await service.confirm_user("chat-other", 1, "budget", "100")
        # Core and Gateway use USER for an authenticated account; Employer is a workspace persona.
        user_service = UC5Service(db, CurrentUser(user_id=EMPLOYER.user_id, role="USER"))
        assert (await user_service.recover("chat-a")).workflow.state.user_id == EMPLOYER.user_id
        with pytest.raises(UC5AccessDenied):
            UC5Service(db, CurrentUser(user_id=EMPLOYER.user_id, role="ADMIN"))
        with pytest.raises((UC5AccessDenied, DraftConflict)):
            await UC5Service(db, OTHER).recover("chat-a")
        with pytest.raises(UC5AccessDenied):
            await service.initialize("nonexistent")


async def test_requirements_history_and_restart(uc5_maker):
    await initialized(uc5_maker)
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        current = await service.propose_ai("chat-a", 1, " Tech-Stack ", "React")
        assert current.state.requirements["tech_stack"].status == "PROPOSED"
        current = await service.accept_ai("chat-a", current.revision, "tech_stack")
        fact = current.state.requirements["tech_stack"]
        assert fact.provenance == "AI_SUGGESTED" and fact.status == "CONFIRMED"
        count = len(await service.history("chat-a"))
        with pytest.raises(ValueError):
            await service.propose_ai("chat-a", current.revision, "tech_stack", "Angular")
        assert len(await service.history("chat-a")) == count
        current = await service.confirm_user("chat-a", current.revision, "tech_stack", "Vue")
        history = await service.history("chat-a")
        change = history[-1]
        assert change.old_value == fact.model_dump(mode="json")
        assert change.new_value["value"] == "Vue"
        assert change.new_value["provenance"] == "USER_PROVIDED"
        assert change.actor_type == "EMPLOYER" and change.actor_id == EMPLOYER.user_id
        assert history[1].actor_type == "AI" and history[1].actor_id == "uc5_agent"
        assert not await service.versions("chat-a")
    # Fresh DB session, service and repository simulate application restart.
    async with uc5_maker() as db:
        recovered = await UC5Service(db, EMPLOYER).recover("chat-a")
        assert recovered.workflow == current
        assert '"Vue"' in recovered.context and '"CONFIRMED"' in recovered.context
        assert recovered.specification is None


async def test_clarification_skip_reopen_and_pending_recovery(uc5_maker):
    await initialized(uc5_maker)
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        current = await service.record_question("chat-a", 1, question())
        with pytest.raises(ValueError):
            await service.record_question("chat-a", current.revision, question())
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        recovered = await service.recover("chat-a")
        progress = recovered.workflow.state.clarification["budget"]
        assert progress.status == "PENDING" and progress.asked_count == 1
        current = await service.respond("chat-a", current.revision, "budget", None)
        assert current.state.clarification["budget"].status == "UNRESOLVED"
        current = await service.record_question("chat-a", current.revision, question())
        assert current.state.clarification["budget"].asked_count == 2
        current = await service.skip("chat-a", current.revision, "budget")
        assert current.state.requirements["budget"].value is None
        assert current.state.requirements["budget"].status == "SKIPPED"
        assert current.state.clarification["budget"].status == "SKIPPED"
        for action in (
            lambda: service.record_question("chat-a", current.revision, question()),
            lambda: service.confirm_user("chat-a", current.revision, "budget", "100"),
        ):
            with pytest.raises(ValueError):
                await action()
        current = await service.reopen("chat-a", current.revision, "budget")
        assert "budget" not in current.state.requirements
        assert "budget" in current.state.missing_fields
        current = await service.record_question("chat-a", current.revision, question())
        current = await service.respond("chat-a", current.revision, "budget", "100")
        assert current.state.clarification["budget"].asked_count == 3
        assert current.state.clarification["budget"].status == "ANSWERED"
        assert len(current.state.clarification) == 1
        assert not current.state.missing_fields


async def test_versions_approval_and_stale_content(uc5_maker):
    current = await initialized(uc5_maker)
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        current, spec = await review_ready(service, current)
        with pytest.raises(ValueError):
            await service.approve("chat-a", current.revision, 1, "f" * 64)
        current = await service.prepare_review("chat-a", current.revision, spec)
        first = (await service.versions("chat-a"))[0]
        assert first.version == 1 and first.content_hash == content_hash(spec)
        with pytest.raises(ValueError):
            await service.prepare_review("chat-a", current.revision, spec)
        with pytest.raises(ValueError):
            await service.approve("chat-a", current.revision, 1, "f" * 64)
        current = await service.approve("chat-a", current.revision, 1, first.content_hash)
        assert current.state.stage == UC5Stage.APPROVED
        current = await service.confirm_user("chat-a", current.revision, "title", "Project Beta")
        assert current.state.stage == UC5Stage.COLLECTING
        assert current.state.approved_by is None and current.state.current_specification is None
        assert len(await service.versions("chat-a")) == 1
        spec.title = current.state.requirements["title"]
        current = await service.prepare_review("chat-a", current.revision, spec)
        versions = await service.versions("chat-a")
        assert [v.version for v in versions] == [1, 2]
        assert versions[0] == first and versions[1].content_hash != first.content_hash
        with pytest.raises(ValueError):
            await service.approve("chat-a", current.revision, 1, first.content_hash)
        recovered = await service.recover("chat-a")
        assert recovered.specification == versions[1]
        cp = await db.scalar(
            select(TaskCheckpoint)
            .where(TaskCheckpoint.session_id == "chat-a")
            .order_by(TaskCheckpoint.checkpoint_seq.desc())
            .limit(1)
        )
        assert cp.stage == "REVIEW" and cp.constraints == [] and cp.decisions == []
        current = await service.request_revision("chat-a", current.revision)
        assert current.state.stage == UC5Stage.COLLECTING
        with pytest.raises(ValueError):
            await service.request_revision("chat-a", current.revision)


async def test_state_history_checkpoint_atomicity(uc5_maker, monkeypatch):
    initial = await initialized(uc5_maker)
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        monkeypatch.setattr(
            service.repo, "_checkpoint", AsyncMock(side_effect=RuntimeError("simulated crash"))
        )
        with pytest.raises(RuntimeError, match="simulated crash"):
            await service.propose_ai("chat-a", initial.revision, "platform", "Web")
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        assert await service.get_state("chat-a") == initial
        assert len(await service.history("chat-a")) == 1
        assert len((await db.scalars(select(TaskCheckpoint))).all()) == 1


async def test_concurrent_writes_and_version_allocation(uc5_maker):
    initial = await initialized(uc5_maker)
    async with uc5_maker() as db:
        current, spec = await review_ready(UC5Service(db, EMPLOYER), initial)
    async with uc5_maker() as db1, uc5_maker() as db2:
        repo1, repo2 = UC5Repository(db1, EMPLOYER), UC5Repository(db2, EMPLOYER)
        one = UC5Workflow((await repo1.get("chat-a")).state)
        two = UC5Workflow((await repo2.get("chat-a")).state)
        one.prepare_review(spec, 1)
        two.prepare_review(spec, 1)
        results = await asyncio.gather(
            repo1.save(one, current.revision),
            repo2.save(two, current.revision),
            return_exceptions=True,
        )
        assert sum(not isinstance(r, Exception) for r in results) == 1
        assert sum(isinstance(r, UC5ConcurrentUpdate) for r in results) == 1
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        assert len(await service.versions("chat-a")) == 1
        before = await service.get_state("chat-a")
        after = await service.confirm_user("chat-a", before.revision, "platform", "Web")
        with pytest.raises(UC5ConcurrentUpdate):
            await service.confirm_user("chat-a", before.revision, "budget", "100")
        assert (await service.get_state("chat-a")) == after
        assert "budget" not in after.state.requirements


async def test_database_one_to_one_and_owner_tampering(uc5_maker):
    from sqlalchemy.exc import IntegrityError

    initial = await initialized(uc5_maker)
    async with uc5_maker() as db:
        db.add(
            UC5RequirementSession(
                session_id="chat-a",
                user_id=EMPLOYER.user_id,
                state=initial.state.model_dump(mode="json"),
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()
        row = await db.get(UC5RequirementSession, "chat-a")
        row.user_id = OTHER.user_id
        await db.commit()
        with pytest.raises((UC5AccessDenied, DraftConflict)):
            await UC5Service(db, EMPLOYER).recover("chat-a")
        with pytest.raises((UC5AccessDenied, DraftConflict)):
            await UC5Service(db, OTHER).recover("chat-a")


async def test_immutable_history_and_snapshots(uc5_maker):
    from app.db.models import UC5SpecificationVersion

    current = await initialized(uc5_maker)
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        current, spec = await review_ready(service, current)
        await service.prepare_review("chat-a", current.revision, spec)
        version = await db.get(UC5SpecificationVersion, ("chat-a", 1))
        version.content_hash = "f" * 64
        with pytest.raises(ValueError, match="immutable"):
            await db.commit()
        await db.rollback()
        change = await db.scalar(select(UC5RequirementChange).limit(1))
        change.actor_id = "someone-else"
        with pytest.raises(ValueError, match="immutable"):
            await db.commit()
        await db.rollback()
        assert (await service.versions("chat-a"))[0].content_hash == content_hash(spec)


async def test_review_snapshot_rollback_after_flush(uc5_maker, monkeypatch):
    current = await initialized(uc5_maker)
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        current, spec = await review_ready(service, current)
        history_count = len(await service.history("chat-a"))

        async def fail_after_flush(state):
            await db.flush()
            raise RuntimeError("simulated crash after snapshot insert")

        monkeypatch.setattr(service.repo, "_checkpoint", fail_after_flush)
        with pytest.raises(RuntimeError, match="simulated crash"):
            await service.prepare_review("chat-a", current.revision, spec)
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        assert await service.get_state("chat-a") == current
        assert not await service.versions("chat-a")
        assert len(await service.history("chat-a")) == history_count


async def test_issue_recovery_and_deterministic_context(uc5_maker):
    from app.skill_schemas.project_requirements import (
        MissingRequirement,
        RequirementAmbiguity,
        RequirementConflict,
    )

    await initialized(uc5_maker)
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        current = await service.record_issues(
            "chat-a",
            1,
            "budget",
            MissingRequirement(field_id="budget", reason="Not supplied"),
            RequirementAmbiguity(
                field_id="budget", description="Currency", interpretations=["USD", "VND"]
            ),
            RequirementConflict(field_id="budget", description="Amount", statements=["100", "200"]),
        )
        current = await service.record_question("chat-a", current.revision, question())
        original = await service.recover("chat-a")
    async with uc5_maker() as db:
        recovered = await UC5Service(db, EMPLOYER).recover("chat-a")
        assert recovered.context == original.context
        assert recovered.workflow == original.workflow
        assert recovered.workflow.state.conflicts["budget"].statements == ["100", "200"]


async def test_concurrent_legacy_resume_and_engine_restart(uc5_maker):
    async with uc5_maker() as db:
        await seed_historical_v1(db, EMPLOYER, "chat-a")

    async def initialize():
        async with uc5_maker() as db:
            try:
                return await UC5Service(db, EMPLOYER).initialize("chat-a")
            except UC5ConcurrentUpdate as exc:
                return exc

    results = await asyncio.gather(initialize(), initialize())
    assert any(not isinstance(result, Exception) for result in results)
    # Close all pooled connections, as during process shutdown; rebuild on next use.
    await uc5_maker.kw["bind"].dispose()
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        recovered = await service.recover("chat-a")
        assert recovered.workflow.revision == 1
        assert len(await service.history("chat-a")) == 1
        assert len((await db.scalars(select(TaskCheckpoint))).all()) == 1


async def test_corrupt_snapshot_detected_during_recovery(uc5_maker):
    from sqlalchemy import update

    from app.db.models import UC5SpecificationVersion

    current = await initialized(uc5_maker)
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        current, spec = await review_ready(service, current)
        await service.prepare_review("chat-a", current.revision, spec)
        # Simulate an out-of-band DBA write, bypassing immutable repository/ORM API.
        payload = spec.model_dump(mode="json")
        payload["description"]["value"] = "Corrupt snapshot"
        await db.execute(update(UC5SpecificationVersion).values(specification=payload))
        await db.commit()
    async with uc5_maker() as db:
        with pytest.raises(ValueError, match="reference/hash mismatch"):
            await UC5Service(db, EMPLOYER).recover("chat-a")


async def test_unchanged_response_resolves_repeated_question(uc5_maker):
    await initialized(uc5_maker)
    async with uc5_maker() as db:
        service = UC5Service(db, EMPLOYER)
        current = await service.confirm_user("chat-a", 1, "budget", "100")
        current = await service.record_question("chat-a", current.revision, question())
        current = await service.respond("chat-a", current.revision, "budget", "100")
        assert current.state.clarification["budget"].status == "ANSWERED"
        assert current.state.requirements["budget"].value == "100"
        assert (await service.history("chat-a"))[-1].operation == "resolve_question"
        with pytest.raises(ValueError, match="no business change"):
            await service.confirm_user("chat-a", current.revision, "budget", "100")
