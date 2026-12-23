"""Unit/integration tests for ``sme_chatbot.tools.docsvc_rag`` (WP7).

Exercises ``search_documents`` against a tmp-dir Chroma collection seeded
with §4.3-shaped metadata, using a deterministic fake embedder so no model
download / network access is required. Covers the WP7/WP8 acceptance cases:

- ``category`` filter is respected
- a chunk outside ``permitted_document_ids`` is NEVER returned, regardless
  of similarity
- an empty permitted set returns zero results
- an absent collection/store degrades to a friendly "run ingestion first"
  message, never an exception
- identity binding survives the ``make_dispatch``/``dispatch`` -> JSON
  round trip used by the chat loop's tool dispatch

All Chroma stores live under ``tmp_path`` — nothing is written under
``data/``, and the module is reloaded per-test with ``CHROMA_DOCSVC_DIR``
monkeypatched so the suite is independent of any real ``.env``.
"""

from __future__ import annotations

import importlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import numpy as np
import pytest

from sme_chatbot.core.events import RequestIdentity


class _FakeModel:
    """Deterministic fake embedder: encodes text -> a fixed 2-D vector
    derived from a hash of the string, so no model download is needed and
    results are reproducible across the test and the seeding helper."""

    def encode(self, texts):
        vecs = []
        for t in texts:
            h = abs(hash(t)) % 1000
            vecs.append([h / 1000.0, (1000 - h) / 1000.0])
        return np.array(vecs)


@pytest.fixture()
def docsvc_rag_module(tmp_path, monkeypatch):
    """Import ``docsvc_rag`` fresh, pointed at a tmp Chroma dir.

    Reloads ``config`` first so ``CHROMA_DOCSVC_DIR`` picks up the
    monkeypatched env var, then reloads ``docsvc_rag`` so its module-level
    ``CHROMA_DIR`` constant (captured at import time from ``config``) is
    recomputed against the tmp path.
    """
    monkeypatch.setenv("CHROMA_DOCSVC_DIR", str(tmp_path / "chroma_docsvc_db"))
    monkeypatch.setenv("RERANKER_MODEL", "")

    from sme_chatbot import config as config_module

    importlib.reload(config_module)

    from sme_chatbot.tools import docsvc_rag as docsvc_rag_module

    importlib.reload(docsvc_rag_module)

    yield docsvc_rag_module

    # Leave no lazy-loaded state (fake model/collection) bleeding into other
    # tests that import the module fresh again.
    docsvc_rag_module._model = None
    docsvc_rag_module._collection = None


def _seed_collection(chroma_dir, chunks):
    """chunks: list of (id, text, metadata) triples. Embeds with the same
    deterministic fake used by the tests so query vectors are comparable."""
    import chromadb

    from sme_chatbot import config

    fake = _FakeModel()
    client = chromadb.PersistentClient(path=str(chroma_dir))
    collection = client.get_or_create_collection(config.CHROMA_DOCSVC_COLLECTION)
    ids = [c[0] for c in chunks]
    texts = [c[1] for c in chunks]
    metas = [c[2] for c in chunks]
    embeddings = fake.encode(texts).tolist()
    collection.add(ids=ids, documents=texts, metadatas=metas, embeddings=embeddings)
    return collection


_CHUNKS = [
    (
        "doc-A::v1::p1::c0",
        "How to replace the head unit on the AL machine.",
        {
            "document_id": "doc-A",
            "version_id": "v1",
            "version_number": 1,
            "source": "Sharepoint",
            "category": "Manual",
            "filename": "manual_al.pdf",
            "page": 1,
            "chunk": 0,
            "serial": "91123",
        },
    ),
    (
        "doc-B::v1::p3::c0",
        "How to replace the head unit -- CDO report variant.",
        {
            "document_id": "doc-B",
            "version_id": "v1",
            "version_number": 1,
            "source": "Sharepoint",
            "category": "CDO",
            "filename": "cdo_report.pdf",
            "page": 3,
            "chunk": 0,
            "serial": "91999",
        },
    ),
    (
        "doc-SECRET::v1::p1::c0",
        "How to replace the head unit -- confidential customer variant.",
        {
            "document_id": "doc-SECRET",
            "version_id": "v1",
            "version_number": 1,
            "source": "Sharepoint",
            "category": "Manual",
            "filename": "secret.pdf",
            "page": 1,
            "chunk": 0,
            "serial": "91123",
        },
    ),
]


def _seed_and_patch(module, monkeypatch, chunks=_CHUNKS):
    """Seed the tmp Chroma collection and wire the module's lazy-loaded
    globals directly to the fake model + collection (bypassing
    ``_ensure_loaded``'s real SentenceTransformer/model-download path)."""
    import chromadb

    chroma_dir = module.CHROMA_DIR
    chroma_dir.mkdir(parents=True, exist_ok=True)
    _seed_collection(chroma_dir, chunks)

    monkeypatch.setattr(module, "_model", _FakeModel())
    client = chromadb.PersistentClient(path=str(chroma_dir))
    monkeypatch.setattr(module, "_collection", client.get_collection(module.COLLECTION_NAME))


# ---------------------------------------------------------------------------
# Absent store / collection -> friendly message, never an exception
# ---------------------------------------------------------------------------


def test_absent_store_gives_friendly_message_not_exception(docsvc_rag_module):
    # CHROMA_DIR does not exist at all (nothing has been ingested yet).
    result = docsvc_rag_module.search_documents("come si sostituisce la testata?")
    assert "error" in result
    assert "ingestion" in result["error"].lower() or "run" in result["error"].lower()


def test_absent_collection_in_existing_dir_gives_friendly_message(docsvc_rag_module):
    # The Chroma dir exists (e.g. leftover empty PersistentClient store) but
    # the collection was never created.
    import chromadb

    docsvc_rag_module.CHROMA_DIR.mkdir(parents=True, exist_ok=True)
    chromadb.PersistentClient(path=str(docsvc_rag_module.CHROMA_DIR))  # no collection created

    result = docsvc_rag_module.search_documents("query")
    assert "error" in result
    assert "run" in result["error"].lower() or "ingestion" in result["error"].lower()


# ---------------------------------------------------------------------------
# category filter respected
# ---------------------------------------------------------------------------


def test_category_filter_excludes_other_categories(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch)

    res = docsvc_rag_module.search_documents("replace the head unit", n_results=10, category="Manual")
    assert "error" not in res
    returned_ids = {r["document_id"] for r in res["results"]}
    assert returned_ids <= {"doc-A", "doc-SECRET"}
    assert "doc-B" not in returned_ids


# ---------------------------------------------------------------------------
# permitted_document_ids: never returns chunks outside the permitted set
# ---------------------------------------------------------------------------


