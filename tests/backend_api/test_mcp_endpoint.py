"""The MCP endpoint (``api/mcp_server.py``, ADR 0008) over real HTTP through ``create_app``.

JSON-RPC is posted to ``/mcp`` with the FastAPI ``TestClient`` (which runs the lifespan, so
the MCP session manager is up). Tokens are signed with a throwaway RSA key served as the
JWKS, so jwt mode runs the production checks minus the download. The access test seeds a
tmp Chroma collection with a fake embedder: no model, no network, no LLM.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import replace

import jwt
import numpy as np
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

import sme_chatbot.api.auth as auth_mod
import sme_chatbot.api.main as main_mod
from sme_chatbot import config
from sme_chatbot.core.events import RequestIdentity

TENANT = "11111111-2222-3333-4444-555555555555"
AUDIENCE = "api://chatbot-test"
RESOURCE = "https://chatbot.example.com/mcp"
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
PROTOCOL = {"mcp-protocol-version": "2025-06-18"}


@pytest.fixture(autouse=True)
def _mcp_on(monkeypatch):
    monkeypatch.setattr(config, "MCP_ENABLED", True)
    monkeypatch.setattr(config, "MCP_ENABLED_DOMAINS", "")
    monkeypatch.setattr(config, "MCP_RESOURCE_URL", "")
    monkeypatch.setattr(config, "MCP_OAUTH_SCOPES", "")
    monkeypatch.setattr(config, "MCP_ALLOWED_HOSTS", "")
    monkeypatch.setattr(config, "ENABLED_DOMAINS", "")


def _client() -> TestClient:
    return TestClient(main_mod.create_app(), base_url="http://localhost")


def _rpc(client: TestClient, method: str, params: dict | None = None, headers: dict | None = None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", headers={**HEADERS, **PROTOCOL, **(headers or {})}, json=body)


def _tool_names(client: TestClient, headers: dict | None = None) -> list[str]:
    response = _rpc(client, "tools/list", headers=headers)
    assert response.status_code == 200, response.text
    return [tool["name"] for tool in response.json()["result"]["tools"]]


def _call(client: TestClient, name: str, arguments: dict, headers: dict | None = None) -> dict:
    response = _rpc(client, "tools/call", {"name": name, "arguments": arguments}, headers)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _capture_documents_handler(monkeypatch, name: str = "search_documents") -> list[dict]:
    """Replace one documents tool with a recorder of what it was called with."""
    from sme_chatbot.tools import docsvc_rag

    calls: list[dict] = []

    def _handler(**kwargs):
        calls.append(kwargs)
        return {"results": []}

    monkeypatch.setitem(docsvc_rag._HANDLERS, name, _handler)
    return calls


# ---------------------------------------------------------------------------
# Off by default, and opt-in imports nothing
# ---------------------------------------------------------------------------


def test_with_mcp_off_there_is_no_endpoint(monkeypatch):
    monkeypatch.setattr(config, "MCP_ENABLED", False)
    with _client() as client:
        assert _rpc(client, "tools/list").status_code == 404
        assert client.get("/config").json()["mcp"] is False


def test_importing_the_api_with_mcp_off_loads_no_mcp_module():
    code = (
        "import sys; from sme_chatbot.api import main; main.create_app(); "
        "print(sorted(m for m in sys.modules if m == 'mcp' or m.startswith('mcp.')))"
    )
    env = {"MCP_ENABLED": "false", "AUTH_MODE": "dev", "PATH": "/usr/bin:/bin"}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
    assert out.stdout.strip().splitlines()[-1] == "[]"


# ---------------------------------------------------------------------------
# dev mode: the tools, as the chat endpoint's LLM sees them
# ---------------------------------------------------------------------------


def test_initialize_and_list_every_enabled_domains_tools():
    with _client() as client:
        init = _rpc(
            client,
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
        )
        assert init.status_code == 200
        assert init.json()["result"]["serverInfo"]["name"] == "sme-chatbot"
        assert _tool_names(client) == ["query_cdo_db", "search_docs", "search_manuals", "search_documents", "read_pages"]


def test_tool_schemas_are_the_chat_tool_definitions_and_marked_read_only():
    from sme_chatbot.tools.docsvc_rag import TOOL_DEFINITIONS

    with _client() as client:
        tools = {t["name"]: t for t in _rpc(client, "tools/list").json()["result"]["tools"]}
    expected = {d["function"]["name"]: d["function"] for d in TOOL_DEFINITIONS}
    for name, fn in expected.items():
        assert tools[name]["inputSchema"] == fn["parameters"]
        assert tools[name]["description"] == fn["description"]
    assert all(t["annotations"]["readOnlyHint"] is True for t in tools.values())


def test_mcp_enabled_domains_narrows_the_enabled_ones(monkeypatch):
    monkeypatch.setattr(config, "MCP_ENABLED_DOMAINS", config.DOCUMENTS_DOMAIN_KEY)
    with _client() as client:
        assert _tool_names(client) == ["search_documents", "read_pages"]
        # The chat endpoint still serves every enabled domain.
        assert "sample_cdo" in client.get("/health").json()["domains"]


def test_a_domain_that_is_not_enabled_cannot_be_exposed():
    from sme_chatbot.api.mcp_server import exposed_domains
    from sme_chatbot.core.domains import DOMAINS

    enabled = {config.DOCUMENTS_DOMAIN_KEY: DOMAINS[config.DOCUMENTS_DOMAIN_KEY]}
    with pytest.raises(ValueError, match="MCP_ENABLED_DOMAINS"):
        exposed_domains(enabled, "sample_cdo")


def test_an_unknown_key_in_mcp_enabled_domains_stops_the_api(monkeypatch):
    monkeypatch.setattr(config, "MCP_ENABLED_DOMAINS", "documnets")
    with pytest.raises(ValueError, match="MCP_ENABLED_DOMAINS"):
        main_mod.create_app()


def test_a_tool_name_shared_by_two_domains_stops_startup():
    from sme_chatbot.api.mcp_server import build_tools
    from sme_chatbot.core.domains import DOMAINS

    clash = replace(DOMAINS["sample_manuals"], key="clash", tool_definitions=DOMAINS["sample_cdo"].tool_definitions)
    with pytest.raises(ValueError, match="query_cdo_db"):
        build_tools({"sample_cdo": DOMAINS["sample_cdo"], "clash": clash})


def test_a_write_through_the_sql_tool_is_refused():
    with _client() as client:
        result = _call(client, "query_cdo_db", {"sql": "DELETE FROM machine"})
    assert result["isError"] is True
    assert "read-only" in result["structuredContent"]["error"]


def test_an_unknown_tool_is_an_error_result():
    with _client() as client:
        result = _call(client, "drop_everything", {})
    assert result["isError"] is True


def test_dev_mode_passes_x_user_id_as_the_identity(monkeypatch):
    calls = _capture_documents_handler(monkeypatch)
    with _client() as client:
        result = _call(client, "search_documents", {"query": "coppia"}, headers={"X-User-Id": "alice"})
    assert result["isError"] is False
    assert calls[0]["identity"].user_id == "alice"
    assert calls[0]["query"] == "coppia"


def test_an_identity_argument_cannot_replace_the_bound_identity(monkeypatch):
    calls = _capture_documents_handler(monkeypatch)
    with _client() as client:
        result = _call(client, "search_documents", {"query": "x", "identity": None})
    assert result["isError"] is True
    assert calls == []


def test_require_scope_fails_closed_for_mcp_callers(monkeypatch):
    """An MCP caller cannot send the chat's scope: with REQUIRE_SCOPE it sees no machine."""
    monkeypatch.setattr(config, "REQUIRE_SCOPE", True)
    calls = _capture_documents_handler(monkeypatch)
    with _client() as client:
        _call(client, "search_documents", {"query": "x", "serial": "90001"})
    assert calls[0]["identity"].permitted_serials == []


