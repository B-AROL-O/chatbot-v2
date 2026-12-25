"""The ONNX Runtime models (``local_models.py``).

Most tests use a real tokenizer with a tiny vocabulary and a fake ONNX Runtime session, so
they need no download. ``test_vectors_match_the_reference`` runs the real embedding model;
it is skipped where ``sme-fetch-model`` has not been run. CI runs that check in the image.
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import chromadb
import numpy as np
import onnxruntime
import pytest
from tokenizers import Tokenizer, models, pre_tokenizers

from sme_chatbot import config, local_models
from sme_chatbot.fetch_model import is_current
from sme_chatbot.index_params import EMBEDDING_REVISION
from sme_chatbot.local_models import Embedder, ModelNotFound, Reranker
from sme_chatbot.tools import cdo_rag, docsvc_rag, manuals_rag

_PAD = 1  # its place in _VOCABULARY
_VOCABULARY = {word: i for i, word in enumerate(["<unk>", "<pad>", "two", "three", "four", "five", "six", "seven", "eight"])}


class _FakeSession:
    """Token vectors are ``[id, 2 * id]``; padding gets a value that would spoil any mean."""

    def __init__(self, path, *_, **__):
        self.path = path
        self.feeds: list[dict] = []
        self.active = self.peak = 0
        self._count = threading.Lock()

    def get_inputs(self):
        return [SimpleNamespace(name=n) for n in ("input_ids", "attention_mask")]

    def run(self, _, feed):
        with self._count:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.005)  # wide window for another thread to enter
        with self._count:
            self.active -= 1
        self.feeds.append(feed)
        ids = np.where(feed["attention_mask"] == 1, feed["input_ids"], 1000).astype(np.float32)
        return [self.output(ids)]

    def output(self, ids):
        return np.stack([ids, 2 * ids], axis=2)


def _write_tokenizer(directory: Path) -> None:
    tokenizer = Tokenizer(models.WordLevel(_VOCABULARY, unk_token="<unk>"))
    tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
    tokenizer.enable_padding(pad_id=_PAD, pad_token="<pad>")
    tokenizer.save(str(directory / "tokenizer.json"))


@pytest.fixture
def model_dir(tmp_path, monkeypatch):
    """An embedding model's directory, as ``sme-fetch-model`` leaves it."""
    monkeypatch.setattr(onnxruntime, "InferenceSession", _FakeSession)
    directory = tmp_path / "model"
    directory.mkdir()
    _write_tokenizer(directory)
    (directory / "source.json").write_text(json.dumps({"revision": EMBEDDING_REVISION}))
    monkeypatch.setattr(config, "EMBEDDING_MODEL_DIR", str(directory))
    monkeypatch.setattr(local_models, "_embedder", None)
    return directory


# --- Embedder ----------------------------------------------------------------


def test_a_vector_is_the_mean_of_the_text_s_own_tokens(model_dir):
    embedder = Embedder.load(model_dir)

    vectors = embedder.encode(["two", "two four six", "eight six four two eight", "four"], batch_size=2)

    # In the order of the texts, whatever batch and padding each one got.
    assert vectors == pytest.approx(np.array([[2, 4], [4, 8], [5.6, 11.2], [4, 8]]))
    assert vectors.dtype == np.float32
    # The two longest share a batch; the short ones are padded with the tokenizer's own id.
    assert [feed["input_ids"].tolist() for feed in embedder._session.feeds] == [
        [[8, 6, 4, 2, 8], [2, 4, 6, _PAD, _PAD]],
        [[4], [2]],
    ]


def test_a_long_text_is_cut_at_the_limit(model_dir):
    embedder = Embedder.load(model_dir)
    embedder.encode(["two " * 500])
    assert embedder._session.feeds[0]["input_ids"].shape == (1, local_models._EMBEDDING_MAX_TOKENS)


def test_concurrent_encodes_never_overlap(model_dir):
    embedder = Embedder.load(model_dir)
    with ThreadPoolExecutor(max_workers=4) as pool:
        vectors = list(pool.map(lambda _: embedder.encode(["two four"])[0].tolist(), range(12)))
    assert embedder._session.peak == 1
    assert vectors == [[3, 6]] * 12


def test_missing_or_outdated_model_files_are_refused(model_dir, tmp_path):
    with pytest.raises(ModelNotFound, match="not found in .* Run sme-fetch-model"):
        Embedder.load(tmp_path / "elsewhere")
    (model_dir / "source.json").write_text('{"revision": "old"}')
    with pytest.raises(ModelNotFound, match="another version"):
        Embedder.load(model_dir)