def test_permitted_document_ids_excludes_out_of_scope_chunk_regardless_of_similarity(
    docsvc_rag_module, monkeypatch
):
    _seed_and_patch(docsvc_rag_module, monkeypatch)

    # doc-SECRET's text is the closest lexical/semantic match to the query
    # among the three (same phrasing as doc-A/doc-B) -- it must still never
    # come back once identity excludes it, no category filter applied.
    identity = RequestIdentity(permitted_document_ids=["doc-A", "doc-B"])
    res = docsvc_rag_module.search_documents("replace the head unit", n_results=10, identity=identity)
    assert "error" not in res
    returned_ids = {r["document_id"] for r in res["results"]}
    assert "doc-SECRET" not in returned_ids
    assert returned_ids <= {"doc-A", "doc-B"}


def test_empty_permitted_set_returns_zero_results(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch)

    identity_none = RequestIdentity(permitted_document_ids=[])
    res = docsvc_rag_module.search_documents("replace the head unit", n_results=10, identity=identity_none)
    assert "error" not in res
    assert res["results"] == []


def test_result_shape_has_all_documented_fields(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch)

    identity_a_only = RequestIdentity(permitted_document_ids=["doc-A"])
    res = docsvc_rag_module.search_documents("replace the head unit", n_results=10, identity=identity_a_only)
    assert len(res["results"]) == 1
    entry = res["results"][0]
    for key in (
        "text",
        "document_id",
        "version_id",
        "filename",
        "repository",
        "category",
        "page",
        "language",
        "distance",
    ):
        assert key in entry
    assert entry["document_id"] == "doc-A"
    assert entry["filename"] == "manual_al.pdf"
    # The origin network share is reported as `repository`, and no
    # longer under a `source` key that the citation layer would mistake for
    # the document's own name.
    assert entry["repository"] == "Sharepoint"
    assert "source" not in entry


# ---------------------------------------------------------------------------
# language filter: IT/DE translations of the same manual
# must not cross-contaminate each other's results.
# ---------------------------------------------------------------------------


def test_language_filter_excludes_other_language_translation(docsvc_rag_module, monkeypatch):
    chunks = [
        (
            "doc-IT::v1::p1::c0",
            "coppia di serraggio vite M12: 47 Nm",
            {
                "document_id": "doc-IT",
                "version_id": "v1",
                "version_number": 1,
                "source": "Sharepoint",
                "category": "Manual",
                "filename": "90001_manual_IT.pdf",
                "page": 44,
                "chunk": 0,
                "serial": "90001",
                "language": "IT",
            },
        ),
        (
            "doc-DE::v1::p1::c0",
            "Anzugsdrehmoment Schraube M12: 47 Nm",
            {
                "document_id": "doc-DE",
                "version_id": "v1",
                "version_number": 1,
                "source": "Sharepoint",
                "category": "Manual",
                "filename": "90001_manual_DE.pdf",
                "page": 44,
                "chunk": 0,
                "serial": "90001",
                "language": "DE",
            },
        ),
    ]
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=chunks)

    res = docsvc_rag_module.search_documents(
        "coppia di serraggio vite M12", n_results=10, language="it"
    )
    assert "error" not in res
    returned_ids = {r["document_id"] for r in res["results"]}
    assert returned_ids == {"doc-IT"}
    assert "doc-DE" not in returned_ids


def _lang_chunk(doc, language, text="coppia di serraggio vite M12: 47 Nm"):
    meta = {"document_id": doc, "version_id": "v1", "version_number": 1, "source": "Sharepoint", "category": "manual",
            "filename": f"{doc}.pdf", "page": 44, "chunk": 0, "serial": "90001", "language": language}
    return (f"{doc}::v1::p44::c0", text, meta)


def test_language_filter_matches_a_lowercase_stored_language(docsvc_rag_module, monkeypatch):
    # The 2026-10-15 archive stores "it"/"de"; an uppercase-only clause returned nothing
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=[_lang_chunk("doc-it", "it"), _lang_chunk("doc-de", "de")])

    res = docsvc_rag_module.search_documents("coppia di serraggio vite M12", n_results=10, language="IT")

    assert {r["document_id"] for r in res["results"]} == {"doc-it"}


def test_a_language_filter_that_leaves_nothing_is_retried_without_it(docsvc_rag_module, monkeypatch):
    # Bilingual manuals carry a combined code ("it-ro") that no single-language filter matches
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=[_lang_chunk("doc-itro", "it-ro")])

    res = docsvc_rag_module.search_documents("coppia di serraggio vite M12", n_results=10, language="it")

    assert {r["document_id"] for r in res["results"]} == {"doc-itro"}


def test_the_fallback_never_widens_access(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=[_lang_chunk("doc-itro", "it-ro")])
    identity = RequestIdentity(permitted_document_ids=[])

    res = docsvc_rag_module.search_documents("coppia di serraggio vite M12", n_results=10, language="it", identity=identity)

    assert res["results"] == []


# ---------------------------------------------------------------------------
# customer filter: resolved to every stored spelling of the name asked about
#, and retried without it when it still leaves nothing
# ("harbor springs" vs "harbor springs llc").
# ---------------------------------------------------------------------------


def _customer_chunk(doc, customer, serial="62935", language="en", text="spindle rebuild, rust on four chucks"):
    meta = {"document_id": doc, "version_id": "v1", "version_number": 1, "source": "Sharepoint", "category": "tsr",
            "filename": f"{doc}.pdf", "page": 1, "chunk": 0, "serial": serial, "language": language,
            "customer": customer}
    return (f"{doc}::v1::p1::c0", text, meta)


_HARBOR = [_customer_chunk("wo-llc", "harbor springs llc"), _customer_chunk("wo-comma", "harbor springs, llc")]


@pytest.mark.parametrize(
    ("name", "canonical"),
    [
        ("Harbor Springs, LLC", "harbor springs"),
        ("harbor springs llc", "harbor springs"),
        ("Northwind Beverages US Inc.", "northwind beverages us"),
        ("Kestrel Company Ltd.", "kestrel"),
        ("Vinagres de Prueba, S. L.", "vinagres de prueba"),
        ("Vinagres de Prueba, S.L", "vinagres de prueba"),
        ("Acqua Minerale S.p.A.", "acqua minerale"),
        ("Harbor Springs-Eastfield", "harbor springs eastfield"),
        ("LLC", "llc"),  # the first word is always kept
    ],
)
def test_canonical_customer(docsvc_rag_module, name, canonical):
    assert docsvc_rag_module.canonical_customer(name) == canonical


@pytest.mark.parametrize("asked", ["Harbor Springs", "Harbor Springs LLC", "harbor springs, llc", "Harbor",
                                   "Harbor Springs-Eastfield"])