def test_a_foreign_host_header_is_refused():
    with _client() as client:
        assert _rpc(client, "tools/list", headers={"Host": "evil.example"}).status_code == 421


def test_mcp_allowed_hosts_admits_the_public_host(monkeypatch):
    monkeypatch.setattr(config, "MCP_ALLOWED_HOSTS", "chatbot.example.com")
    with _client() as client:
        assert _rpc(client, "tools/list", headers={"Host": "chatbot.example.com"}).status_code == 200


# ---------------------------------------------------------------------------
# Access: no argument widens what the identity permits (seeded Chroma)
# ---------------------------------------------------------------------------


class _FakeModel:
    def encode(self, texts):
        return np.array([[(abs(hash(t)) % 1000) / 1000.0, 1 - (abs(hash(t)) % 1000) / 1000.0] for t in texts])


def _meta(document_id: str, filename: str, serial: str, category: str = "manual") -> dict:
    # Ingestion stores serial, customer and category lowercased (access_filter matches them so).
    return {
        "document_id": document_id,
        "version_id": "v1",
        "version_number": 1,
        "source": "Sharepoint",
        "category": category,
        "filename": filename,
        "page": 1,
        "chunk": 0,
        "serial": serial,
        "customer": "acme",
        "language": "IT",
    }


@pytest.fixture()
def seeded_library(tmp_path, monkeypatch):
    """Two documents for the same machine; the caller may see only ``doc-A``."""
    import chromadb

    from sme_chatbot.tools import docsvc_rag

    collection = chromadb.PersistentClient(path=str(tmp_path)).get_or_create_collection("mcp_test")
    chunks = [
        ("doc-A::v1::p1::c0", "Coppia di serraggio della testa: 47 Nm.", _meta("doc-A", "manual_a.pdf", "90001")),
        ("doc-S::v1::p1::c0", "Coppia di serraggio della testa: riservato.", _meta("doc-S", "secret.pdf", "90001")),
    ]
    texts = [c[1] for c in chunks]
    collection.add(
        ids=[c[0] for c in chunks],
        documents=texts,
        metadatas=[c[2] for c in chunks],
        embeddings=_FakeModel().encode(texts).tolist(),
    )
    monkeypatch.setattr(docsvc_rag, "_model", _FakeModel())
    monkeypatch.setattr(docsvc_rag, "_collection", collection)
    monkeypatch.setattr(config, "RETRIEVAL_MODE", "dense")
    restricted = RequestIdentity(user_id="bob", permitted_document_ids=["doc-A"], permitted_serials=["90001"])
    monkeypatch.setattr(auth_mod, "dev_identity", lambda _user_id: restricted)


