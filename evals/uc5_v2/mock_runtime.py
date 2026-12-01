"""Synthetic settings plus model/AMQP boundaries; no app startup or external transport."""

import importlib.abc
import json
import logging
import os
import socket
import sys
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import patch


class OfflineOnly(importlib.abc.MetaPathFinder):
    forbidden = ("app.main", "app.ml", "sentence_transformers", "transformers")

    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == p or fullname.startswith(p + ".") for p in self.forbidden):
            raise ImportError("MOCK_EVAL_FORBIDDEN_IMPORT: " + fullname)
        return None


@contextmanager
def mock_dependencies():
    """Patch I/O/config boundaries only; domain/repositories/rendering/graders stay real."""
    import pydantic_ai.models as ai_models
    from pamqp.commands import Basic
    from pydantic_ai.models.test import TestModel

    from app.core import config

    network_attempts = []
    original_connect, original_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def connect(sock, address):
        if sock.family in {socket.AF_INET, socket.AF_INET6}:
            network_attempts.append("connect")
            raise RuntimeError("NETWORK_DISABLED_MOCK_EVAL")
        return original_connect(sock, address)

    def connect_ex(sock, address):
        if sock.family in {socket.AF_INET, socket.AF_INET6}:
            network_attempts.append("connect_ex")
            raise RuntimeError("NETWORK_DISABLED_MOCK_EVAL")
        return original_connect_ex(sock, address)

    def deny(*args, **kwargs):
        network_attempts.append("network_or_dns")
        raise RuntimeError("NETWORK_DISABLED_MOCK_EVAL")

    settings = config.Settings.model_construct(
        APP_ENV="test",
        DATABASE_URL="sqlite+aiosqlite:///:memory:",
        CORE_RPC_MODE="mock",
        UC5_V2_ENROLLMENT_ENABLED=True,
        ML_ENABLED=False,
        ZAI_API_KEY="",
        ZAI_BASE_URL="https://invalid.example",
        PDF_EXTRACTOR="pdfium",
    )
    finder = OfflineOnly()
    previous_logging = logging.root.manager.disable
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {"PYDANTIC_AI_NO_BANNER": "1"}))
        stack.enter_context(patch.object(ai_models, "ALLOW_MODEL_REQUESTS", False))
        stack.enter_context(patch.object(config, "get_settings", lambda: settings))
        stack.enter_context(patch.object(socket.socket, "connect", connect))
        stack.enter_context(patch.object(socket.socket, "connect_ex", connect_ex))
        stack.enter_context(patch.object(socket, "create_connection", deny))
        stack.enter_context(patch.object(socket, "getaddrinfo", deny))
        sys.meta_path.insert(0, finder)
        stack.callback(lambda: sys.meta_path.remove(finder))
        logging.disable(logging.CRITICAL)
        stack.callback(logging.disable, previous_logging)
        from app.llm import glm

        stack.enter_context(patch.object(glm, "get_model", lambda: TestModel()))
        from app.db.models import Base
        from app.features.project_drafts.agent import draft_agent
        from app.features.project_drafts.description import description_agent
        from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator
        from app.messaging import broker

        # Also cover already-bound get_settings imports in a caller's unit-test process.
        for module in tuple(sys.modules.values()):
            if (
                module
                and getattr(module, "__name__", "").startswith("app.")
                and hasattr(module, "get_settings")
            ):
                stack.enter_context(patch.object(module, "get_settings", lambda: settings))

        class FakeTransport:
            def __init__(self):
                self.events = []

            async def publish(self, payload, **options):
                if not isinstance(payload, bytes):
                    raise AssertionError("Expected real project-only wire encoding")
                self.events.append((json.loads(payload), options))
                return Basic.Ack(delivery_tag=len(self.events))

        transport = FakeTransport()
        stack.enter_context(patch.object(broker, "get_broker", lambda: transport))
        stack.enter_context(patch.object(broker, "is_broker_connected", lambda: True))
        yield SimpleNamespace(
            base=Base,
            agent=draft_agent,
            description_agent=description_agent,
            orchestrator=ProjectDraftOrchestrator,
            transport=transport,
            network_attempts=network_attempts,
        )
