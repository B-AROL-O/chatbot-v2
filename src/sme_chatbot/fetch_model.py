"""Download the embedding model for ONNX Runtime: the ``sme-fetch-model`` command.

The Docker image runs it at build time. Without Docker, run it once before the first
search or ingestion; it does nothing when the model is already there.

The published model is one file, which ONNX Runtime copies into memory. Here the weights
go to a file of their own, which it maps instead: the process needs about 350 MB less.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

from sme_chatbot import config
from sme_chatbot.index_params import EMBEDDING_MODEL, EMBEDDING_REVISION

REPOSITORY = f"sentence-transformers/{EMBEDDING_MODEL}"
# The files at EMBEDDING_REVISION, by SHA-256. Hash first: after "tokenizer.json",
# gitleaks takes it for an API token.
FILES = {
    "10f7a088420252b26caf819236ca2c9d2987afd0fc06fec7553b542a5655a05a": "onnx/model.onnx",
    "2c3387be76557bd40970cec13153b3bbf80407865484b209e655e5e4729076b8": "tokenizer.json",
}


def is_current(directory: Path) -> bool:
    try:
        source = json.loads((directory / "source.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    return source.get("revision") == EMBEDDING_REVISION


def fetch(directory: Path) -> None:
    """Download, check and convert the model into ``directory``, replacing what is there."""
    directory.mkdir(parents=True, exist_ok=True)
    # Same file system as `directory`, so that the finished files are moved, not copied.
    with tempfile.TemporaryDirectory(dir=directory.parent, prefix=".fetch-model-") as tmp:
        work = Path(tmp)
        for expected, name in FILES.items():
            _download(name, expected, work)
        _split_weights(work / "onnx" / "model.onnx", work / "model.onnx")
        source = {"repository": REPOSITORY, "revision": EMBEDDING_REVISION}
        (work / "source.json").write_text(json.dumps(source, indent=2) + "\n", encoding="utf-8")

        # source.json marks a complete model: removed first and put back last.
        (directory / "source.json").unlink(missing_ok=True)
        for name in ("model.onnx.data", "model.onnx", "tokenizer.json", "source.json"):
            (work / name).replace(directory / name)


def _download(name: str, sha256: str, directory: Path) -> None:
    # Plain HTTPS. The default transfer protocol needs one more host, and where a firewall
    # blocks it the download hangs without an error. Read when huggingface_hub is imported.
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    from huggingface_hub import hf_hub_download

    path = hf_hub_download(REPOSITORY, name, revision=EMBEDDING_REVISION, local_dir=directory)
    with open(path, "rb") as file:
        actual = hashlib.file_digest(file, "sha256").hexdigest()
    if actual != sha256:
        raise ValueError(f"{REPOSITORY}/{name} has SHA-256 {actual}, expected {sha256}")


def _split_weights(source: Path, target: Path) -> None:
    """Rewrite ``source`` as ``target``, with the weights in ``<target>.data``."""
    import onnxruntime

    options = onnxruntime.SessionOptions()
    # The graph stays as published: ONNX Runtime optimizes it for the CPU at every load.
    options.graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_DISABLE_ALL
    options.optimized_model_filepath = str(target)
    options.add_session_config_entry(
        "session.optimized_model_external_initializers_file_name", f"{target.name}.data"
    )
    # Below this size, in bytes, a weight stays in the model file.
    options.add_session_config_entry("session.optimized_model_external_initializers_min_size_in_bytes", "1024")
    onnxruntime.InferenceSession(str(source), options, providers=["CPUExecutionProvider"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Download the embedding model (about 480 MB).")
    parser.add_argument(
        "--directory", type=Path, default=Path(config.EMBEDDING_MODEL_DIR), help="default: $EMBEDDING_MODEL_DIR (%(default)s)"
    )
    directory: Path = parser.parse_args(argv).directory
    if is_current(directory):
        print(f"{directory} is up to date")
        return 0
    try:
        fetch(directory)
    except Exception as exc:  # broad on purpose: network, disk or checksum, all end the command
        print(f"error: could not fetch the embedding model: {exc}", file=sys.stderr)
        return 1
    print(f"{EMBEDDING_MODEL} is ready in {directory}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