@pytest.mark.parametrize(
    "extra",
    [{}, {"serial": "90001"}, {"category": "Manual"}, {"customer": "ACME"}, {"language": "IT"}, {"n_results": 20}],
)
def test_search_documents_never_returns_a_document_outside_the_identity(seeded_library, extra):
    with _client() as client:
        result = _call(client, "search_documents", {"query": "coppia di serraggio", **extra})
    filenames = {hit["filename"] for hit in result["structuredContent"]["results"]}
    assert filenames == {"manual_a.pdf"}


def test_read_pages_of_a_document_outside_the_identity_reads_as_absent(seeded_library):
    with _client() as client:
        secret = _call(client, "read_pages", {"filename": "secret.pdf", "pages": [1]})
        allowed = _call(client, "read_pages", {"filename": "manual_a.pdf", "pages": [1]})
    assert not secret["structuredContent"].get("results")
    assert allowed["structuredContent"]["results"]


# ---------------------------------------------------------------------------
# jwt mode: Entra bearer tokens, RFC 9728 metadata
# ---------------------------------------------------------------------------


def _key_pair(kid: str):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    # No "alg", like the keys Entra publishes.
    return private_pem, {**jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key(), as_dict=True), "kid": kid}


_PRIVATE, _PUBLIC = _key_pair("k1")


