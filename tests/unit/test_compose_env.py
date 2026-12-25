"""``docker-compose.yml``: which settings and secrets each service gets, its image and its restrictions."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_SERVICES = yaml.safe_load((_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
_OURS = ("chatbot-api", "chatbot-gradio", "chatbot-ingest")
# Every setting that is a secret, set or commented out in .env.example. Usernames, client ids and
# paths of key files are not.
_SECRETS = {
    name
    for name in re.findall(r"^#? ?([A-Z0-9_]+)=", (_ROOT / ".env.example").read_text(encoding="utf-8"), re.MULTILINE)
    if re.search("SECRET|TOKEN$|PASSWORD|ACCESS_KEY|PUBLIC_KEY|_HEADERS$", name)
}
_OTLP_HEADERS = {name for name in _SECRETS if name.startswith("OTEL_")}


def _secrets_of(service: str) -> set[str]:
    """The secrets of ``.env`` that reach the container: `environment` wins over `env_file`."""
    entries = _SERVICES[service]["environment"]
    blank = {entry[:-1] for entry in entries if entry.endswith("=")}
    named = {entry.split("=", 1)[0] for entry in entries}
    reached = _SECRETS if "env_file" in _SERVICES[service] else _SECRETS & named
    return reached - blank


@pytest.mark.parametrize(
    ("service", "expected"),
    [
        (
            "chatbot-api",
            {"LLM_API_TOKEN", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "HF_TOKEN"} | _OTLP_HEADERS,
        ),
        ("chatbot-gradio", {"GRADIO_AUTH_PASSWORD"}),  # the frontend's own login
        ("chatbot-ingest", {"DOCSVC_READ_CLIENT_SECRET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY", "HF_TOKEN"}),
    ],
)
def test_each_service_gets_only_the_secrets_it_uses(service, expected):
    # A new secret in .env.example fails here until docker-compose.yml blanks it where it is not used.
    assert _secrets_of(service) == expected


def test_the_frontend_does_not_get_the_whole_env_file():
    assert "env_file" not in _SERVICES["chatbot-gradio"]


def test_the_frontend_gets_every_setting_it_reads():
    source = (_ROOT / "frontends" / "gradio_app.py").read_text(encoding="utf-8")
    read = set(re.findall(r"""os\.(?:environ\.get\(|getenv\(|environ\[)\s*["'](\w+)""", source))
    assert "GRADIO_TITLE" in read
    assert read <= {entry.split("=", 1)[0] for entry in _SERVICES["chatbot-gradio"]["environment"]}


def test_one_setting_gives_every_image_its_version():
    defaults = {re.sub(r"^\$\{\w+:-(.*)\}$", r"\1", _SERVICES[service]["image"]) for service in _OURS}
    assert defaults == {
        f"ghcr.io/b-arol-o/chatbotv2{role}:${{CHATBOT_VERSION:-latest}}" for role in ("", "-gradio", "-ingest")
    }


@pytest.mark.parametrize("service", _OURS)
def test_services_are_restricted(service):
    config = _SERVICES[service]
    assert config["read_only"] is True
    assert config["cap_drop"] == ["ALL"]
    assert config["security_opt"] == ["no-new-privileges:true"]


def test_ingestion_runs_only_on_request_with_tmp_on_disk():
    ingest = _SERVICES["chatbot-ingest"]
    assert ingest["profiles"] == ["ingest"]
    assert "tmpfs" not in ingest
    assert "/tmp" in ingest["volumes"]
