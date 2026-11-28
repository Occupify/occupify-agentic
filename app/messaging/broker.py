import uuid
from typing import Any

from faststream.rabbit import RabbitBroker

from app.core.config import get_settings
from app.core.logging import log_step
from app.messaging.topology import AGENT_PROJECT_CREATE_ROUTING_KEY, events_exchange

_broker: RabbitBroker | None = None
_broker_connected: bool = False


def get_broker() -> RabbitBroker:
    global _broker
    if _broker is None:
        settings = get_settings()
        _broker = RabbitBroker(settings.RABBITMQ_URL)
    return _broker


def set_broker(broker: RabbitBroker) -> None:
    global _broker, _broker_connected
    _broker = broker
    _broker_connected = True


def is_broker_connected() -> bool:
    global _broker_connected
    return _broker_connected


async def start_broker() -> None:
    global _broker_connected
    broker = get_broker()
    try:
        await broker.start()
        _broker_connected = True
        log_step("broker.connected")
    except Exception as exc:
        _broker_connected = False
        log_step("broker.connect_failed", error_type=type(exc).__name__)


async def close_broker() -> None:
    global _broker, _broker_connected
    if _broker is not None:
        try:
            await _broker.close()
        except Exception:
            pass
        finally:
            _broker_connected = False


async def publish_event(routing_key: str, payload: dict[str, Any]) -> bool:
    """Publishes an event to the shared RabbitMQ events exchange when connected."""
    if not is_broker_connected():
        log_step("job_sync.producer_skipped", routing_key=routing_key, reason="broker_disconnected")
        return False
    try:
        broker = get_broker()
        await broker.publish(payload, exchange=events_exchange, routing_key=routing_key)
        log_step("job_sync.producer_published", routing_key=routing_key)
        return True
    except Exception as exc:
        log_step(
            "job_sync.producer_error",
            routing_key=routing_key,
            error_type=type(exc).__name__,
        )
        return False


async def publish_create_project_and_jobs(
    user_id: str,
    user_email: str,
    project: dict[str, Any],
    jobs: list[dict[str, Any]] | None = None,
    trace_id: str | None = None,
) -> bool:
    """
    Publishes an `agentic.project.create` event to `occupify.core.exchange`
    so `occupify-core` creates the suggested project and its associated jobs.
    """
    payload: dict[str, Any] = {
        "eventId": str(uuid.uuid4()),
        "userId": user_id,
        "userEmail": user_email,
        "traceId": trace_id or str(uuid.uuid4()),
        "project": project,
        "jobs": jobs or [],
    }
    return await publish_event(AGENT_PROJECT_CREATE_ROUTING_KEY, payload)