def _token(**overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "tid": TENANT,
        "aud": AUDIENCE,
        "oid": "caller-oid",
        "azp": "mcp-client-app",
        "scp": "access_as_user",
        "iat": now,
        "nbf": now,
        "exp": now + 600,
        **overrides,
    }
    return jwt.encode(claims, _PRIVATE, algorithm="RS256", headers={"kid": "k1"})


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def jwt_mode(monkeypatch):
    monkeypatch.setattr(config, "AUTH_MODE", "jwt")
    monkeypatch.setattr(config, "JWT_TENANT_ID", TENANT)
    monkeypatch.setattr(config, "JWT_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(config, "JWT_REQUIRED_ROLE", "")
    monkeypatch.setattr(config, "MCP_RESOURCE_URL", RESOURCE)
    monkeypatch.setattr(config, "MCP_OAUTH_SCOPES", f"{AUDIENCE}/access_as_user")
    monkeypatch.setattr(auth_mod, "_fetch_jwks", lambda: {"keys": [_PUBLIC]})
    monkeypatch.setattr(auth_mod, "_jwks_cache", None)
    monkeypatch.setattr(auth_mod, "_jwks_cache_time", 0.0)
    monkeypatch.setattr(auth_mod, "_jwks_attempt_time", None)
    monkeypatch.setattr(auth_mod, "_jwks_error", None)
    monkeypatch.setattr(auth_mod, "_jwks_inflight", None)


def test_jwt_mode_needs_a_resource_url(jwt_mode, monkeypatch):
    monkeypatch.setattr(config, "MCP_RESOURCE_URL", "")
    with pytest.raises(ValueError, match="MCP_RESOURCE_URL"):
        main_mod.create_app()


def test_no_token_gets_a_401_pointing_at_the_resource_metadata(jwt_mode):
    with _client() as client:
        response = _rpc(client, "tools/list")
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert challenge.lower().startswith("bearer")
    assert "https://chatbot.example.com/.well-known/oauth-protected-resource/mcp" in challenge


def test_the_protected_resource_metadata_names_the_entra_tenant(jwt_mode):
    with _client() as client:
        response = client.get("/.well-known/oauth-protected-resource/mcp")
    assert response.status_code == 200
    metadata = response.json()
    assert metadata["resource"] == RESOURCE
    assert metadata["authorization_servers"] == [f"https://login.microsoftonline.com/{TENANT}/v2.0"]
    assert metadata["scopes_supported"] == [f"{AUDIENCE}/access_as_user"]


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(lambda: _token(aud="api://someone-else"), id="wrong-audience"),
        pytest.param(lambda: _token(tid="99999999-8888-7777-6666-555555555555"), id="wrong-tenant"),
        pytest.param(lambda: _token(exp=int(time.time()) - 60), id="expired"),
        pytest.param(lambda: "not-a-jwt", id="garbage"),
    ],
)
def test_an_invalid_token_is_refused(jwt_mode, token):
    with _client() as client:
        assert _rpc(client, "tools/list", headers=_bearer(token())).status_code == 401


def test_a_token_without_the_required_role_is_refused(jwt_mode, monkeypatch):
    monkeypatch.setattr(config, "JWT_REQUIRED_ROLE", "Chatbot.Use")
    with _client() as client:
        assert _rpc(client, "tools/list", headers=_bearer(_token())).status_code == 401
        assert _rpc(client, "tools/list", headers=_bearer(_token(roles=["Chatbot.Use"]))).status_code == 200


def test_a_valid_token_reaches_the_tools_as_its_identity(jwt_mode, monkeypatch):
    calls = _capture_documents_handler(monkeypatch)
    with _client() as client:
        # X-User-Id is ignored in jwt mode: the token says who the caller is.
        result = _call(client, "search_documents", {"query": "x"}, headers={**_bearer(_token()), "X-User-Id": "mallory"})
    assert result["isError"] is False
    assert calls[0]["identity"].user_id == "caller-oid"


def test_the_chat_endpoint_is_unchanged_by_the_mcp_mount(jwt_mode):
    with _client() as client:
        assert client.get("/health").status_code == 200
        assert client.get("/config").status_code == 401
        assert client.get("/config", headers=_bearer(_token())).json()["mcp"] is True


def test_tools_results_are_json_text_too(monkeypatch):
    """Clients that ignore structuredContent still get the dispatcher's JSON as text."""
    _capture_documents_handler(monkeypatch)
    with _client() as client:
        result = _call(client, "search_documents", {"query": "x"})
    assert json.loads(result["content"][0]["text"]) == {"results": []}


# ---------------------------------------------------------------------------
# Resources and prompts (#103)
# ---------------------------------------------------------------------------


def _result(response) -> dict:
    assert response.status_code == 200, response.text
    body = response.json()
    assert "result" in body, body
    return body["result"]


def test_the_cdo_schema_is_a_resource():
    from sme_chatbot.tools.cdo_sql import SCHEMA_DESCRIPTION

    with _client() as client:
        listed = _result(_rpc(client, "resources/list"))["resources"]
        read = _result(_rpc(client, "resources/read", {"uri": "cdo://schema"}))
    assert [r["uri"] for r in listed] == ["cdo://schema"]
    assert read["contents"][0]["text"] == SCHEMA_DESCRIPTION


def test_document_pages_are_a_resource_template():
    with _client() as client:
        templates = _result(_rpc(client, "resources/templates/list"))["resourceTemplates"]
    assert [t["uriTemplate"] for t in templates] == ["docsvc://documents/{document_id}/page/{page}"]