def test_a_customer_matches_every_spelling_of_its_name(docsvc_rag_module, monkeypatch, asked):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_HARBOR)

    res = docsvc_rag_module.search_documents("spindle rebuild", n_results=10, customer=asked)

    assert {r["document_id"] for r in res["results"]} == {"wo-llc", "wo-comma"}
    assert {r["customer"] for r in res["results"]} == {"harbor springs llc", "harbor springs, llc"}
    assert "note" not in res


def test_another_customer_with_a_shared_word_is_not_matched(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=[*_HARBOR, _customer_chunk("wo-falls", "harbor falls water inc")])

    res = docsvc_rag_module.search_documents("spindle rebuild", n_results=10, customer="Harbor Springs")

    assert {r["document_id"] for r in res["results"]} == {"wo-llc", "wo-comma"}


def test_an_exact_canonical_match_wins_over_longer_names(docsvc_rag_module, monkeypatch):
    chunks = [_customer_chunk("wo-sbg", "summit bottling group llc"), _customer_chunk("wo-sbg-ca", "summit bottling group canada")]
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=chunks)

    assert docsvc_rag_module.resolve_customer("Summit Bottling Group") == ["summit bottling group llc"]
    assert sorted(docsvc_rag_module.resolve_customer("Summit")) == ["summit bottling group canada", "summit bottling group llc"]


def test_a_too_short_customer_is_not_resolved(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_HARBOR)

    assert docsvc_rag_module.resolve_customer("Ni") == []


def test_new_customers_are_picked_up_when_the_cache_expires(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_HARBOR)
    assert docsvc_rag_module.resolve_customer("Acme") == []
    docsvc_rag_module._collection.add(ids=["wo-acme::v1::p1::c0"], documents=["x"], embeddings=_FakeModel().encode(["x"]).tolist(),
                                      metadatas=[_customer_chunk("wo-acme", "acme foods inc")[2]])

    assert docsvc_rag_module.resolve_customer("Acme") == []  # still cached
    clock = docsvc_rag_module.time.monotonic() + docsvc_rag_module._CUSTOMER_CACHE_SECONDS + 1
    monkeypatch.setattr(docsvc_rag_module.time, "monotonic", lambda: clock)
    assert docsvc_rag_module.resolve_customer("Acme") == ["acme foods inc"]


def test_a_customer_filter_that_leaves_nothing_is_retried_without_it(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_HARBOR)

    res = docsvc_rag_module.search_documents("spindle rebuild", n_results=10, customer="Acme Foods")

    assert {r["document_id"] for r in res["results"]} == {"wo-llc", "wo-comma"}
    assert {r["customer"] for r in res["results"]} == {"harbor springs llc", "harbor springs, llc"}
    # The model is told the results are not filtered, so it checks each one's customer
    assert "NOT filtered by customer" in res["note"]
    assert "'Acme Foods'" in res["note"]


def test_customer_names_are_logged_at_debug_only(docsvc_rag_module, monkeypatch, caplog):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_HARBOR)

    with caplog.at_level("DEBUG", logger=docsvc_rag_module.logger.name):
        docsvc_rag_module.search_documents("spindle rebuild", customer="Acme Foods")
        docsvc_rag_module.search_documents("spindle rebuild", customer="Harbor Springs")

    for name in ("acme", "harbor"):
        assert {r.levelname for r in caplog.records if name in r.getMessage().lower()} == {"DEBUG"}


def test_the_customer_fallback_keeps_the_other_filters(docsvc_rag_module, monkeypatch):
    chunks = [_customer_chunk("wo-62935", "harbor springs llc", serial="62935"),
              _customer_chunk("wo-40211", "harbor springs llc", serial="40211")]
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=chunks)

    res = docsvc_rag_module.search_documents("spindle rebuild", n_results=10, customer="Acme", serial="40211")

    assert {r["document_id"] for r in res["results"]} == {"wo-40211"}
    assert "note" in res


def test_customer_and_language_filters_that_leave_nothing_are_both_dropped(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=[_customer_chunk("wo-it", "harbor springs llc", language="it")])

    res = docsvc_rag_module.search_documents("spindle rebuild", n_results=10, customer="Acme", language="en")

    assert {r["document_id"] for r in res["results"]} == {"wo-it"}
    assert "note" in res


@pytest.mark.parametrize("asked", ["Harbor Springs", "Acme"])
def test_customer_matching_never_widens_access(docsvc_rag_module, monkeypatch, asked):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_HARBOR)
    identity = RequestIdentity(permitted_document_ids=["wo-comma"])

    res = docsvc_rag_module.search_documents("spindle rebuild", n_results=10, customer=asked, identity=identity)

    assert {r["document_id"] for r in res["results"]} == {"wo-comma"}


def test_no_note_when_the_fallback_finds_nothing_either(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_HARBOR)
    identity = RequestIdentity(permitted_document_ids=[])

    res = docsvc_rag_module.search_documents("spindle rebuild", n_results=10, customer="Acme", identity=identity)

    assert res == {"results": []}


# ---------------------------------------------------------------------------
# Identity binding through make_dispatch/dispatch JSON round trip
# ---------------------------------------------------------------------------


def test_dispatch_and_make_dispatch_bind_identity_through_json_round_trip(docsvc_rag_module, monkeypatch):
    chunks = [
        (
            "doc-A::v1::p1::c0",
            "spare parts list",
            {
                "document_id": "doc-A",
                "version_id": "v1",
                "version_number": 1,
                "source": "Sharepoint",
                "category": "Manual",
                "filename": "manual_al.pdf",
                "page": 1,
                "chunk": 0,
            },
        ),
        (
            "doc-B::v1::p1::c0",
            "spare parts list",
            {
                "document_id": "doc-B",
                "version_id": "v1",
                "version_number": 1,
                "source": "Sharepoint",
                "category": "Manual",
                "filename": "manual_b.pdf",
                "page": 1,
                "chunk": 0,
            },
        ),
    ]
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=chunks)

    # Default module-level dispatch: unrestricted (identity=None ->
    # search_documents substitutes RequestIdentity()).
    raw = docsvc_rag_module.dispatch("search_documents", {"query": "spare parts", "n_results": 10})
    payload = json.loads(raw)
    assert {r["document_id"] for r in payload["results"]} == {"doc-A", "doc-B"}

    # make_dispatch(identity) binds identity into the closure; the
    # LLM-supplied arguments never carry it, yet the JSON-encoded result is
    # scoped to what the bound identity permits.
    scoped_dispatch = docsvc_rag_module.make_dispatch(RequestIdentity(permitted_document_ids=["doc-A"]))
    raw = scoped_dispatch("search_documents", {"query": "spare parts", "n_results": 10})
    payload = json.loads(raw)
    assert {r["document_id"] for r in payload["results"]} == {"doc-A"}

    # Unknown tool name -> graceful JSON error, never an exception.
    raw = docsvc_rag_module.dispatch("nope", {})
    assert json.loads(raw)["error"] == "Unknown tool: nope"


