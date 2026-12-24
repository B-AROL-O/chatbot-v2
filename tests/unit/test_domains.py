"""Unit tests for the per-request ``documents`` domain (plan WP2a)."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from sme_chatbot.core import domains
from sme_chatbot.core.events import RequestIdentity


def test_documents_domain_states_the_resolved_serial_and_defaults_it(monkeypatch):
    monkeypatch.setattr(domains, "resolve_serial", lambda message, history=None, permitted_serials=None: "90001")
    calls = []
    from sme_chatbot.tools import docsvc_rag

    monkeypatch.setitem(
        docsvc_rag._HANDLERS, "search_documents", lambda identity=None, **kw: calls.append((identity, kw)) or {}
    )
    identity = RequestIdentity(user_id="alice")
    domain = domains.documents_domain_for(identity, "Quanto pesa la 90001?")

    assert "matricola 90001" in domain.system_prompt
    assert domain.system_prompt.startswith(domains.DOCUMENTS_SYSTEM_PROMPT)
    json.loads(domain.dispatch("search_documents", {"query": "peso"}))
    assert calls == [(identity, {"query": "peso", "serial": "90001"})]


def test_documents_domain_without_a_serial_says_so(monkeypatch):
    monkeypatch.setattr(domains, "resolve_serial", lambda message, history=None, permitted_serials=None: None)
    domain = domains.documents_domain_for(RequestIdentity(), "Qual è la coppia di una vite M12?")
    assert domain.system_prompt.startswith(domains.DOCUMENTS_SYSTEM_PROMPT)
    assert "No machine serial number" in domain.system_prompt
    assert domains.DOMAINS["documents"].system_prompt == domains.DOCUMENTS_SYSTEM_PROMPT


def test_documents_domain_resolves_the_serial_within_the_scope(monkeypatch):
    seen = []
    monkeypatch.setattr(
        domains, "resolve_serial", lambda message, history=None, permitted_serials=None: seen.append(permitted_serials)
    )
    domains.documents_domain_for(RequestIdentity(permitted_serials=["90001"]), "Quanto pesa?")
    domains.documents_domain_for(RequestIdentity(), "Quanto pesa?")
    assert seen == [["90001"], None]


def test_documents_domain_notes_a_serial_the_scope_dropped(monkeypatch):
    """The note is the same for any dropped candidate, so it cannot be used to probe for machines."""
    monkeypatch.setattr(domains, "resolve_serial", lambda message, history=None, permitted_serials=None: "90001")
    scoped = RequestIdentity(permitted_serials=["90001"])
    notes = []
    for message in ("e la M04242?", "e la M09999?"):
        prompt = domains.documents_domain_for(scoped, message).system_prompt
        notes.append(prompt.split("The latest message also names ")[1].replace(message[-6:-1], "X"))
        assert "matricola 90001" in prompt  # the earlier machine stays bound
    assert notes[0] == notes[1]
    assert "also names" not in domains.documents_domain_for(scoped, "e la 90001?").system_prompt
    assert "also names" not in domains.documents_domain_for(RequestIdentity(), "e la M04242?").system_prompt


def test_documents_domain_defines_a_pre_search_only_with_a_serial(monkeypatch):
    # Without a machine in scope the prompt says "do not search yet"
    monkeypatch.setattr(domains, "resolve_serial", lambda message, history=None, permitted_serials=None: "90001")
    assert domains.documents_domain_for(RequestIdentity(), "Quanto pesa la 90001?").pre_search == (
        "search_documents",
        {"query": "Quanto pesa la 90001?"},
    )
    monkeypatch.setattr(domains, "resolve_serial", lambda message, history=None, permitted_serials=None: None)
    assert domains.documents_domain_for(RequestIdentity(), "Quanto pesa?").pre_search is None


def test_build_documents_domain_defaults():
    domain = domains.build_documents_domain("documents")
    assert domain.key == "documents"
    assert domain.title == "Document Library Assistant"
    assert domain.system_prompt == domains.DOCUMENTS_SYSTEM_PROMPT


def test_build_documents_domain_takes_key_title_and_prompt_file(tmp_path):
    prompt = tmp_path / "tsr.md"
    prompt.write_text("You answer from service reports.\n", encoding="utf-8")
    domain = domains.build_documents_domain("tsr", "TSR Assistant", str(prompt))
    assert (domain.key, domain.title) == ("tsr", "TSR Assistant")
    assert domain.system_prompt == "You answer from service reports."


def test_build_documents_domain_rejects_an_empty_prompt_file(tmp_path):
    import pytest

    prompt = tmp_path / "empty.md"
    prompt.write_text("\n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        domains.build_documents_domain("tsr", prompt_file=str(prompt))


def test_documents_domain_for_follows_the_configured_key(monkeypatch):
    from sme_chatbot import config

    monkeypatch.setattr(config, "DOCUMENTS_DOMAIN_KEY", "tsr")
    monkeypatch.setitem(domains.DOMAINS, "tsr", domains.build_documents_domain("tsr", "TSR"))
    monkeypatch.setattr(domains, "resolve_serial", lambda message, history=None, permitted_serials=None: None)
    domain = domains.documents_domain_for(RequestIdentity(), "Quanto pesa?")
    assert domain.key == "tsr"
    assert domain.title == "TSR"


# ---------------------------------------------------------------------------
# ENABLED_DOMAINS: serve only the listed domains
# ---------------------------------------------------------------------------

_REGISTERED = ["sample_cdo", "sample_manuals", "documents"]


def test_an_empty_setting_keeps_every_domain():
    assert domains.enabled_keys(_REGISTERED, "") == _REGISTERED
    assert domains.enabled_keys(_REGISTERED, "  ") == _REGISTERED


def test_the_setting_keeps_only_the_listed_domains():
    assert domains.enabled_keys(_REGISTERED, "documents") == ["documents"]
    assert domains.enabled_keys(_REGISTERED, " documents , sample_cdo ") == ["sample_cdo", "documents"]


def test_require_scope_keeps_only_the_documents_domain_unless_others_are_named(monkeypatch):
    """The sample domains ignore the request's scope: with REQUIRE_SCOPE they would answer a
    caller who may see nothing, so an empty setting no longer serves them."""
    assert domains.enabled_keys(_REGISTERED, "", require_scope=True) == ["documents"]
    assert domains.enabled_keys(_REGISTERED, "documents,sample_cdo", require_scope=True) == ["sample_cdo", "documents"]
    monkeypatch.setattr(domains.config, "DOCUMENTS_DOMAIN_KEY", "tsr")
    assert domains.enabled_keys(["sample_cdo", "sample_manuals", "tsr"], "", require_scope=True) == ["tsr"]


@pytest.mark.parametrize("setting", ["document", "documents,sample_orders"])
def test_a_key_that_names_no_domain_stops_startup(setting):
    with pytest.raises(ValueError, match="unknown domain"):
        domains.enabled_keys(_REGISTERED, setting)


@pytest.mark.parametrize("setting", [",", " , "])
def test_a_setting_with_no_key_says_so(setting):
    with pytest.raises(ValueError, match="lists no domain"):
        domains.enabled_keys(_REGISTERED, setting)


def _run(script: str, **env) -> subprocess.CompletedProcess:
    """``script`` in a fresh interpreter, with ``env`` over the defaults below."""
    return subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "ENABLED_DOMAINS": "", "DOCUMENTS_DOMAIN_KEY": "", "REQUIRE_SCOPE": "", "AUTH_MODE": "dev", **env},
        capture_output=True,
        text=True,
        check=False,
    )


def _served_domains(**env) -> subprocess.CompletedProcess:
    """What a fresh backend process serves with ``env``: the API applies the setting at startup."""
    return _run(
        "from sme_chatbot.api.main import create_app; create_app(); "
        "from sme_chatbot.core.domains import DOMAINS; print(sorted(DOMAINS))",
        **env,
    )


def test_importing_the_domains_ignores_the_setting():
    """The eval CLI and ingestion import sme_chatbot.core: a typo must not stop them, and the
    test suites must see every domain whatever the developer's .env says."""
    out = _run(
        "from sme_chatbot.core.domains import DOMAINS; import sme_chatbot.core.content_filter; "
        "print(sorted(DOMAINS))",
        ENABLED_DOMAINS="docments",
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "['documents', 'sample_cdo', 'sample_manuals']"


def test_a_backend_with_enabled_domains_serves_only_those():
    out = _served_domains(ENABLED_DOMAINS="documents")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "['documents']"


def test_a_backend_without_the_setting_serves_every_domain():
    out = _served_domains()
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "['documents', 'sample_cdo', 'sample_manuals']"


def test_a_backend_that_requires_a_scope_serves_only_the_documents_domain():
    out = _served_domains(REQUIRE_SCOPE="true")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "['documents']"
    assert "not serving sample_cdo, sample_manuals" in out.stderr


def test_a_backend_that_requires_a_scope_warns_about_a_named_sample_domain():
    out = _served_domains(REQUIRE_SCOPE="true", ENABLED_DOMAINS="documents,sample_cdo")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "['documents', 'sample_cdo']"
    assert "serves sample_cdo, which ignore the request's scope" in out.stderr


def test_a_backend_with_a_mistyped_domain_does_not_start():
    out = _served_domains(ENABLED_DOMAINS="docments")
    assert out.returncode != 0
    assert "ENABLED_DOMAINS" in out.stderr