def test_resources_follow_the_exposed_domains(monkeypatch):
    monkeypatch.setattr(config, "MCP_ENABLED_DOMAINS", "sample_manuals")
    with _client() as client:
        assert _result(_rpc(client, "resources/list"))["resources"] == []
        assert _result(_rpc(client, "resources/templates/list"))["resourceTemplates"] == []
        error = _rpc(client, "resources/read", {"uri": "cdo://schema"}).json()["error"]
    assert error["code"] == -32602


def test_a_page_resource_honours_the_identity(seeded_library):
    from sme_chatbot.api.mcp_server import page_uri

    with _client() as client:
        allowed = _result(_rpc(client, "resources/read", {"uri": page_uri("doc-A", 1)}))
        secret = _rpc(client, "resources/read", {"uri": page_uri("doc-S", 1)}).json()
    assert "47 Nm" in allowed["contents"][0]["text"]
    assert secret["error"]["code"] == -32602


def test_page_uris_round_trip_ids_with_spaces_and_slashes():
    from urllib.parse import unquote

    from sme_chatbot.api.mcp_server import _PAGE_URI_RE, page_uri

    uri = page_uri("s3:manuali/90001 IT.pdf", 12)
    assert uri == "docsvc://documents/s3%3Amanuali%2F90001%20IT.pdf/page/12"
    match = _PAGE_URI_RE.match(uri)
    assert (unquote(match["document_id"]), int(match["page"])) == ("s3:manuali/90001 IT.pdf", 12)


def test_a_page_resource_reads_one_of_two_documents_with_the_same_filename(seeded_library, monkeypatch):
    """Keyed by document_id, a page is found even when another document shares its filename."""
    from sme_chatbot.api.mcp_server import page_uri
    from sme_chatbot.tools import docsvc_rag

    docsvc_rag._collection.add(
        ids=["doc-B::v1::p1::c0"],
        documents=["Coppia di serraggio della testa: 52 Nm (matricola 90002)."],
        metadatas=[_meta("doc-B", "manual_a.pdf", "90001")],
        embeddings=_FakeModel().encode(["x"]).tolist(),
    )
    monkeypatch.setattr(
        auth_mod, "dev_identity", lambda _u: RequestIdentity(user_id="bob", permitted_document_ids=["doc-A", "doc-B"])
    )
    with _client() as client:
        a = _result(_rpc(client, "resources/read", {"uri": page_uri("doc-A", 1)}))
        b = _result(_rpc(client, "resources/read", {"uri": page_uri("doc-B", 1)}))
    assert "47 Nm" in a["contents"][0]["text"] and "52 Nm" not in a["contents"][0]["text"]
    assert "52 Nm" in b["contents"][0]["text"]


def test_each_exposed_domain_has_its_system_prompt_as_a_prompt():
    from sme_chatbot.core.domains import DOMAINS

    with _client() as client:
        names_listed = [p["name"] for p in _result(_rpc(client, "prompts/list"))["prompts"]]
        got = _result(_rpc(client, "prompts/get", {"name": config.DOCUMENTS_DOMAIN_KEY}))
        unknown = _rpc(client, "prompts/get", {"name": "nope"}).json()
    assert names_listed == list(DOMAINS)
    assert got["messages"][0]["content"]["text"] == DOMAINS[config.DOCUMENTS_DOMAIN_KEY].system_prompt
    assert unknown["error"]["code"] == -32602


def test_a_custom_documents_prompt_file_is_the_prompt(tmp_path, monkeypatch):
    from sme_chatbot.core import domains

    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Rispondi solo dai rapporti di assistenza.", encoding="utf-8")
    custom = domains.build_documents_domain(config.DOCUMENTS_DOMAIN_KEY, "Service Reports", str(prompt))
    monkeypatch.setitem(domains.DOMAINS, config.DOCUMENTS_DOMAIN_KEY, custom)
    with _client() as client:
        got = _result(_rpc(client, "prompts/get", {"name": config.DOCUMENTS_DOMAIN_KEY}))
    assert got["messages"][0]["content"]["text"] == "Rispondi solo dai rapporti di assistenza."


# ---------------------------------------------------------------------------
# Telemetry (#104)
# ---------------------------------------------------------------------------