# ---------------------------------------------------------------------------
# Hybrid retrieval (plan WP1): lexical candidates fused with dense ones, and
# the lexical path can never widen access.
# ---------------------------------------------------------------------------


def _manual_meta(document_id, page, chunk=0, serial="90001", filename="90001_manual_IT.pdf"):
    return {
        "document_id": document_id,
        "version_id": "v1",
        "version_number": 1,
        "source": "Sharepoint",
        "category": "manual",
        "filename": filename,
        "page": page,
        "chunk": chunk,
        "serial": serial,
        "language": "IT",
    }


_MANUAL_CHUNKS = [
    ("m::v1::p18::c0", "4.3 DATI TECNICI<br>PRODUZIONE NOMINALE<br>Pezzi/ora 9000 bph\n\n8 \n", _manual_meta("m", 18)),
    ("m::v1::p19::c0", "4.4 TABELLA COPPIE DI SERRAGGIO VITI\n\n9 \n", _manual_meta("m", 19)),
] + [(f"m::v1::p{p}::c0", f"testo generico pagina {p}", _manual_meta("m", p)) for p in range(20, 60)]


def _build_lexical(module, chunks):
    from sme_chatbot.tools.lexical_index import LexicalIndex

    index = LexicalIndex(module.config.LEXICAL_INDEX_PATH)
    index.add([c[0] for c in chunks], [c[1] for c in chunks], [c[2] for c in chunks])
    index.close()
    module._lexical = None  # force a fresh lazy load against the new file


def test_hybrid_finds_the_table_chunk_dense_alone_ranks_low(docsvc_rag_module, monkeypatch):
    # The fake embedder ranks by hash, i.e. arbitrarily: only the lexical
    # half can reliably put page 18 in the top 3.
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_MANUAL_CHUNKS)
    _build_lexical(docsvc_rag_module, _MANUAL_CHUNKS)
    res = docsvc_rag_module.search_documents("produzione nominale", n_results=3, serial="90001")
    pages = [r["page"] for r in res["results"]]
    assert 18 in pages


def test_lexical_path_never_returns_a_chunk_outside_identity(docsvc_rag_module, monkeypatch):
    """The FTS pre-filter is a recall aid only: even when the lexical index's
    own metadata would let a chunk through, the Chroma re-fetch with the real
    ``where`` must drop it."""
    secret = ("s::v1::p1::c0", "PRODUZIONE NOMINALE riservata", _manual_meta("s", 1, filename="secret.pdf"))
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_MANUAL_CHUNKS + [secret])
    # Index the secret chunk under a *lying* document_id, so the SQL
    # pre-filter (document_id IN permitted) would accept it.
    lying = (secret[0], secret[1], {**secret[2], "document_id": "m"})
    _build_lexical(docsvc_rag_module, _MANUAL_CHUNKS + [lying])

    identity = RequestIdentity(permitted_document_ids=["m"])
    res = docsvc_rag_module.search_documents("produzione nominale riservata", n_results=20, identity=identity)
    assert res["results"]
    assert all(r["document_id"] == "m" for r in res["results"])


def test_a_search_logs_the_number_of_permitted_machines_not_the_list(docsvc_rag_module, monkeypatch, caplog):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_MANUAL_CHUNKS)
    machines = [f"9{i:04d}" for i in range(500)]
    # DEBUG: the search line carries the query, so it is never logged above it (#22).
    with caplog.at_level("DEBUG", logger=docsvc_rag_module.logger.name):
        docsvc_rag_module.search_documents("produzione", identity=RequestIdentity(permitted_serials=machines))
    assert "permitted_serials=500" in caplog.text
    assert "90123" not in caplog.text


def test_permitted_serials_keep_other_machines_out_of_both_retrieval_paths(docsvc_rag_module, monkeypatch):
    """The scope's machine list filters the dense query and the lexical re-fetch alike,
    and the model's own serial argument can narrow it but never widen it."""
    other = ("o::v1::p18::c0", "4.3 DATI TECNICI PRODUZIONE NOMINALE altra macchina", _manual_meta(
        "o", 18, serial="m04242", filename="M04242_manual_IT.pdf"
    ))
    chunks = _MANUAL_CHUNKS + [other]
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=chunks)
    _build_lexical(docsvc_rag_module, chunks)
    search = docsvc_rag_module.search_documents

    mine = RequestIdentity(permitted_serials=["90001"])
    res = search("produzione nominale", n_results=20, identity=mine)
    assert res["results"]
    assert {r["document_id"] for r in res["results"]} == {"m"}
    assert search("produzione nominale", n_results=20, identity=mine, serial="M04242")["results"] == []

    theirs = RequestIdentity(permitted_serials=["M04242"])
    assert {r["document_id"] for r in search("produzione nominale", n_results=20, identity=theirs)["results"]} == {"o"}

    nothing = RequestIdentity(permitted_serials=[])
    assert search("produzione nominale", n_results=20, identity=nothing)["results"] == []


def test_dense_mode_ignores_the_lexical_index(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_MANUAL_CHUNKS)
    _build_lexical(docsvc_rag_module, _MANUAL_CHUNKS)
    monkeypatch.setattr(docsvc_rag_module.config, "RETRIEVAL_MODE", "dense")
    assert docsvc_rag_module._get_lexical() is None


# ---------------------------------------------------------------------------
# read_pages (plan WP4)
# ---------------------------------------------------------------------------


def test_read_pages_rejoins_chunks_without_the_overlap(docsvc_rag_module, monkeypatch):
    from sme_chatbot.ingestion.ingest_docsvc import chunk_text

    page_text = "".join(f"riga {i:04d} della tabella. " for i in range(80))
    chunks = [
        (f"m::v1::p19::c{i}", chunk, _manual_meta("m", 19, chunk=i)) for i, chunk in enumerate(chunk_text(page_text))
    ]
    assert len(chunks) > 1
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=chunks)

    res = docsvc_rag_module.read_pages("90001_manual_IT.pdf", [19])
    assert res["results"][0]["text"] == page_text
    assert res["results"][0]["page"] == 19


def test_read_pages_maps_printed_page_numbers_from_footers(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_MANUAL_CHUNKS)
    res = docsvc_rag_module.read_pages("90001_manual_IT.pdf", [8], printed=True)
    assert [(r["page"], r["printed_page"]) for r in res["results"]] == [(18, 8)]


def test_read_pages_respects_identity(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_MANUAL_CHUNKS)
    res = docsvc_rag_module.read_pages(
        "90001_manual_IT.pdf", [18], identity=RequestIdentity(permitted_document_ids=["other"])
    )
    assert res["results"] == []


def test_read_pages_respects_permitted_serials(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_MANUAL_CHUNKS)
    read = docsvc_rag_module.read_pages
    assert read("90001_manual_IT.pdf", [18], identity=RequestIdentity(permitted_serials=["91123"]))["results"] == []
    assert read("90001_manual_IT.pdf", [18], identity=RequestIdentity(permitted_serials=["90001"]))["results"]


