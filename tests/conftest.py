"""Fixtures shared by ``tests/unit`` and ``tests/backend_api``: telemetry plumbing."""

from __future__ import annotations

import socket

import pytest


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