@pytest.fixture()
def mcp_reader(monkeypatch):
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from sme_chatbot.telemetry.recorder import OtelRecorder

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(config, "OTEL_METRICS_ENABLED", True)
    # The recorder writes to the in-memory provider above; no global OTLP setup in a test.
    monkeypatch.setattr(main_mod, "_telemetry_enabled", lambda: False)
    monkeypatch.setattr(
        main_mod, "_recorder", OtelRecorder(model="test-model", base_url=config.LLM_BASE_URL, meter_provider=provider)
    )
    yield reader
    provider.shutdown()


def _exported(reader) -> dict:
    data = reader.get_metrics_data()
    return {m.name: m for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics}


def test_mcp_requests_and_tool_calls_are_measured_with_allowed_labels(mcp_reader, monkeypatch):
    from sme_chatbot.telemetry import names

    _capture_documents_handler(monkeypatch)
    with _client() as client:
        _rpc(client, "tools/list")
        _call(client, "search_documents", {"query": "segreto 90001"}, headers={"X-User-Id": "alice"})
        _call(client, "query_cdo_db", {"sql": "DELETE FROM machine"})
    exported = _exported(mcp_reader)

    requests = {
        (p.attributes["sme_chatbot.mcp.method"], p.attributes["sme_chatbot.outcome"]): p.value
        for p in exported["sme_chatbot.mcp.requests"].data.data_points
    }
    assert requests == {("tools/list", "ok"): 1, ("tools/call", "ok"): 1, ("tools/call", "error"): 1}
    tools = {
        (p.attributes["gen_ai.tool.name"], p.attributes.get("error.type")): p.count
        for p in exported["gen_ai.execute_tool.duration"].data.data_points
    }
    assert tools == {("search_documents", None): 1, ("query_cdo_db", "_OTHER"): 1}

    specs = {spec.name: spec for spec in names.ALL_METRICS}
    for name in ("sme_chatbot.mcp.requests", "sme_chatbot.mcp.request.duration", "gen_ai.execute_tool.duration"):
        for point in exported[name].data.data_points:
            assert set(point.attributes) <= specs[name].attributes
            assert not {"alice", "segreto 90001"} & {str(v) for v in point.attributes.values()}


def test_an_unknown_method_label_is_bounded():
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from sme_chatbot.telemetry.recorder import OtelRecorder

    reader = InMemoryMetricReader()
    recorder = OtelRecorder(model="m", base_url="http://x.invalid", meter_provider=MeterProvider(metric_readers=[reader]))
    recorder.mcp_request(method="made/up-" + "x" * 50, duration_s=0.1)
    [point] = _exported(reader)["sme_chatbot.mcp.requests"].data.data_points
    assert point.attributes["sme_chatbot.mcp.method"] == "_OTHER"


class _FakeObservation:
    def __init__(self, log, kwargs):
        self.log, self.kwargs = log, kwargs

    def __enter__(self):
        self.log.append(("enter", self.kwargs))
        return self

    def __exit__(self, *exc):
        self.log.append(("exit", None))

    def update(self, **kwargs):
        self.log.append(("update", kwargs))


def test_with_langfuse_each_tool_call_is_one_tool_observation(monkeypatch):
    import langfuse

    log: list = []
    fake = type("C", (), {"start_as_current_observation": lambda self, **kw: _FakeObservation(log, kw)})()
    monkeypatch.setattr(config, "LANGFUSE_ENABLED", True)
    monkeypatch.setattr(langfuse, "get_client", lambda: fake)
    _capture_documents_handler(monkeypatch)
    with _client() as client:
        _call(client, "search_documents", {"query": "coppia"}, headers={"X-User-Id": "alice"})
    (enter, opened), (update, output), (leave, _) = log
    assert (enter, update, leave) == ("enter", "update", "exit")
    assert opened["name"] == "mcp.search_documents"
    assert opened["as_type"] == "tool"
    assert opened["input"] == {"query": "coppia"}
    assert opened["metadata"]["user_id"] == "alice"
    assert json.loads(output["output"]) == {"results": []}


def test_a_langfuse_failure_never_fails_the_tool_call(monkeypatch):
    import langfuse

    def _broken():
        raise RuntimeError("langfuse down")

    monkeypatch.setattr(config, "LANGFUSE_ENABLED", True)
    monkeypatch.setattr(langfuse, "get_client", _broken)
    _capture_documents_handler(monkeypatch)
    with _client() as client:
        assert _call(client, "search_documents", {"query": "x"})["isError"] is False