def test_read_pages_caps_the_number_of_pages(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_MANUAL_CHUNKS)
    res = docsvc_rag_module.read_pages("90001_manual_IT.pdf", list(range(20, 30)))
    assert len(res["results"]) == docsvc_rag_module._MAX_PAGES_PER_CALL


# Two documents with one filename (issue #63): a DocumentService manual and an
# S3 object, for different machines, whose printed page numbers sit at
# different offsets from the PDF pages.
_SAME_NAME = "Manuale.pdf"


def _same_name_chunks():
    docsvc = {**_manual_meta("dsvc-1", 0, serial="90001", filename=_SAME_NAME), "source": "Sharepoint"}
    s3 = {**_manual_meta("s3-abc", 0, serial="90002", filename=_SAME_NAME), "source": "S3"}
    chunks = []
    for pdf_page in range(1, 13):
        # DocumentService: printed = pdf - 2. S3: printed = pdf - 4.
        chunks.append(
            (f"dsvc-1::v1::p{pdf_page}::c0", f"manuale 90001 pagina\n\n{pdf_page - 2}\n", {**docsvc, "page": pdf_page})
        )
        chunks.append(
            (f"s3-abc::v1::p{pdf_page}::c0", f"manuale 90002 pagina\n\n{pdf_page - 4}\n", {**s3, "page": pdf_page})
        )
    return chunks


def test_read_pages_by_document_id_never_mixes_in_a_same_name_document(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_same_name_chunks())
    res = docsvc_rag_module.read_pages(document_id="s3-abc", pages=[5, 6])
    assert [(r["document_id"], r["page"]) for r in res["results"]] == [("s3-abc", 5), ("s3-abc", 6)]
    assert all("90002" in r["text"] for r in res["results"])


def test_read_pages_printed_map_is_built_per_document_id(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_same_name_chunks())
    read = docsvc_rag_module.read_pages
    dsvc = read(document_id="dsvc-1", pages=[3], printed=True)["results"]
    s3 = read(document_id="s3-abc", pages=[3], printed=True)["results"]
    assert [(r["document_id"], r["page"], r["printed_page"]) for r in dsvc] == [("dsvc-1", 5, 3)]
    assert [(r["document_id"], r["page"], r["printed_page"]) for r in s3] == [("s3-abc", 7, 3)]
    assert {key[0] for key in docsvc_rag_module._printed_maps} == {"dsvc-1", "s3-abc"}


def test_read_pages_by_an_ambiguous_filename_reads_nothing_and_lists_the_candidates(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_same_name_chunks())
    res = docsvc_rag_module.read_pages(_SAME_NAME, [5])
    assert res["results"] == []
    assert "document_id" in res["note"]
    assert {(c["document_id"], c["repository"], c["serial"]) for c in res["candidates"]} == {
        ("dsvc-1", "Sharepoint", "90001"),
        ("s3-abc", "S3", "90002"),
    }


def test_read_pages_by_filename_counts_only_the_documents_the_caller_may_see(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_same_name_chunks())
    res = docsvc_rag_module.read_pages(_SAME_NAME, [5], identity=RequestIdentity(permitted_serials=["90002"]))
    assert "candidates" not in res
    assert [(r["document_id"], r["page"]) for r in res["results"]] == [("s3-abc", 5)]


def test_read_pages_document_id_wins_over_filename(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_same_name_chunks())
    res = docsvc_rag_module.read_pages(_SAME_NAME, [5], document_id="dsvc-1")
    assert [r["document_id"] for r in res["results"]] == ["dsvc-1"]


def test_read_pages_of_a_document_id_the_caller_may_not_see_reads_as_absent(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_same_name_chunks())
    read = docsvc_rag_module.read_pages
    hidden = read(document_id="dsvc-1", pages=[5], identity=RequestIdentity(permitted_serials=["90002"]))
    assert hidden["results"] == []
    assert "dsvc-1" in hidden["note"]
    assert read(document_id="dsvc-1", pages=[5], printed=True, identity=RequestIdentity(permitted_serials=["90002"]))[
        "results"
    ] == []


def test_read_pages_needs_a_document(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_same_name_chunks())
    assert "document_id" in docsvc_rag_module.read_pages(pages=[5])["error"]
    assert "pages" in docsvc_rag_module.read_pages(document_id="dsvc-1")["error"]


def test_read_pages_takes_document_id_through_dispatch(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_same_name_chunks())
    dispatch = docsvc_rag_module.make_dispatch(RequestIdentity(permitted_serials=["90001", "90002"]))
    out = json.loads(dispatch("read_pages", {"document_id": "s3-abc", "pages": [5]}))
    assert [r["document_id"] for r in out["results"]] == ["s3-abc"]


def test_read_pages_schema_offers_document_id_with_filename_as_fallback():
    from sme_chatbot.tools.docsvc_rag import TOOL_DEFINITIONS

    schema = next(t for t in TOOL_DEFINITIONS if t["function"]["name"] == "read_pages")["function"]["parameters"]
    assert schema["required"] == ["pages"]
    assert {"document_id", "filename"} <= schema["properties"].keys()


# ---------------------------------------------------------------------------
# Machine scoping (plan WP2a)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Quanto pesa la chiuditrice 90001?", ["90001"]),
        ("Sulla 90001 la capsula è troppo avvitata.", ["90001"]),
        ("What is the minimum sterile air pressure for machine 90001?", ["90001"]),
        ("interventi all'intervallo di 20000 ore sulla 90001", ["90001"]),
        ("produzione di 9000 bph", []),
        ("valore 90001,5 misurato", []),
        ("Qual è la coppia di serraggio di una vite M12?", []),
        # The library's other shapes: M/A + 4-7 digits, and 3 digits + a letter a-e.
        ("Qual è la potenza elettrica totale installata sulla 123B?", ["123B"]),
        ("Quanto pesa la macchina ACME BETA con matricola 123B?", ["123B"]),
        ("Qual è il livello di pressione sonora in dB(A) della M0012345?", ["M0012345"]),
        ("Confronta la M01234 con la A1234", ["M01234", "A1234"]),
        ("la 123b o la 123B?", ["123b"]),
        ("macchina 90001 e 123B", ["90001", "123B"]),
        # ...and what must not become a candidate.
        ("alimentazione 400V trifase, 120h di lavoro", []),
        ("codice PN1234 e B1234", []),
        ("vite M12 e M8, 5000 ore", []),
        ("riferimento M05532x", []),
        ("pag.115 del capitolo 11", []),
    ],
)
def test_detect_serials(docsvc_rag_module, text, expected):
    assert docsvc_rag_module.detect_serials(text) == expected


