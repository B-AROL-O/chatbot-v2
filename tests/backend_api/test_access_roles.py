"""App roles decide what a jwt caller reads (ADR-0009), end to end through ``create_app``.

Real tokens, signed with a throwaway RSA key served as the JWKS, reach ``/mcp`` and
``/chat/message``; their ``roles`` claim goes through ``ACCESS_MAP_FILE`` to the Chroma
``where``. The library is a tmp Chroma collection with a fake embedder: no model, no
network, no LLM.
"""

from __future__ import annotations

import logging
import time

import jwt
import numpy as np
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

import sme_chatbot.api.auth as auth_mod
import sme_chatbot.api.main as main_mod
from sme_chatbot import config

TENANT = "11111111-2222-3333-4444-555555555555"
AUDIENCE = "api://chatbot-test"
HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "mcp-protocol-version": "2025-06-18",
}

ACCESS_MAP = """\
roles:
  Chatbot.Staff:
    unrestricted: true
  Chatbot.Acme:
    customers: [acme]
  Chatbot.Service90002:
    serials: ["90002"]
    categories: [manual]
"""

# filename -> (customer, serial, category)
LIBRARY = {
    "acme_manual.pdf": ("acme", "90001", "manual"),
    "acme_cert.pdf": ("acme", "90001", "certification"),
    "beta_manual.pdf": ("beta", "90002", "manual"),
    "beta_report.pdf": ("beta", "90002", "report"),
}


def _key_pair():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return pem, {**jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key(), as_dict=True), "kid": "k1"}


_PRIVATE, _PUBLIC = _key_pair()


def _bearer(*roles: str) -> dict:
    now = int(time.time())
    claims = {
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "tid": TENANT,
        "aud": AUDIENCE,
        "oid": "caller-oid",
        "iat": now,
        "nbf": now,
        "exp": now + 600,
    }
    if roles:
        claims["roles"] = list(roles)
    return {"Authorization": "Bearer " + jwt.encode(claims, _PRIVATE, algorithm="RS256", headers={"kid": "k1"})}


class _FakeModel:
    def encode(self, texts):
        return np.array([[(abs(hash(t)) % 1000) / 1000.0, 1 - (abs(hash(t)) % 1000) / 1000.0] for t in texts])


@pytest.fixture()
def jwt_with_roles(tmp_path, monkeypatch):
    """jwt mode with the access map above, MCP on, and the library seeded."""
    import chromadb

    from sme_chatbot.tools import docsvc_rag

    access_map = tmp_path / "access.yaml"
    access_map.write_text(ACCESS_MAP, encoding="utf-8")
    for name, value in {
        "AUTH_MODE": "jwt",
        "JWT_TENANT_ID": TENANT,
        "JWT_AUDIENCE": AUDIENCE,
        "JWT_REQUIRED_ROLE": "",
        "ACCESS_MAP_FILE": str(access_map),
        "ENABLED_DOMAINS": "",
        "REQUIRE_SCOPE": False,
        "MCP_ENABLED": True,
        "MCP_ENABLED_DOMAINS": "",
        "MCP_RESOURCE_URL": "https://chatbot.example.com/mcp",
        "MCP_OAUTH_SCOPES": "",
        "MCP_ALLOWED_HOSTS": "",
        "RETRIEVAL_MODE": "dense",
    }.items():
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(auth_mod, "_fetch_jwks", lambda: {"keys": [_PUBLIC]})
    monkeypatch.setattr(auth_mod, "_jwks_cache", None)
    monkeypatch.setattr(auth_mod, "_jwks_cache_time", 0.0)
    monkeypatch.setattr(auth_mod, "_jwks_attempt_time", None)
    monkeypatch.setattr(auth_mod, "_jwks_error", None)
    monkeypatch.setattr(auth_mod, "_jwks_inflight", None)
    monkeypatch.setattr(auth_mod, "_access_map_cache", None)

    collection = chromadb.PersistentClient(path=str(tmp_path / "chroma")).get_or_create_collection("roles_test")
    texts = [f"Coppia di serraggio della testa, {name}." for name in LIBRARY]
    collection.add(
        ids=[f"{name}::v1::p1::c0" for name in LIBRARY],
        documents=texts,
        metadatas=[
            {
                "document_id": name,
                "version_id": "v1",
                "version_number": 1,
                "source": "Sharepoint",
                "filename": name,
                "page": 1,
                "chunk": 0,
                "customer": customer,
                "serial": serial,
                "category": category,
                "language": "IT",
            }
            for name, (customer, serial, category) in LIBRARY.items()
        ],
        embeddings=_FakeModel().encode(texts).tolist(),
    )
    monkeypatch.setattr(docsvc_rag, "_model", _FakeModel())
    monkeypatch.setattr(docsvc_rag, "_collection", collection)


def _client() -> TestClient:
    return TestClient(main_mod.create_app(), base_url="http://localhost")


def _call(client: TestClient, headers: dict, name: str, arguments: dict) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    response = client.post("/mcp", headers={**HEADERS, **headers}, json=body)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _found(client: TestClient, headers: dict, **filters) -> set[str]:
    result = _call(client, headers, "search_documents", {"query": "coppia di serraggio", "n_results": 20, **filters})
    return {hit["filename"] for hit in result["structuredContent"]["results"]}


