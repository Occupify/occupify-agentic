import pytest

from app.core.errors import AppError
from app.core.security import CurrentUser
from app.db.models import ChatSession
from app.features.chat.router import SpecificationApprovalRequest, approve_specification
from app.features.project_requirements.service import UC5Service
from app.skill_schemas.project_requirements import ProjectSpecification
from evals.uc5.legacy_fixture import seed_historical_v1

OWNER = CurrentUser(user_id="uc5-user", role="ROLE_USER")


@pytest.mark.asyncio
async def test_explicit_approval_api_binds_owner_revision_version_and_hash(test_db):
    test_db.add(ChatSession(id="uc5-chat-approve", user_id=OWNER.user_id, title="Project"))
    await test_db.commit()
    await seed_historical_v1(test_db, OWNER, "uc5-chat-approve")
    service = UC5Service(test_db, OWNER)
    state = await service.initialize("uc5-chat-approve")
    state = await service.confirm_user("uc5-chat-approve", state.revision, "title", "Market")
    state = await service.confirm_user(
        "uc5-chat-approve", state.revision, "description", "A marketplace"
    )
    spec = ProjectSpecification(
        title=state.state.requirements["title"],
        description=state.state.requirements["description"],
    )
    state = await service.prepare_review("uc5-chat-approve", state.revision, spec)
    version = (await service.recover("uc5-chat-approve")).specification
    body = SpecificationApprovalRequest(
        session_id="uc5-chat-approve",
        expected_revision=state.revision,
        specification_version=version.version,
        expected_content_hash=version.content_hash,
    )

    api_user = CurrentUser(user_id=OWNER.user_id, role="USER")
    response = await approve_specification(body, api_user, test_db)
    assert response["data"]["approved"] is True
    assert response["data"]["workflow"]["state"]["stage"] == "APPROVED"
    with pytest.raises(AppError) as rejected:
        await approve_specification(body, api_user, test_db)
    # Replaying the consumed request presents the pre-approval revision.
    assert rejected.value.error_code == "UC5_STALE_REVISION"

    with pytest.raises(AppError) as unauthorized:
        await approve_specification(body, CurrentUser(user_id=OWNER.user_id, role="ADMIN"), test_db)
    assert unauthorized.value.status_code == 403