def test_resolve_serial_only_accepts_serials_the_library_knows(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_MANUAL_CHUNKS)
    assert docsvc_rag_module.resolve_serial("la 90001 e la 99999") == "90001"
    assert docsvc_rag_module.resolve_serial("nessuna macchina") is None
    history = [{"role": "user", "content": "parliamo della 90001"}, {"role": "assistant", "content": "ok 12345"}]
    assert docsvc_rag_module.resolve_serial("e il peso?", history) == "90001"


def test_a_stray_number_does_not_unbind_the_machine_of_an_earlier_turn(docsvc_rag_module, monkeypatch):
    """Quantities and part codes match the serial regex: "e dopo 10000 cicli?" must keep 91123."""
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_serial_chunks("91123", "m04242"))
    history = [{"role": "user", "content": "la 91123 quanto pesa?"}, {"role": "assistant", "content": "1200 kg"}]
    resolve = docsvc_rag_module.resolve_serial
    scope = ["91123"]
    for noise in ("e dopo 10000 cicli?", "a 36000 bottiglie/ora", "il codice ricambio 45123", "fusibile da 100A"):
        assert resolve(noise, history, permitted_serials=scope) == "91123", noise
    assert resolve("e la potenza?", history, permitted_serials=scope) == "91123"
    assert resolve("e dopo 10000 cicli?", history, permitted_serials=scope) == "91123"  # still, a turn later


def test_an_out_of_scope_machine_is_reported_without_a_library_lookup(docsvc_rag_module, monkeypatch):
    """"e la M04242?" after "la 91123 quanto pesa?": 91123 stays bound, and the caller is told the
    message named M04242 — whether or not the library has it (no lookup, nothing to probe)."""
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_serial_chunks("91123", "m04242"))
    monkeypatch.setattr(docsvc_rag_module, "_is_known_serial", lambda s: pytest.fail("looked up " + s))
    out = docsvc_rag_module.out_of_scope_serials
    assert out("e la M04242?", ["91123"]) == ["M04242"]
    assert out("e la M09999?", ["91123"]) == ["M09999"]
    assert out("e la M04242?", ["91123", "m04242"]) == []
    assert out("e la 91123?", ["91123"]) == []
    assert out("e la M04242?", None) == []


def test_resolve_serial_with_a_scope_ignores_an_out_of_scope_serial(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_serial_chunks("91123", "m04242"))
    resolve = docsvc_rag_module.resolve_serial
    assert resolve("e la M04242?", None, permitted_serials=["91123"]) is None
    assert resolve("e la M04242?", None, permitted_serials=["91123", "M04242"]) == "M04242"


def test_default_serial_fills_only_a_missing_serial(docsvc_rag_module, monkeypatch):
    calls = []
    monkeypatch.setitem(
        docsvc_rag_module._HANDLERS, "search_documents", lambda identity=None, **kw: calls.append(kw) or {"results": []}
    )
    dispatch = docsvc_rag_module.make_dispatch(default_serial="90001")
    dispatch("search_documents", {"query": "peso"})
    dispatch("search_documents", {"query": "peso", "serial": "91400"})
    assert [c["serial"] for c in calls] == ["90001", "91400"]


def _serial_chunks(*serials):
    """One page per serial, tagged the way the ingestion stores it: lowercase."""
    return [
        (f"{s}::v1::p1::c0", f"manuale {s}", _manual_meta(s, 1, serial=s, filename=f"{s.upper()}_manual_it.pdf"))
        for s in serials
    ]


def _dispatch_recording_the_where(docsvc_rag_module, monkeypatch, args, identity=None):
    """Dispatch one search_documents call with a stubbed library; return (result, where filters used)."""
    wheres = []

    def fake_search(query, n_results, identity, category, serial, customer, language):
        where = docsvc_rag_module.build_where(
            identity, category=category, serial=serial, customer=customer, language=language
        )
        wheres.append(where)
        return [("id-1", "text", {"document_id": "doc-1"}, 0.1)]

    monkeypatch.setattr(docsvc_rag_module, "_ensure_loaded", lambda: None)
    monkeypatch.setattr(docsvc_rag_module, "_known_customers", list)
    monkeypatch.setattr(docsvc_rag_module, "_search", fake_search)
    return json.loads(docsvc_rag_module.make_dispatch(identity)("search_documents", args)), wheres


def test_a_serial_sent_as_a_number_searches_like_the_same_text(docsvc_rag_module, monkeypatch):
    """The model sometimes sends ``"serial": 90001`` although the schema says string."""
    result, wheres = _dispatch_recording_the_where(docsvc_rag_module, monkeypatch, {"query": "q", "serial": 90001})
    assert "error" not in result
    assert wheres == [{"serial": "90001"}]


def test_a_numeric_serial_outside_the_scope_still_matches_nothing(docsvc_rag_module, monkeypatch):
    identity = RequestIdentity(permitted_serials=["90001"])
    result, wheres = _dispatch_recording_the_where(
        docsvc_rag_module, monkeypatch, {"query": "q", "serial": 90002}, identity
    )
    assert "error" not in result
    assert wheres == [{"serial": {"$in": ["__none__"]}}]


def test_other_text_arguments_sent_as_numbers_are_accepted_too(docsvc_rag_module, monkeypatch):
    result, wheres = _dispatch_recording_the_where(
        docsvc_rag_module, monkeypatch, {"query": 90001, "customer": 1234, "n_results": 3}
    )
    assert "error" not in result
    assert wheres == [{"customer": "1234"}]


def test_resolve_serial_finds_alphanumeric_serials_stored_in_lowercase(docsvc_rag_module, monkeypatch):
    """Serials like "123B" and "M0012345" were invisible to the 5-digit-only detector, so no
    machine was bound and the prompt told the model to ask which machine it was."""
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_serial_chunks("123b", "m0012345", "90001"))

    assert docsvc_rag_module.resolve_serial("Quanto pesa la macchina con matricola 123B?") == "123B"
    assert docsvc_rag_module.resolve_serial("Qual è il livello sonoro della M0012345?") == "M0012345"
    assert docsvc_rag_module.resolve_serial("e il peso?", [{"role": "user", "content": "parliamo della 123B"}]) == "123B"


def test_resolve_serial_drops_alphanumeric_candidates_the_library_does_not_know(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_serial_chunks("123b"))

    assert docsvc_rag_module.resolve_serial("la M99999 o la 604A?") is None
    assert docsvc_rag_module.resolve_serial("la 123B e la M99999") == "123B"


def test_resolve_serial_ignores_serials_outside_the_scope_without_asking_the_library(
    docsvc_rag_module, monkeypatch
):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_serial_chunks("123b", "m0012345"))
    looked_up = []
    known = docsvc_rag_module._is_known_serial
    monkeypatch.setattr(docsvc_rag_module, "_is_known_serial", lambda s: looked_up.append(s) or known(s))

    resolve = docsvc_rag_module.resolve_serial
    assert resolve("Qual è il livello sonoro della M0012345?", permitted_serials=["123b"]) is None
    assert looked_up == []
    assert resolve("confronta la 123B con la M0012345", permitted_serials=["123B"]) == "123B"
    assert resolve("la 123B", permitted_serials=[]) is None
    assert resolve("la 123B", permitted_serials=None) == "123B"


