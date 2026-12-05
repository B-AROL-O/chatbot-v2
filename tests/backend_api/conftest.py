"""Shared fixtures for ``tests/backend_api`` — FastAPI ``TestClient`` against
the backend from ``src/sme_chatbot/api`` with ``stream_chat`` monkeypatched
to a fake generator (no network, no LLM, no ChromaDB).

Contract under test: ``docs/specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md``
§4.1 (chat API / SSE), §4.2 (auth modes).

Every test is isolated from the developer's real ``.env`` (``sme_chatbot.config``
loads it at import time) by the autouse ``_clean_config`` fixture below, per the
repo convention that new suites run clean in CI regardless of local secrets.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import sme_chatbot.api.auth as auth_mod
import sme_chatbot.api.main as main_mod
from sme_chatbot import config
from sme_chatbot.core.events import ChatEvent

# --- A fake OpenAI client, for tests that run the real stream_chat -----------------------


def llm_chunk(content=None, tool_calls=None, finish_reason=None):
    """One chat-completions stream chunk."""
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)], usage=None, model=None)


def usage_chunk(prompt_tokens, completion_tokens):
    """The final chunk ``stream_options={"include_usage": True}`` adds."""
    usage = SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    return SimpleNamespace(choices=[], usage=usage, model="served-model-0613")


def tool_call(name, arguments='{"query": "x"}'):
    """``tool_calls`` for :func:`llm_chunk`: one complete call."""
    return [SimpleNamespace(index=0, id="call_1", function=SimpleNamespace(name=name, arguments=arguments))]


class FakeLLM:
    """Answers each ``create`` with the next round's chunks, or raises it if it is an exception."""

    def __init__(self, rounds):
        self._rounds = list(rounds)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **_kwargs):
        round_ = self._rounds.pop(0)
        if isinstance(round_, Exception):
            raise round_
        return iter(round_)


@pytest.fixture()
def stub_manuals_dispatch(monkeypatch):
    """The manuals tools without Chroma: every call answers ``{}`` at once."""
    domain = main_mod.DOMAINS["sample_manuals"]
    monkeypatch.setitem(main_mod.DOMAINS, "sample_manuals", replace(domain, dispatch=lambda name, args: "{}"))


@pytest.fixture(autouse=True)
def _clean_config(monkeypatch):
    """Pin every config value the API layer reads, independent of the repo's
    real ``.env`` (which sets a live ``LLM_BASE_URL`` for local dev use)."""
    monkeypatch.setattr(config, "AUTH_MODE", "dev", raising=False)
    monkeypatch.setattr(config, "LLM_BASE_URL", "http://fake-llm.invalid/v1", raising=False)
    monkeypatch.setattr(config, "LLM_API_TOKEN", "test-token", raising=False)
    monkeypatch.setattr(config, "LLM_MODEL", "test-model", raising=False)
    # Unset, whatever the developer's .env says: strict stream_chat fakes below do not take them.
    monkeypatch.setattr(config, "LLM_TEMPERATURE", None, raising=False)
    monkeypatch.setattr(config, "LLM_SEED", None, raising=False)
    monkeypatch.setattr(config, "LLM_MAX_TOKENS", None, raising=False)
    monkeypatch.setattr(config, "LLM_REASONING_EFFORT", None, raising=False)
    monkeypatch.setattr(config, "LLM_RETRY_REASONING_EFFORT", None, raising=False)
    monkeypatch.setattr(config, "LLM_API", "chat_completions", raising=False)
    monkeypatch.setattr(config, "CHAT_TOOL_CONCURRENCY", 4, raising=False)
    monkeypatch.setattr(config, "JWT_TENANT_ID", "test-tenant-id", raising=False)
    monkeypatch.setattr(config, "JWT_AUDIENCE", "test-audience", raising=False)
    monkeypatch.setattr(config, "REQUIRE_SCOPE", False, raising=False)
    monkeypatch.setattr(config, "LANGFUSE_ENABLED", False, raising=False)
    monkeypatch.setattr(config, "LANGFUSE_BASE_URL", "", raising=False)
    monkeypatch.setattr(config, "LANGFUSE_PUBLIC_KEY", "", raising=False)
    monkeypatch.setattr(config, "LANGFUSE_SECRET_KEY", "", raising=False)
    monkeypatch.setattr(config, "OTEL_METRICS_ENABLED", False, raising=False)
    monkeypatch.setattr(config, "OTEL_LOGS_ENABLED", False, raising=False)
    monkeypatch.setattr(config, "APP_VERSION", "test-version", raising=False)
    # The OpenAI client is a lazily-built module-level singleton in main.py;
    # reset it so every test rebuilds it against the patched config above
    # rather than reusing whatever the first test in the session produced.
    monkeypatch.setattr(main_mod, "_client", None, raising=False)
    # Same for the metrics recorder (a no-op unless a test installs one).
    monkeypatch.setattr(main_mod, "_recorder", None, raising=False)
    yield


@pytest.fixture()
def block_jwks(monkeypatch):
    """Fail loudly if a test path accidentally triggers a real JWKS fetch.

    Used by the jwt-mode 401 tests: the missing/malformed-token path must
    short-circuit before ``httpx.get`` is ever called.
    """

    def _boom(*_args, **_kwargs):
        raise AssertionError("unexpected network call to fetch JWKS in a unit test")

    monkeypatch.setattr(auth_mod.httpx, "get", _boom)


@pytest.fixture()
def set_stream_chat(monkeypatch):
    """Return a setter that monkeypatches the ``stream_chat`` symbol imported
    into ``sme_chatbot.api.main``'s module namespace (what the endpoint
    actually calls)."""

    def _set(fake: Callable[..., Iterator[ChatEvent]]) -> None:
        monkeypatch.setattr(main_mod, "stream_chat", fake)

    return _set


@pytest.fixture()
def app_client(_clean_config) -> TestClient:
    # Explicit dependency (rather than relying on autouse-fixture ordering):
    # `create_app()` reads `config.APP_VERSION` synchronously into the
    # FastAPI app's `version=` at construction time, so `_clean_config` must
    # have already run before `create_app()` is called here.
    app = main_mod.create_app()
    return TestClient(app)


def parse_sse(raw: str) -> list[tuple[str, dict]]:
    """Parse a raw ``text/event-stream`` body into ``(event, json_data)`` pairs."""
    events: list[tuple[str, dict]] = []
    cur_event: str | None = None
    cur_data: str | None = None
    for line in raw.splitlines():
        if line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            cur_data = line.split(":", 1)[1].strip()
        elif line == "" and cur_event is not None:
            events.append((cur_event, json.loads(cur_data) if cur_data else {}))
            cur_event, cur_data = None, None
    if cur_event is not None:
        events.append((cur_event, json.loads(cur_data) if cur_data else {}))
    return events