def test_every_search_tool_gets_the_process_s_one_model(model_dir, tmp_path, monkeypatch):
    sessions = []

    class _SlowSession(_FakeSession):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            sessions.append(self)
            time.sleep(0.1)  # wide window for a second thread to race in

    monkeypatch.setattr(onnxruntime, "InferenceSession", _SlowSession)
    tools = [cdo_rag, manuals_rag, docsvc_rag]
    for tool in tools:
        directory = tmp_path / tool.__name__
        chromadb.PersistentClient(path=str(directory)).create_collection(tool.COLLECTION_NAME)
        monkeypatch.setattr(tool, "CHROMA_DIR", directory)
        monkeypatch.setattr(tool, "_collection", None)
        monkeypatch.setattr(tool, "_model", None)

    with ThreadPoolExecutor(max_workers=6) as pool:
        errors = list(pool.map(lambda tool: tool._ensure_loaded(), tools * 2))

    assert errors == [None] * 6
    assert len(sessions) == 1
    assert {id(tool._model) for tool in tools} == {id(local_models.get_embedder())}


def test_a_failed_load_is_tried_again(model_dir):
    marker = model_dir / "source.json"
    marker.rename(model_dir / "hidden")
    with pytest.raises(ModelNotFound):
        local_models.get_embedder()
    (model_dir / "hidden").rename(marker)
    assert local_models.get_embedder() is local_models.get_embedder()


def test_vectors_match_the_reference(monkeypatch):
    if not is_current(Path(config.EMBEDDING_MODEL_DIR)):
        pytest.skip("run sme-fetch-model first")
    import importlib.util

    path = Path(__file__).parents[1] / "fixtures" / "embedding" / "check_reference.py"
    spec = importlib.util.spec_from_file_location("check_reference", path)
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    monkeypatch.setattr(local_models, "_embedder", None)
    assert check.largest_difference() < check.LIMIT


# --- Reranker ----------------------------------------------------------------


class _FakeRerankerSession(_FakeSession):
    """Scores a pair by the sum of its token ids."""

    def output(self, ids):
        return np.where(ids == 1000, 0, ids).sum(axis=1, keepdims=True)


@pytest.fixture
def reranker_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(onnxruntime, "InferenceSession", _FakeRerankerSession)
    directory = tmp_path / "reranker"
    (directory / "onnx").mkdir(parents=True)
    _write_tokenizer(directory)
    _write_config(directory)
    (directory / "onnx" / "model.onnx").touch()
    return directory


def _write_config(directory: Path, architecture="XLMRobertaForSequenceClassification", labels=1) -> None:
    model_config = {"architectures": [architecture], "id2label": {str(i): f"LABEL_{i}" for i in range(labels)}}
    (directory / "config.json").write_text(json.dumps(model_config))


def test_a_reranker_scores_each_pair_in_order(reranker_dir):
    reranker = Reranker.load(str(reranker_dir))
    pairs = [("two", "four"), ("two", "six six eight"), ("two", "two")]

    assert reranker.predict(pairs, batch_size=2).tolist() == [6, 22, 4]
    assert reranker._session.path == str(reranker_dir / "onnx" / "model.onnx")


def test_a_model_next_to_its_config_is_found(reranker_dir):
    (reranker_dir / "onnx" / "model.onnx").rename(reranker_dir / "model.onnx")
    assert Reranker.load(str(reranker_dir))._session.path == str(reranker_dir / "model.onnx")


def test_several_scores_per_pair_are_refused(reranker_dir, monkeypatch):
    reranker = Reranker.load(str(reranker_dir))
    monkeypatch.setattr(reranker._session, "output", lambda ids: np.zeros((len(ids), 3)))
    with pytest.raises(ValueError, match="reshape"):
        reranker.predict([("two", "four"), ("two", "six")])


@pytest.mark.parametrize(("architecture", "labels"), [("BertModel", 1), ("BertForSequenceClassification", 3)])
def test_a_model_that_is_not_a_reranker_is_refused(reranker_dir, architecture, labels):
    """An embedding model has an ONNX file too, and would score at random."""
    _write_config(reranker_dir, architecture, labels)
    with pytest.raises(ValueError, match="not a reranker"):
        Reranker.load(str(reranker_dir))


def test_a_reranker_without_an_onnx_model_is_refused(reranker_dir):
    (reranker_dir / "onnx" / "model.onnx").rename(reranker_dir / "model.safetensors")
    with pytest.raises(ValueError, match="no ONNX model"):
        Reranker.load(str(reranker_dir))


def test_a_repository_is_checked_before_its_weights_are_downloaded(reranker_dir, monkeypatch):
    downloads = []

    def _download(name, allow_patterns):
        downloads.append((name, allow_patterns))
        return str(reranker_dir)

    monkeypatch.setattr("huggingface_hub.snapshot_download", _download)
    assert Reranker.load("some/reranker")
    weights = ["tokenizer.json", "onnx/model.onnx*", "model.onnx*"]
    assert downloads == [("some/reranker", ["config.json"]), ("some/reranker", weights)]

    _write_config(reranker_dir, "BertModel")
    downloads.clear()
    with pytest.raises(ValueError, match="not a reranker"):
        Reranker.load("some/embedder")
    assert downloads == [("some/embedder", ["config.json"])]