def test_two_known_serials_in_one_message_are_still_ambiguous(docsvc_rag_module, monkeypatch):
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=_serial_chunks("123b", "m0012345"))

    assert docsvc_rag_module.resolve_serial("confronta la 123B con la M0012345") is None


def test_resolve_serial_looks_up_a_bounded_number_of_candidates(docsvc_rag_module, monkeypatch):
    """Each candidate is a Chroma query, so a message full of part codes cannot trigger unbounded lookups."""
    looked_up: list[str] = []
    monkeypatch.setattr(docsvc_rag_module, "_is_known_serial", lambda s: looked_up.append(s) or False)
    message = " ".join(f"M{10000 + n}" for n in range(20))

    assert docsvc_rag_module.resolve_serial(message) is None
    assert len(looked_up) == docsvc_rag_module._MAX_SERIAL_LOOKUPS



# ---------------------------------------------------------------------------
# Loading: lock, no model load without a collection, startup warm-up
# ---------------------------------------------------------------------------


@pytest.fixture()
def counted_model_loads(monkeypatch):
    """Replace ``SentenceTransformer`` with a slow fake that counts its loads."""
    import sentence_transformers

    loads: list[str] = []

    class _CountingModel(_FakeModel):
        def __init__(self, name):
            loads.append(name)
            time.sleep(0.2)  # wide window for a second thread to race in

    monkeypatch.setattr(sentence_transformers, "SentenceTransformer", _CountingModel)
    return loads


def test_missing_collection_never_loads_the_model(docsvc_rag_module, counted_model_loads):
    """It used to load the model on every call, since ``_collection`` stayed ``None``."""
    import chromadb

    docsvc_rag_module.CHROMA_DIR.mkdir(parents=True, exist_ok=True)
    chromadb.PersistentClient(path=str(docsvc_rag_module.CHROMA_DIR))  # no collection created

    for _ in range(3):
        assert "error" in docsvc_rag_module.search_documents("query")
    assert counted_model_loads == []


def test_concurrent_first_calls_load_the_model_once(docsvc_rag_module, counted_model_loads):
    _seed_collection(docsvc_rag_module.CHROMA_DIR, _CHUNKS)

    with ThreadPoolExecutor(max_workers=4) as pool:
        errors = list(pool.map(lambda _: docsvc_rag_module._ensure_loaded(), range(4)))

    assert errors == [None] * 4
    assert counted_model_loads == [docsvc_rag_module.EMBEDDING_MODEL]


def test_warm_up_loads_the_store_and_reads_its_files(docsvc_rag_module, counted_model_loads, monkeypatch):
    _seed_collection(docsvc_rag_module.CHROMA_DIR, _CHUNKS)
    read: list = []
    monkeypatch.setattr(docsvc_rag_module, "_read_file", lambda path: read.append(path) or path.stat().st_size)

    docsvc_rag_module.warm_up(read_files=True)

    assert docsvc_rag_module._collection is not None
    assert counted_model_loads == [docsvc_rag_module.EMBEDDING_MODEL]
    assert any(p.name == "chroma.sqlite3" for p in read)


def test_warm_up_without_a_store_only_logs(docsvc_rag_module, counted_model_loads, caplog):
    docsvc_rag_module.warm_up(read_files=True)

    assert docsvc_rag_module._collection is None
    assert "not loaded" in caplog.text


def test_read_file_reads_the_whole_file(docsvc_rag_module, tmp_path):
    path = tmp_path / "blob.bin"
    path.write_bytes(b"x" * 1000)

    assert docsvc_rag_module._read_file(path, chunk_size=64) == 1000


def test_concurrent_first_lexical_lookups_build_one_index(docsvc_rag_module, monkeypatch, caplog):
    """Two searches of one round can both reach ``_get_lexical`` first (review on #17)."""
    from sme_chatbot.tools import lexical_index

    built: list[str] = []

    class _SlowMissingIndex:
        def __init__(self, path):
            built.append(path)
            time.sleep(0.1)  # wide window for a second thread to race in

        def exists(self):
            return False

    monkeypatch.setattr(lexical_index, "LexicalIndex", _SlowMissingIndex)
    monkeypatch.setattr(docsvc_rag_module.config, "RETRIEVAL_MODE", "hybrid")
    monkeypatch.setattr(docsvc_rag_module, "_lexical", None)

    with ThreadPoolExecutor(max_workers=4) as pool:
        found = list(pool.map(lambda _: docsvc_rag_module._get_lexical(), range(4)))

    assert found == [None] * 4
    assert len(built) == 1
    assert caplog.text.count("not found; search_documents is dense-only") == 1


# --- Optional reranker (RERANKER_MODEL) --------------------------------------


class _FakeReranker:
    """Scores a (query, text) pair by the text's position in ``best_first``."""

    def __init__(self, best_first):
        self.best_first = best_first
        self.pairs: list = []

    def predict(self, pairs, **_):
        self.pairs.append(pairs)
        return np.array([-self.best_first.index(text) for _, text in pairs], dtype=float)


def _hits(*names):
    return [(name, name, {}, None) for name in names]


def _enable_reranker(module, monkeypatch, reranker):
    monkeypatch.setattr(module.config, "RERANKER_MODEL", "some/reranker")
    monkeypatch.setattr(module, "_reranker", reranker)


def test_reranking_is_off_by_default(docsvc_rag_module, monkeypatch):
    monkeypatch.setattr(docsvc_rag_module, "_open_reranker", lambda: pytest.fail("the reranker was loaded"))
    hits = _hits("a", "b", "c")

    assert docsvc_rag_module.config.RERANKER_MODEL == ""
    assert docsvc_rag_module._rerank("q", hits) == hits


def test_rerank_blends_both_orders(docsvc_rag_module, monkeypatch):
    _enable_reranker(docsvc_rag_module, monkeypatch, _FakeReranker(["d", "b", "a", "c"]))

    ranked = docsvc_rag_module._rerank("q", _hits("a", "b", "c", "d"))

    # a: 1/61 + 1/63, b: 1/62 + 1/62, d: 1/64 + 1/61, c: 1/63 + 1/64. The retrievers alone
    # give a, b, c, d and the reranker alone d, b, a, c.
    assert [h[0] for h in ranked] == ["a", "b", "d", "c"]


def test_rerank_ties_keep_the_retrievers_order(docsvc_rag_module, monkeypatch):
    _enable_reranker(docsvc_rag_module, monkeypatch, _FakeReranker(["b", "a"]))
    assert [h[0] for h in docsvc_rag_module._rerank("q", _hits("a", "b"))] == ["a", "b"]


