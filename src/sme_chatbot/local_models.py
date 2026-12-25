"""The models that run on this machine, on ONNX Runtime: embeddings and the optional reranker.

There is one embedding model per process: the three search tools and the ingestors all
get it from :func:`get_embedder`. Its files come from ``sme-fetch-model``
(``fetch_model.py``).

``onnxruntime`` and ``tokenizers`` are imported when a model is loaded, so importing this
module stays cheap.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from sme_chatbot import config
from sme_chatbot.index_params import EMBEDDING_MODEL, EMBEDDING_REVISION

if TYPE_CHECKING:
    import numpy as np

logger = logging.getLogger(__name__)

# Tokens of a text the embedding model reads; the rest is ignored. It is the limit the
# stored vectors were computed with, so changing it means rebuilding every store.
_EMBEDDING_MAX_TOKENS = 128

# Tokens of query + chunk the reranker reads; longer pairs are truncated.
_RERANKER_MAX_TOKENS = 512
# Where a repository or directory may keep its ONNX model, in order of preference.
_RERANKER_MODEL_FILES = ("onnx/model.onnx", "model.onnx")

_embedder: Embedder | None = None
_embedder_lock = threading.Lock()


class ModelNotFound(RuntimeError):
    """The embedding model's files are missing, or belong to another version of it."""


class _OnnxModel:
    """A tokenizer and an ONNX Runtime session.

    Calls are serialized: one run already uses every core, so two at once only slow each
    other down.
    """

    def __init__(self, model: Path, tokenizer: Path, *, max_tokens: int) -> None:
        import onnxruntime
        from tokenizers import Tokenizer

        options = onnxruntime.SessionOptions()
        # The arena would hold on to the memory of the largest batch until the process
        # ends. Runs are as fast without it.
        options.enable_cpu_mem_arena = False
        self._session = onnxruntime.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
        self._input_names = {i.name for i in self._session.get_inputs()}
        self._tokenizer = Tokenizer.from_file(str(tokenizer))
        self._pad_id = (self._tokenizer.padding or {}).get("pad_id", 0)
        self._tokenizer.no_padding()  # done in _run_batch
        self._tokenizer.enable_truncation(max_tokens)
        self._lock = threading.Lock()

    def _run(
        self,
        inputs: Sequence[str] | Sequence[tuple[str, str]],
        batch_size: int,
        rows: Callable[[np.ndarray, np.ndarray], np.ndarray],
    ) -> np.ndarray:
        """One result per input, in order. ``rows`` gets a batch's output and attention mask.

        Batches go from the longest inputs to the shortest, so that each needs little padding.
        """
        import numpy as np

        def length(i: int) -> int:
            return len(inputs[i]) if isinstance(inputs[i], str) else sum(map(len, inputs[i]))

        order = sorted(range(len(inputs)), key=length, reverse=True)
        results: list = [None] * len(inputs)
        with self._lock:
            for start in range(0, len(order), batch_size):
                batch = order[start : start + batch_size]
                for i, row in zip(batch, rows(*self._run_batch([inputs[i] for i in batch])), strict=True):
                    results[i] = row
        return np.array(results)

    def _run_batch(self, inputs: list) -> tuple[np.ndarray, np.ndarray]:
        import numpy as np

        encodings = self._tokenizer.encode_batch(inputs)
        shape = (len(encodings), max(len(e.ids) for e in encodings))
        input_ids = np.full(shape, self._pad_id, dtype=np.int64)
        attention_mask = np.zeros(shape, dtype=np.int64)
        token_type_ids = np.zeros(shape, dtype=np.int64)
        for row, encoding in enumerate(encodings):
            n = len(encoding.ids)
            input_ids[row, :n] = encoding.ids
            attention_mask[row, :n] = encoding.attention_mask
            token_type_ids[row, :n] = encoding.type_ids
        feed = {"input_ids": input_ids, "attention_mask": attention_mask, "token_type_ids": token_type_ids}
        output = self._session.run(None, {k: v for k, v in feed.items() if k in self._input_names})[0]
        return output, attention_mask


class Embedder(_OnnxModel):
    """``EMBEDDING_MODEL``: a text's vector is the mean of its tokens' vectors."""

    @classmethod
    def load(cls, directory: Path) -> Embedder:
        try:
            source = json.loads((directory / "source.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise ModelNotFound(f"Embedding model not found in {directory}. Run sme-fetch-model first.") from None
        if source.get("revision") != EMBEDDING_REVISION:
            raise ModelNotFound(f"{directory} holds another version of the embedding model. Run sme-fetch-model again.")
        logger.info("Loading embedding model %s", EMBEDDING_MODEL)
        return cls(directory / "model.onnx", directory / "tokenizer.json", max_tokens=_EMBEDDING_MAX_TOKENS)

    def encode(self, texts: Sequence[str], batch_size: int = 32) -> np.ndarray:
        def mean(hidden: np.ndarray, attention_mask: np.ndarray) -> np.ndarray:
            mask = attention_mask[:, :, None].astype(hidden.dtype)
            return (hidden * mask).sum(axis=1) / mask.sum(axis=1)

        return self._run(texts, batch_size, mean)


def get_embedder() -> Embedder:
    """The process's one embedding model, loaded on first use.

    Raises :class:`ModelNotFound` when its files are not there; the next call tries again.
    """
    global _embedder
    if _embedder is None:
        with _embedder_lock:  # concurrent first calls wait for one load
            if _embedder is None:
                _embedder = Embedder.load(Path(config.EMBEDDING_MODEL_DIR))
    return _embedder


class Reranker(_OnnxModel):
    """A cross-encoder: scores how well a text answers a query."""

    @classmethod
    def load(cls, name: str) -> Reranker:
        """``name`` is a local directory or a Hugging Face repository.

        Raises ``ValueError`` when it holds no reranker, or none in ONNX format.
        """
        # An embedding model would load too, and score at random. Checked before any
        # weights are downloaded.
        directory = _reranker_files(name, "config.json")
        model_config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
        architectures = model_config.get("architectures") or []
        labels = len(model_config.get("id2label") or ())
        if labels != 1 or not any(a.endswith("ForSequenceClassification") for a in architectures):
            raise ValueError(
                f"not a reranker: architectures={architectures}, labels={labels} "
                "(expected a sequence-classification model with one label)"
            )
        # The weights can be in a second file next to the model: model.onnx_data.
        directory = _reranker_files(name, "tokenizer.json", *(f"{path}*" for path in _RERANKER_MODEL_FILES))
        model = next((directory / path for path in _RERANKER_MODEL_FILES if (directory / path).is_file()), None)
        if model is None:
            raise ValueError(f"no ONNX model: expected {' or '.join(_RERANKER_MODEL_FILES)}")
        logger.info("Loading reranker %s", name)
        return cls(model, directory / "tokenizer.json", max_tokens=_RERANKER_MAX_TOKENS)

    def predict(self, pairs: Sequence[tuple[str, str]], batch_size: int = 16) -> np.ndarray:
        """One score per (query, text) pair; only their order means anything."""
        return self._run(pairs, batch_size, lambda scores, _: scores.reshape(len(scores)))


def _reranker_files(name: str, *patterns: str) -> Path:
    """The directory with the files of ``name`` that match ``patterns``, downloaded if needed."""
    if Path(name).is_dir():
        return Path(name)
    from huggingface_hub import snapshot_download

    return Path(snapshot_download(name, allow_patterns=list(patterns)))
