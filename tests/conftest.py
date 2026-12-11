"""Fixtures shared by ``tests/unit`` and ``tests/backend_api``: the domain registry, telemetry plumbing."""

from __future__ import annotations

import socket

import pytest


@pytest.fixture(autouse=True)
def _every_domain(monkeypatch):
    """Every test sees every domain, whatever the developer's ``.env`` says.

    ``create_app()`` applies ``ENABLED_DOMAINS`` to the shared registry, and unit tests call it
    too (auth, telemetry): pin the setting empty, and put back any domain a test removed.
    """
    from sme_chatbot import config
    from sme_chatbot.core.domains import DOMAINS

    monkeypatch.setattr(config, "ENABLED_DOMAINS", "")
    monkeypatch.delenv("ENABLED_DOMAINS", raising=False)  # for tests that start a fresh process
    registered = dict(DOMAINS)
    yield
    DOMAINS.clear()
    DOMAINS.update(registered)


@pytest.fixture()
def exported_logs():
    """An in-memory OTLP log pipeline attached as in production; detached afterwards."""
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

    from sme_chatbot.telemetry import setup as telemetry_setup

    provider = LoggerProvider()
    exporter = InMemoryLogRecordExporter()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    telemetry_setup.attach_log_handler(provider)
    yield exporter
    telemetry_setup.detach_log_handler(provider)
    provider.shutdown()


@pytest.fixture()
def closed_port() -> int:
    """A local port nothing listens on: connections are refused."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture()
def hanging_port():
    """A local port that listens but never accepts: connections sit in the backlog and
    no reply ever comes, so each request waits for its whole timeout."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(64)
        yield sock.getsockname()[1]