# ---------------------------------------------------------------------------
# MCP: the token's roles are the only thing that opens documents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("roles", "expected"),
    [
        ((), set()),
        (("Not.Mapped",), set()),
        (("Chatbot.Acme",), {"acme_manual.pdf", "acme_cert.pdf"}),
        (("Chatbot.Service90002",), {"beta_manual.pdf"}),
        (("Chatbot.Acme", "Chatbot.Service90002"), {"acme_manual.pdf", "acme_cert.pdf", "beta_manual.pdf"}),
        (("Chatbot.Staff",), set(LIBRARY)),
    ],
)
def test_search_returns_exactly_what_the_tokens_roles_grant(jwt_with_roles, roles, expected):
    with _client() as client:
        assert _found(client, _bearer(*roles)) == expected


def test_a_tool_filter_cannot_reach_past_the_roles(jwt_with_roles):
    with _client() as client:
        acme = _bearer("Chatbot.Acme")
        assert _found(client, acme, serial="90002") == set()
        assert _found(client, acme, category="certification") == {"acme_cert.pdf"}
        # A customer filter that matches nothing is retried without it (search_documents), and
        # the retry stays inside the roles: the caller's own documents, flagged as unfiltered.
        other = _call(client, acme, "search_documents", {"query": "coppia", "n_results": 20, "customer": "beta"})
    assert {hit["filename"] for hit in other["structuredContent"]["results"]} == {"acme_manual.pdf", "acme_cert.pdf"}
    assert "NOT filtered by customer" in other["structuredContent"]["note"]


def test_read_pages_of_a_document_the_roles_do_not_grant_reads_as_absent(jwt_with_roles):
    with _client() as client:
        acme = _bearer("Chatbot.Acme")
        denied = _call(client, acme, "read_pages", {"document_id": "beta_report.pdf", "pages": [1]})
        allowed = _call(client, acme, "read_pages", {"document_id": "acme_cert.pdf", "pages": [1]})
    assert not denied["structuredContent"].get("results")
    assert allowed["structuredContent"]["results"]


def test_a_restricted_caller_gets_an_error_from_domains_that_ignore_the_roles(jwt_with_roles):
    with _client() as client:
        restricted = _call(client, _bearer("Chatbot.Acme"), "query_cdo_db", {"sql": "SELECT 1"})
        staff = _call(client, _bearer("Chatbot.Staff"), "query_cdo_db", {"sql": "SELECT 1"})
    assert restricted["isError"] and "not filtered by them" in restricted["structuredContent"]["error"]
    # Unrestricted: the tool runs (here it finds no database, which is not an access error).
    assert "not filtered by them" not in str(staff)


# ---------------------------------------------------------------------------
# Chat endpoint
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("domain", ["sample_cdo", "sample_manuals"])
def test_chat_refuses_a_restricted_caller_on_a_domain_that_ignores_the_roles(jwt_with_roles, domain):
    with _client() as client:
        response = client.post(
            "/chat/message", headers=_bearer("Chatbot.Acme"), json={"domain": domain, "message": "ciao"}
        )
    assert response.status_code == 403
    assert "not filtered by them" in response.json()["detail"]


def test_chat_passes_the_roles_and_the_scope_to_the_documents_tools(jwt_with_roles, monkeypatch):
    """The identity the documents domain is built with carries the grants, narrowed by scope.machines."""
    seen = []

    def _capture(identity, message, history):
        seen.append(identity)
        raise RuntimeError("stop here: no LLM in this test")

    monkeypatch.setattr(main_mod, "documents_domain_for", _capture)
    with TestClient(main_mod.create_app(), base_url="http://localhost", raise_server_exceptions=False) as client:
        client.post(
            "/chat/message",
            headers=_bearer("Chatbot.Acme"),
            json={"domain": config.DOCUMENTS_DOMAIN_KEY, "message": "ciao", "scope": {"machines": ["90002"]}},
        )
    from sme_chatbot.tools.access_filter import build_where

    (identity,) = seen
    assert identity.restricted and identity.permitted_serials == ["90002"]
    assert build_where(identity) == {"$and": [{"customer": {"$in": ["acme"]}}, {"serial": "90002"}]}


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------


def test_a_bad_access_map_stops_startup(jwt_with_roles, tmp_path, monkeypatch):
    bad = tmp_path / "bad.yaml"
    bad.write_text("roles:\n  Chatbot.Acme:\n    customer: [acme]\n", encoding="utf-8")
    monkeypatch.setattr(config, "ACCESS_MAP_FILE", str(bad))
    with pytest.raises(ValueError, match="unknown key"):
        main_mod.create_app()
    monkeypatch.setattr(config, "ACCESS_MAP_FILE", str(tmp_path / "missing.yaml"))
    monkeypatch.setattr(auth_mod, "_access_map_cache", None)
    with pytest.raises(ValueError, match="can't be read"):
        main_mod.create_app()


def test_jwt_mode_without_an_access_map_keeps_every_caller_unrestricted_and_warns(
    jwt_with_roles, monkeypatch, caplog
):
    monkeypatch.setattr(config, "ACCESS_MAP_FILE", "")
    with caplog.at_level(logging.WARNING, logger="sme_chatbot.api.main"), _client() as client:
        found = _found(client, _bearer())
    assert found == set(LIBRARY)
    assert any("without ACCESS_MAP_FILE" in r.getMessage() and "over MCP too" in r.getMessage() for r in caplog.records)


def test_dev_mode_ignores_the_access_map(jwt_with_roles, monkeypatch, caplog):
    monkeypatch.setattr(config, "AUTH_MODE", "dev")
    with caplog.at_level(logging.WARNING, logger="sme_chatbot.api.main"), _client() as client:
        found = _found(client, {"X-User-Id": "alice"})
    assert found == set(LIBRARY)
    assert any("ignored with AUTH_MODE=dev" in r.getMessage() for r in caplog.records)
