"""The Gradio page must not load images or media from other servers.

An answer is rendered as markdown and HTML, and the model writes it from retrieved
documents: an image whose URL carries the conversation would leak it on display.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import gradio as gr
import httpx
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "frontends"))

import gradio_app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get_when_up(url: str, process: subprocess.Popen) -> httpx.Response:
    deadline = time.monotonic() + 60
    while True:
        try:
            return httpx.get(url, trust_env=False)
        except httpx.TransportError:
            if process.poll() is not None or time.monotonic() > deadline:
                raise
            time.sleep(0.2)


def test_the_page_allows_images_and_media_from_its_own_server_only():
    """The real script, in its own process: a server started here would reconfigure this one's logging."""
    port = _free_port()
    env = os.environ | {
        "CHATBOT_API_URL": f"http://127.0.0.1:{_free_port()}",  # nothing there: the page must come up anyway
        "CHATBOT_SHARE": "false",
        "GRADIO_ANALYTICS_ENABLED": "False",
        "GRADIO_SERVER_NAME": "127.0.0.1",
        "GRADIO_SERVER_PORT": str(port),
    }
    process = subprocess.Popen([sys.executable, gradio_app.__file__], env=env)
    try:
        page = _get_when_up(f"http://127.0.0.1:{port}/", process)
    finally:
        process.terminate()
        process.wait(timeout=30)
    assert page.status_code == 200
    policy = page.headers["content-security-policy"]
    directives = dict(part.strip().split(" ", 1) for part in policy.split(";"))
    assert directives == {"img-src": "'self' data: blob:", "media-src": "'self' data: blob:"}


def test_the_page_is_always_served_by_the_process_that_adds_the_policy(monkeypatch):
    """GRADIO_SSR_MODE would put a Node server in front of it."""
    monkeypatch.setenv("GRADIO_SSR_MODE", "true")
    assert gr.Blocks()._resolve_ssr_mode(gradio_app.launch_options()["ssr_mode"]) is False


def test_a_streamed_response_passes_through():
    app = FastAPI(**gradio_app.launch_options()["app_kwargs"])
    app.get("/stream")(lambda: StreamingResponse(iter([b"one", b"two"]), headers={"x-own": "kept"}))
    with TestClient(app).stream("GET", "/stream") as response:
        assert response.headers["x-own"] == "kept"
        assert response.headers["content-security-policy"] == gradio_app.CONTENT_SECURITY_POLICY
        assert b"".join(response.iter_raw()) == b"onetwo"
