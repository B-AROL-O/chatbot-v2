"""``sme-fetch-model``, with the download and ONNX Runtime's conversion faked."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from sme_chatbot import fetch_model
from sme_chatbot.index_params import EMBEDDING_REVISION

_CONTENT = {"onnx/model.onnx": b"published model", "tokenizer.json": b"tokenizer"}


@pytest.fixture
def downloads(monkeypatch):
    """What was asked of Hugging Face. The published files are ``_CONTENT``."""
    asked = []

    def _download(repository, name, *, revision, local_dir):
        asked.append((repository, name, revision))
        path = Path(local_dir) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_CONTENT[name])
        return str(path)

    def _split(source, target):
        target.write_bytes(b"graph of " + source.read_bytes())
        target.with_name(f"{target.name}.data").write_bytes(b"weights")

    monkeypatch.setattr("huggingface_hub.hf_hub_download", _download)
    monkeypatch.setattr(fetch_model, "_split_weights", _split)
    monkeypatch.setattr(fetch_model, "FILES", {hashlib.sha256(c).hexdigest(): n for n, c in _CONTENT.items()})
    return asked


def test_the_pinned_revision_is_fetched_once(downloads, tmp_path, capsys):
    directory = tmp_path / "models" / "embedding"
    assert fetch_model.main(["--directory", str(directory)]) == 0

    assert {(repository, revision) for repository, _, revision in downloads} == {
        ("sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2", EMBEDDING_REVISION)
    }
    assert {p.name: p.read_bytes() for p in directory.iterdir() if p.name != "source.json"} == {
        "model.onnx": b"graph of published model", "model.onnx.data": b"weights", "tokenizer.json": b"tokenizer",
    }  # fmt: skip
    assert [p.name for p in directory.parent.iterdir()] == ["embedding"]  # nothing left behind

    downloads.clear()
    assert fetch_model.main(["--directory", str(directory)]) == 0
    assert downloads == []
    assert "up to date" in capsys.readouterr().out


def test_another_version_is_replaced(downloads, tmp_path):
    (tmp_path / "source.json").write_text('{"revision": "old"}')
    (tmp_path / "model.onnx").write_bytes(b"old")
    assert fetch_model.main(["--directory", str(tmp_path)]) == 0
    assert json.loads((tmp_path / "source.json").read_text())["revision"] == EMBEDDING_REVISION
    assert (tmp_path / "model.onnx").read_bytes() == b"graph of published model"


def test_a_file_with_another_checksum_is_refused(downloads, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fetch_model, "FILES", {"0" * 64: "onnx/model.onnx"})
    directory = tmp_path / "embedding"
    assert fetch_model.main(["--directory", str(directory)]) == 1
    assert "SHA-256" in capsys.readouterr().err
    assert not fetch_model.is_current(directory)
    assert list(directory.iterdir()) == []
