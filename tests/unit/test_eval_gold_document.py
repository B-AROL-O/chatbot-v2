"""Which document counts as the gold one, in both evals (#68).

With a ``Document ID`` only that id does; without one the name is compared with its
folders, so an S3 object ``manual/91123/Manuale.pdf`` and a DocumentService file
``Manuale.pdf`` no longer match. No model, no network: Chroma is in memory.
"""

from __future__ import annotations

import subprocess
import sys

import chromadb
import pytest

from sme_chatbot.eval import retrieval
from sme_chatbot.eval.dataset import EvalItem, load_dataset
from sme_chatbot.eval.scoring import _document_key, is_gold_document, score_citations


def _item(**overrides) -> EvalItem:
    fields = dict(
        id="Q01",
        categoria="Dato tecnico semplice",
        difficolta=1,
        domanda="Qual è la coppia della 91123?",
        risposta_attesa="47 Nm",
        comportamento_atteso="",
        capitolo_fonte="",
        pag_stampata="8",
        documento="Manuale.pdf",
        serial="91123",
        gold_pages=frozenset({8}),
    )
    fields.update(overrides)
    return EvalItem(**fields)


def _citation(document_id: str, filename: str, page: int = 18) -> dict:
    return {"source": filename, "filename": filename, "document_id": document_id, "page": page}


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def test_a_name_keeps_its_folders_so_sources_with_one_name_stay_apart():
    assert _document_key("manual/91123/Manuale.pdf") == "manual/91123/manuale"
    assert _document_key("Manuale.pdf") == "manuale"
    assert not is_gold_document(_item(), None, "manual/91123/Manuale.pdf")
    assert is_gold_document(_item(documento="manual/91123/Manuale.pdf"), None, "manual\\91123\\MANUALE.PDF")


def test_a_name_without_folders_matches_as_before():
    # What every golden set written so far contains: case, accents and extension still fold.
    assert is_gold_document(_item(documento="90001_manual_IT.pdf"), "any-id", "90001_Manual_IT.PDF")
    assert not is_gold_document(_item(documento="90001_manual_IT.pdf"), None, "90001_manual_DE.pdf")
    assert not is_gold_document(_item(documento=""), None, "")


def test_a_legacy_citation_with_a_share_path_in_source_still_matches_by_basename():
    legacy = {"source": "\\\\fileserver\\manuali\\Manuale.pdf", "page": 18}
    assert score_citations(_item(), [legacy]).gold_doc_cited


# ---------------------------------------------------------------------------
# Document ID
# ---------------------------------------------------------------------------


def test_with_a_document_id_a_same_name_document_is_not_the_gold_one():
    item = _item(document_id="docsvc-42")
    score = score_citations(item, [_citation("s3-7", "Manuale.pdf")])
    assert not score.gold_doc_cited
    assert score.other_documents == ["manuale"]
    assert score.gold_document_id == "docsvc-42"


def test_with_a_document_id_the_id_alone_decides():
    item = _item(document_id="docsvc-42")
    assert score_citations(item, [_citation("docsvc-42", "Manuale (rev 3).pdf")]).gold_doc_cited
    assert not is_gold_document(item, None, "Manuale.pdf")


def test_the_document_id_column_is_optional(tmp_path):
    header = "ID,Categoria,Domanda,Risposta attesa,Pag. stampata,Documento"
    rows = ["Q01,Dato tecnico semplice,Coppia della 91123?,47 Nm,8,Manuale.pdf"]
    without = tmp_path / "without-domande.csv"
    without.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
    assert load_dataset(without, rubric=False).items[0].gold_document_id == ""

    with_id = tmp_path / "with-domande.csv"
    with_id.write_text(f"{header},Document ID\n{rows[0]}, docsvc-42 \n", encoding="utf-8")
    assert load_dataset(with_id, rubric=False).items[0].gold_document_id == "docsvc-42"


# ---------------------------------------------------------------------------
# Retrieval benchmark
# ---------------------------------------------------------------------------


def _chunk(document_id: str, filename: str, page: int = 18, serial: str = "91123"):
    return (f"{document_id}::p{page}", "text", {"document_id": document_id, "filename": filename, "page": page, "serial": serial}, None)


def test_a_retrieval_hit_needs_the_gold_id_when_the_item_has_one():
    item = _item(document_id="docsvc-42")
    assert not retrieval._hit(item, _chunk("s3-7", "Manuale.pdf"), offset=10, tolerance=2)
    assert retrieval._hit(item, _chunk("docsvc-42", "Manuale.pdf"), offset=10, tolerance=2)


def test_a_retrieval_hit_from_a_foldered_same_name_document_no_longer_counts():
    assert not retrieval._hit(_item(), _chunk("s3-7", "manual/91123/Manuale.pdf"), offset=10, tolerance=2)
    assert retrieval._hit(_item(), _chunk("docsvc-42", "Manuale.pdf"), offset=10, tolerance=2)


@pytest.fixture()
def library():
    collection = chromadb.EphemeralClient().get_or_create_collection("gold_document_test")
    chunks = [
        ("docsvc-42", "Manuale.pdf", "91123"),
        ("docsvc-43", "manuale.PDF", "91123"),  # a second document with the same key
        ("s3-7", "manual/91123/Manuale.pdf", "91123"),  # folders: a different key
        ("docsvc-50", "Manuale.pdf", "90001"),  # another machine
        ("docsvc-60", "Unico.pdf", "91123"),
    ]
    collection.add(
        ids=[f"{doc}::c{i}" for i, (doc, _, _) in enumerate(chunks)],
        documents=["x"] * len(chunks),
        metadatas=[{"document_id": doc, "filename": name, "serial": serial} for doc, name, serial in chunks],
        embeddings=[[1.0, float(i)] for i in range(len(chunks))],
    )
    return collection


def test_items_whose_documento_names_several_documents_under_their_matricola_are_listed(library):
    items = [
        _item(id="Q01"),  # Manuale.pdf under 91123: docsvc-42 and docsvc-43
        _item(id="Q02", documento="Unico.pdf"),  # one document
        _item(id="Q03", document_id="docsvc-42"),  # has an id: the name is not used
        _item(id="Q04", serial="90001"),  # one Manuale.pdf under 90001
        _item(id="Q05", documento="manual/91123/Manuale.pdf"),  # the S3 object alone
    ]
    assert retrieval.ambiguous_documents(items, library) == {"Q01": ["docsvc-42", "docsvc-43"]}


def test_the_scorer_imports_nothing_from_http_chroma_or_langfuse():
    code = (
        "import sys; import sme_chatbot.eval.scoring; "
        "bad = [m for m in ('httpx', 'requests', 'chromadb', 'langfuse', 'openai') if m in sys.modules]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
