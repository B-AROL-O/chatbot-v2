"""Backend, ingestors and Gradio frontend: each runs without the others' code and packages.

pyproject.toml has one dependency group per role. Two things can undo that split
without any other test noticing, because the test environment has every group
installed: an import that reaches into another role's code, and a package added to
the wrong group.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Run in a fresh interpreter. The modules named in argv can't be imported, as if
# they were not installed, so an import hidden inside a function fails too.
_BLOCK = """
import sys

BLOCKED = sys.argv[1].split()


def blocked(name):
    return any(name == b or name.startswith(b + ".") for b in BLOCKED)


class Blocker:
    def find_spec(self, name, path=None, target=None):
        if blocked(name):
            raise ModuleNotFoundError(f"{name} belongs to another role", name=name)


sys.meta_path.insert(0, Blocker())
"""

_BACKEND = """
import chromadb

from sme_chatbot.api.main import create_app
from sme_chatbot.index_params import CHUNK_OVERLAP, CHUNK_SIZE
from sme_chatbot.tools import docsvc_rag

create_app()

page = "".join(f"riga {i:04d} della tabella. " for i in range(80))
step = CHUNK_SIZE - CHUNK_OVERLAP
chunks = [page[i : i + CHUNK_SIZE] for i in range(0, len(page) - CHUNK_OVERLAP, step)]
assert len(chunks) > 1
docsvc_rag._collection = chromadb.EphemeralClient().create_collection("docsvc")
docsvc_rag._collection.add(
    ids=[str(i) for i in range(len(chunks))],
    documents=chunks,
    embeddings=[[0.0, 1.0]] * len(chunks),
    metadatas=[
        {"document_id": "m", "version_id": "v1", "filename": "m.pdf", "page": 1, "chunk": i} for i in range(len(chunks))
    ],
)
result = docsvc_rag.read_pages(document_id="m", pages=[1])
assert result["results"][0]["text"] == page, result
"""

_INGEST = """
import sme_chatbot.ingestion.ingest_docsvc
import sme_chatbot.ingestion.ingest_s3
"""

_FRONTEND = f"""
sys.path.insert(0, {str(ROOT / "frontends")!r})
import gradio_app
"""


@pytest.mark.parametrize(
    ("code", "others"),
    [
        pytest.param(
            _BACKEND, "sme_chatbot.ingestion sme_chatbot.clients pymupdf pymupdf4llm msal boto3 docx gradio", id="backend"
        ),
        pytest.param(_INGEST, "sme_chatbot.api fastapi openai langfuse sse_starlette gradio", id="ingest"),
        pytest.param(_FRONTEND, "sme_chatbot chromadb onnxruntime tokenizers openai langfuse", id="frontend"),
    ],
)
def test_a_role_never_imports_another_roles_modules(tmp_path, code, others):
    env = {**os.environ, "AUTH_MODE": "dev", "LLM_BASE_URL": "http://localhost:1/v1", "LLM_API_TOKEN": "x", "LLM_MODEL": "m"}
    result = subprocess.run(
        [sys.executable, "-c", _BLOCK + code, others], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr[-3000:]


# Packages only one role needs. `requests` is in none of these lists: msal and the
# OTLP exporter bring it along.
_BACKEND_ONLY = {"langfuse", "openai", "sse-starlette", "opentelemetry-instrumentation-logging"}
_INGEST_ONLY = {"boto3", "botocore", "msal", "pymupdf", "python-docx"}
_FRONTEND_ONLY = {"gradio", "gradio-client", "pandas"}
_RETRIEVAL = {"chromadb", "onnxruntime"}
_NO_ROLE = {"kubernetes", "openpyxl", "pytest", "pytest-asyncio", "respx", "sentence-transformers", "torch", "transformers"}


@pytest.mark.parametrize(
    ("group", "needs", "others"),
    [
        ("backend", _BACKEND_ONLY | _RETRIEVAL, _INGEST_ONLY | _FRONTEND_ONLY | _NO_ROLE),
        ("ingest", _INGEST_ONLY | _RETRIEVAL, _BACKEND_ONLY | _FRONTEND_ONLY | _NO_ROLE),
        ("frontend", _FRONTEND_ONLY, _BACKEND_ONLY | _INGEST_ONLY | _RETRIEVAL | _NO_ROLE),
    ],
)
def test_a_group_has_no_package_of_another_role(group, needs, others):
    # `uv run`, which CI uses, sets UV to its own path.
    uv = os.environ.get("UV") or shutil.which("uv")
    if uv is None:
        pytest.skip("needs uv")
    exported = subprocess.run(
        [uv, "export", "--frozen", "--only-group", group, "--no-hashes", "--no-annotate", "--no-header"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    packages = {line.split("==")[0].split("[")[0].strip() for line in exported.splitlines() if "==" in line}
    assert needs <= packages
    assert not packages & others
