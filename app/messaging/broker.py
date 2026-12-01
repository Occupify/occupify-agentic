import json
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from aiormq.abc import DeliveredMessage
from faststream.rabbit import RabbitBroker
from pamqp.commands import Basic

from app.core.config import get_settings
from app.core.logging import log_step
from app.messaging.topology import AGENT_PROJECT_CREATE_ROUTING_KEY, events_exchange

_broker: RabbitBroker | None = None
_broker_connected: bool = False


@dataclass(frozen=True)
class PublishOutcome:
    status: Literal["SENT", "NOT_ROUTED", "UNKNOWN"]
    reason_code: str
    reply_code: int | None = None
    error_type: str | None = None


def as_publish_outcome(result: object) -> PublishOutcome:
    """The UC5 detailed path needs structured evidence, not a truthy SDK/adapter object."""
    if isinstance(result, PublishOutcome):
        return result
    return PublishOutcome("UNKNOWN", "UNSTRUCTURED_PUBLISH_OUTCOME")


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


async def publish_event(
    routing_key: str,
    payload: dict[str, Any] | bytes,
    *,
    wire_options: dict | None = None,
    return_outcome: bool = False,
) -> bool | PublishOutcome:
    """Legacy callers keep booleans; UC5 can request the actual AMQP outcome."""
    if not is_broker_connected():
        log_step("job_sync.producer_skipped", routing_key=routing_key, reason="broker_disconnected")
        return PublishOutcome("UNKNOWN", "BROKER_DISCONNECTED") if return_outcome else False
    try:
        broker = get_broker()
        result = await broker.publish(
            payload, exchange=events_exchange, routing_key=routing_key, **(wire_options or {})
        )
        delivery = result.delivery if isinstance(result, DeliveredMessage) else result
        if isinstance(delivery, Basic.Return):
            # mandatory + on_return_raises=False returns DeliveredMessage, not an
            # exception. Do not log/serialize its private body/header/reply_text.
            outcome = PublishOutcome("NOT_ROUTED", "BASIC_RETURN", delivery.reply_code)
            log_step(
                "job_sync.producer_returned",
                routing_key=routing_key,
                reason=outcome.reason_code,
                reply_code=outcome.reply_code,
            )
        elif isinstance(result, Basic.Ack):
            outcome = PublishOutcome("SENT", "BROKER_ACK")
            log_step("job_sync.producer_published", routing_key=routing_key)
        else:
            outcome = PublishOutcome(
                "UNKNOWN",
                "BROKER_NACK"
                if isinstance(result, (Basic.Nack, Basic.Reject))
                else "PUBLISH_FALSE"
                if result is False
                else "PUBLISH_UNCONFIRMED",
            )
            log_step(
                "job_sync.producer_unconfirmed", routing_key=routing_key, reason=outcome.reason_code
            )
        if return_outcome:
            return outcome
        # Preserve the old bool contract for unconfirmed/no-error transport
        # returns (e.g. confirms disabled). Positive Basic.Return is always false.
        return outcome.status == "SENT" or outcome.reason_code == "PUBLISH_UNCONFIRMED"
    except Exception as exc:
        log_step(
            "job_sync.producer_error",
            routing_key=routing_key,
            error_type=type(exc).__name__,
        )
        return (
            PublishOutcome("UNKNOWN", "PUBLISH_EXCEPTION", error_type=type(exc).__name__)
            if return_outcome
            else False
        )


async def publish_create_project_and_jobs(
    user_id: str,
    user_email: str,
    project: dict[str, Any],
    jobs: list[dict[str, Any]] | None = None,
    trace_id: str | None = None,
    *,
    event_id: str | None = None,
    project_json: str | None = None,
    return_outcome: bool = False,
) -> bool | PublishOutcome:
    """
    Publishes an `agentic.project.create` event to `occupify.core.exchange`
    so `occupify-core` creates the suggested project and its associated jobs.
    """
    payload: dict[str, Any] = {
        "eventId": event_id or str(uuid.uuid4()),
        "userId": user_id,
        "userEmail": user_email,
        "traceId": trace_id or str(uuid.uuid4()),
        "project": project,
        "jobs": jobs or [],
    }
    if project_json is not None:
        # The approved snapshot already contains exact JSON numbers. Avoid
        # Decimal -> string/float conversion by the default broker serializer.
        parsed = json.loads(project_json, parse_float=Decimal)
        if not isinstance(parsed, dict) or parsed != project or jobs:
            raise ValueError("Exact project-only envelope does not match approved body")
        header = {k: v for k, v in payload.items() if k not in {"project", "jobs"}}
        wire = (
            json.dumps(header, ensure_ascii=False)[:-1]
            + ',"project":'
            + project_json
            + ',"jobs":[]}'
        ).encode()
        return await publish_event(
            AGENT_PROJECT_CREATE_ROUTING_KEY,
            wire,
            wire_options={
                "content_type": "application/json",
                "persist": True,
                "message_id": payload["eventId"],
                "correlation_id": payload["traceId"],
            },
            return_outcome=return_outcome,
        )
    if return_outcome:
        return await publish_event(AGENT_PROJECT_CREATE_ROUTING_KEY, payload, return_outcome=True)
    return await publish_event(AGENT_PROJECT_CREATE_ROUTING_KEY, payload)