def test_a_failing_reranker_keeps_the_retrievers_order(docsvc_rag_module, monkeypatch, caplog):
    class _Broken:
        def predict(self, pairs, **_):
            raise RuntimeError("out of memory")

    _enable_reranker(docsvc_rag_module, monkeypatch, _Broken())
    hits = _hits("a", "b")

    assert docsvc_rag_module._rerank("q", hits) == hits
    assert "Reranking failed" in caplog.text


def test_a_reranker_that_cannot_load_is_tried_once(docsvc_rag_module, monkeypatch, caplog):
    import sentence_transformers

    _fake_model_config(monkeypatch)
    loads = []

    def _missing(name, **_):
        loads.append(name)
        raise OSError("no such model")

    monkeypatch.setattr(sentence_transformers, "CrossEncoder", _missing)
    monkeypatch.setattr(docsvc_rag_module.config, "RERANKER_MODEL", "some/reranker")
    hits = _hits("a", "b")

    assert docsvc_rag_module._get_reranker(wait=True) is None
    assert docsvc_rag_module._rerank("q", hits) == hits
    assert loads == ["some/reranker"]
    assert docsvc_rag_module.reranker_status() == "failed"
    assert "could not be loaded" in caplog.text


def _fake_model_config(monkeypatch, architecture="XLMRobertaForSequenceClassification", num_labels=1):
    import transformers

    model_config = SimpleNamespace(architectures=[architecture], num_labels=num_labels)
    monkeypatch.setattr(transformers.AutoConfig, "from_pretrained", lambda name: model_config)


@pytest.mark.parametrize(
    ("architecture", "num_labels"), [("BertModel", 1), ("BertForSequenceClassification", 3)]
)
def test_a_model_that_is_not_a_reranker_is_refused(docsvc_rag_module, monkeypatch, caplog, architecture, num_labels):
    """An embedding model loads as a CrossEncoder too, and scores at random."""
    import sentence_transformers

    _fake_model_config(monkeypatch, architecture, num_labels)
    monkeypatch.setattr(sentence_transformers, "CrossEncoder", lambda *a, **k: pytest.fail("weights were loaded"))
    monkeypatch.setattr(docsvc_rag_module.config, "RERANKER_MODEL", "some/model")

    assert docsvc_rag_module._get_reranker(wait=True) is None
    assert "not a reranker" in caplog.text


def test_a_real_reranker_config_is_accepted(docsvc_rag_module, monkeypatch):
    import sentence_transformers

    _fake_model_config(monkeypatch)
    monkeypatch.setattr(sentence_transformers, "CrossEncoder", lambda *a, **k: "loaded")
    monkeypatch.setattr(docsvc_rag_module.config, "RERANKER_MODEL", "some/reranker")

    assert docsvc_rag_module._get_reranker(wait=True) == "loaded"
    assert docsvc_rag_module.reranker_status() == "ready"


def test_several_scores_per_pair_keep_the_retrievers_order(docsvc_rag_module, monkeypatch, caplog):
    class _MultiLabel:
        def predict(self, pairs, **_):
            return np.zeros((len(pairs), 3))

    _enable_reranker(docsvc_rag_module, monkeypatch, _MultiLabel())
    hits = _hits("a", "b")

    assert docsvc_rag_module._rerank("q", hits) == hits
    assert "Reranking failed" in caplog.text


def test_searches_do_not_wait_for_the_reranker_to_load(docsvc_rag_module, monkeypatch):
    release = threading.Event()
    opened = []

    def _slow_open():
        opened.append(1)
        assert release.wait(10)
        return _FakeReranker(["d", "b", "a", "c"])

    monkeypatch.setattr(docsvc_rag_module.config, "RERANKER_MODEL", "some/reranker")
    monkeypatch.setattr(docsvc_rag_module, "_open_reranker", _slow_open)
    hits = _hits("a", "b", "c", "d")
    assert docsvc_rag_module.reranker_status() == "not_loaded"
    try:
        # Would hang here, until the timeout above, if a search waited for the load.
        assert docsvc_rag_module._rerank("q", hits) == hits
        assert docsvc_rag_module._rerank("q", hits) == hits
        assert docsvc_rag_module._reranker is None
    finally:
        release.set()

    assert docsvc_rag_module._get_reranker(wait=True) is not None
    assert opened == [1]
    assert [h[0] for h in docsvc_rag_module._rerank("q", hits)] == ["a", "b", "d", "c"]


def test_concurrent_first_reranks_load_one_model(docsvc_rag_module, monkeypatch):
    loads = []

    def _slow_open():
        loads.append(1)
        time.sleep(0.05)
        return _FakeReranker(["a", "b"])

    monkeypatch.setattr(docsvc_rag_module.config, "RERANKER_MODEL", "some/reranker")
    monkeypatch.setattr(docsvc_rag_module, "_open_reranker", _slow_open)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: docsvc_rag_module._get_reranker(wait=True), range(4)))

    assert loads == [1]


@pytest.mark.parametrize("hybrid", [True, False])
def test_search_reranks_every_permitted_candidate_before_cutting(docsvc_rag_module, monkeypatch, hybrid):
    """The reranker sees more than ``n_results`` hits, and only ones the identity permits."""
    secret = ("s::v1::p1::c0", "PRODUZIONE NOMINALE riservata", _manual_meta("s", 1, filename="secret.pdf"))
    chunks = _MANUAL_CHUNKS + [secret]
    _seed_and_patch(docsvc_rag_module, monkeypatch, chunks=chunks)
    if hybrid:
        _build_lexical(docsvc_rag_module, chunks)
    else:
        monkeypatch.setattr(docsvc_rag_module.config, "RETRIEVAL_MODE", "dense")
    reranker = _FakeReranker([text for _, text, _ in chunks])
    _enable_reranker(docsvc_rag_module, monkeypatch, reranker)

    res = docsvc_rag_module.search_documents(
        "produzione nominale", n_results=1, identity=RequestIdentity(permitted_document_ids=["m"])
    )

    assert len(res["results"]) == 1
    [pairs] = reranker.pairs
    assert {query for query, _ in pairs} == {"produzione nominale"}
    assert len(pairs) >= docsvc_rag_module._CANDIDATES
    assert secret[1] not in {text for _, text in pairs}


def test_warm_up_loads_the_reranker(docsvc_rag_module, counted_model_loads, monkeypatch):
    _seed_collection(docsvc_rag_module.CHROMA_DIR, _CHUNKS)
    monkeypatch.setattr(docsvc_rag_module.config, "RERANKER_MODEL", "some/reranker")
    monkeypatch.setattr(docsvc_rag_module, "_open_reranker", lambda: _FakeReranker([]))

    docsvc_rag_module.warm_up()

    assert docsvc_rag_module._reranker
