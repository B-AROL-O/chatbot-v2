"""The Gradio frontend's login, and the rule that a public share link needs one."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "frontends"))

import gradio_app
from gradio_app import resolve_auth


class _FakeApp:
    def __init__(self):
        self.launched_with: dict | None = None

    def queue(self) -> None:
        pass

    def launch(self, **kwargs) -> None:
        self.launched_with = kwargs


@pytest.fixture
def run_main(monkeypatch):
    """Run ``main()`` with the given settings; return the ``launch()`` arguments."""

    def _run(*, share: bool, username: str | None = None, password: str | None = None) -> dict | None:
        app = _FakeApp()
        monkeypatch.setattr(gradio_app, "build_app", lambda: app)
        monkeypatch.setattr(gradio_app, "CHATBOT_SHARE", share)
        monkeypatch.setattr(gradio_app, "GRADIO_AUTH_USERNAME", username)
        monkeypatch.setattr(gradio_app, "GRADIO_AUTH_PASSWORD", password)
        gradio_app.main()
        return app.launched_with

    return _run


@pytest.mark.parametrize(("username", "password"), [(None, None), ("", ""), ("  ", "  ")])
def test_share_without_a_login_is_refused(username, password):
    with pytest.raises(ValueError, match="CHATBOT_SHARE=true"):
        resolve_auth(True, username, password)


@pytest.mark.parametrize("share", [True, False])
@pytest.mark.parametrize(("username", "password"), [("demo", None), ("demo", " "), (None, "s3cret"), ("", "s3cret")])
def test_half_a_login_is_refused(share, username, password):
    with pytest.raises(ValueError, match="set both"):
        resolve_auth(share, username, password)


def test_no_share_and_no_login_stays_open():
    assert resolve_auth(False, None, None) is None
    assert resolve_auth(False, "", "") is None


@pytest.mark.parametrize("share", [True, False])
def test_the_login_applies_with_and_without_share(share):
    assert resolve_auth(share, " demo ", "s3cret") == ("demo", "s3cret")


def test_main_does_not_launch_a_share_link_without_a_login(run_main):
    with pytest.raises(SystemExit, match="GRADIO_AUTH_USERNAME"):
        run_main(share=True)


def test_main_never_puts_the_password_in_the_refusal(run_main):
    with pytest.raises(SystemExit) as excinfo:
        run_main(share=True, password="s3cret")
    assert "s3cret" not in str(excinfo.value)


def test_main_passes_the_login_to_gradio(run_main):
    launched = run_main(share=True, username="demo", password="s3cret")
    assert set(launched) == {*gradio_app.launch_options(), "auth"}  # the content security policy stays
    assert (launched["share"], launched["auth"], launched["ssr_mode"]) == (True, ("demo", "s3cret"), False)


def test_main_without_share_or_login_launches_as_before(run_main):
    launched = run_main(share=False)
    assert set(launched) == {*gradio_app.launch_options(), "auth"}  # the content security policy stays
    assert (launched["share"], launched["auth"], launched["ssr_mode"]) == (False, None, False)
