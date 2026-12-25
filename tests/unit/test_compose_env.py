"""``docker-compose.yml`` gives ``chatbot-gradio`` the settings it reads, and no secrets."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_GRADIO = yaml.safe_load((_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["chatbot-gradio"]
_PASSED = {entry.split("=", 1)[0] for entry in _GRADIO["environment"]}


def test_the_frontend_does_not_get_the_whole_env_file():
    assert "env_file" not in _GRADIO
    secrets = {name for name in _PASSED if re.search("SECRET|TOKEN|PASSWORD|API_KEY", name)}
    assert secrets == {"GRADIO_AUTH_PASSWORD"}  # the frontend's own login


def test_the_frontend_gets_every_setting_it_reads():
    source = (_ROOT / "frontends" / "gradio_app.py").read_text(encoding="utf-8")
    read = set(re.findall(r"""os\.(?:environ\.get\(|getenv\(|environ\[)\s*["'](\w+)""", source))
    assert "GRADIO_TITLE" in read
    assert read <= _PASSED
