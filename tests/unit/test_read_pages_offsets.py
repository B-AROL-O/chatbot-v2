"""read_pages rebuilds pages from stored character offsets (#8).

Covers the join itself (any chunk layout), that today's fixed chunker gives the same
page text before and after, the backfill of offsets onto chunks stored without them,
and that refreshing a document's metadata never strips them. Chroma runs in memory.
"""

from __future__ import annotations

import random

import chromadb
import pytest

from sme_chatbot.index_params import CHUNK_OVERLAP, CHUNK_SIZE
from sme_chatbot.ingestion import pipeline
from sme_chatbot.ingestion.ingest_docsvc import _RESERVED_METADATA_KEYS, chunk_spans, chunk_text, page_chunks
from sme_chatbot.tools.docsvc_rag import _join_by_offsets, _join_chunks, _join_page

PAGE = "".join(f"riga {i:04d} della tabella, valore {i * 7 % 113}. " for i in range(120))


def _parts(text: str, spans: list[tuple[int, int]]) -> list[tuple[int, int, str]]:
    return [(start, end, text[start:end]) for start, end in spans]


# ---------------------------------------------------------------------------
# The join
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spans",
    [
        pytest.param([(0, 300), (300, 310), (310, 1000), (1000, len(PAGE))], id="variable-size-no-overlap"),
        pytest.param([(0, 900), (850, 1200), (1100, 2600), (2500, len(PAGE))], id="variable-overlaps"),
        pytest.param([(0, 1200), (100, 400), (1200, len(PAGE))], id="chunk-inside-another"),
        pytest.param([(0, len(PAGE))], id="one-chunk"),
    ],
)
def test_any_layout_of_chunks_rebuilds_the_exact_page(spans):
    parts = _parts(PAGE, spans)
    random.Random(8).shuffle(parts)  # Chroma's order is not the page's
    assert _join_by_offsets(parts) == PAGE


def test_a_missing_chunk_is_joined_with_a_newline_as_before():
    parts = _parts(PAGE, [(0, 500), (800, len(PAGE))])
    assert _join_by_offsets(parts) == PAGE[:500] + "\n" + PAGE[800:]


def test_offsets_that_do_not_match_the_text_are_refused():
    assert _join_by_offsets([(0, 10, "short")]) is None
    assert _join_by_offsets([(-5, 0, "")]) is None


# ---------------------------------------------------------------------------
# Today's chunker: the same page before and after
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("length", [1, CHUNK_SIZE - 1, CHUNK_SIZE, CHUNK_SIZE + 1, 2 * CHUNK_SIZE - CHUNK_OVERLAP, len(PAGE)])
def test_the_fixed_chunker_rejoins_the_same_by_offsets_and_by_overlap(length):
    text = PAGE[:length]
    chunks = page_chunks(text)
    assert [c for c, _ in chunks] == chunk_text(text)
    by_offsets = _join_by_offsets([(m["char_start"], m["char_end"], c) for c, m in chunks])
    assert by_offsets == _join_chunks(chunk_text(text)) == text


def test_read_pages_uses_offsets_only_when_every_chunk_of_the_page_has_them():
    chunks = chunk_text(PAGE)
    with_offsets = [(i, c, {"char_start": s, "char_end": e}) for i, (c, (s, e)) in enumerate(zip(chunks, chunk_spans(PAGE), strict=True))]
    assert _join_page(with_offsets) == PAGE

    mixed = [*with_offsets[:-1], (len(chunks) - 1, chunks[-1], {})]
    assert _join_page(mixed) == _join_chunks(chunks)

    broken = [(0, chunks[0], {"char_start": 0, "char_end": 5}), *with_offsets[1:]]
    assert _join_page(broken) == _join_chunks(chunks)  # falls back, never garbles


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------


def test_offsets_are_content_keys_that_a_refresh_never_strips():
    stored = {"document_id": "d", "customer": "acme", "page": 3, "chunk": 1, "char_start": 800, "char_end": 1800}
    assert pipeline.metadata_patch(stored, {"document_id": "d", "customer": "beta"}) == {"customer": "beta"}


def test_source_metadata_cannot_claim_the_offset_keys():
    assert {"char_start", "char_end"} <= _RESERVED_METADATA_KEYS


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------


def _legacy_chunks(document_id: str, page: int, text: str) -> list[tuple[str, str, dict]]:
    return [
        (f"{document_id}::v1::p{page}::c{i}", chunk, {"document_id": document_id, "version_id": "v1", "page": page, "chunk": i})
        for i, chunk in enumerate(chunk_text(text))
    ]


@pytest.fixture()
def store():
    collection = chromadb.EphemeralClient().get_or_create_collection(f"offsets_{random.randrange(10**9)}")
    rows = [
        *_legacy_chunks("a", 1, PAGE),
        *_legacy_chunks("a", 2, PAGE[:700]),
        *_legacy_chunks("b", 1, PAGE[1000:]),
    ]
    # A page that is not the fixed chunker's layout: its second chunk is missing.
    odd = _legacy_chunks("c", 1, PAGE)
    rows += [odd[0], *odd[2:]]
    # A chunk stored by the new ingestion: already has offsets.
    rows.append(("d::v1::p1::c0", PAGE[:50], {"document_id": "d", "version_id": "v1", "page": 1, "chunk": 0, "char_start": 0, "char_end": 50}))
    collection.add(
        ids=[r[0] for r in rows],
        documents=[r[1] for r in rows],
        metadatas=[r[2] for r in rows],
        embeddings=[[1.0, float(i)] for i in range(len(rows))],
    )
    return collection, len(odd) - 1


def _offsets(collection, document_id: str, page: int) -> list[tuple[int, int] | None]:
    got = collection.get(where={"$and": [{"document_id": document_id}, {"page": page}]}, include=["metadatas"])
    metas = sorted(got["metadatas"], key=lambda m: m["chunk"])
    return [(m["char_start"], m["char_end"]) if "char_start" in m else None for m in metas]


def test_the_backfill_stores_the_fixed_chunkers_offsets(store):
    collection, odd_chunks = store
    counts = pipeline.backfill_offsets(collection, batch_size=3)

    assert _offsets(collection, "a", 1) == chunk_spans(PAGE)
    assert _offsets(collection, "a", 2) == chunk_spans(PAGE[:700])
    assert _offsets(collection, "b", 1) == chunk_spans(PAGE[1000:])
    assert _offsets(collection, "c", 1) == [None] * odd_chunks  # left to the old join
    expected = len(chunk_spans(PAGE)) + len(chunk_spans(PAGE[:700])) + len(chunk_spans(PAGE[1000:]))
    assert counts == {"patched": expected, "current": 1, "skipped_pages": 1}

    again = pipeline.backfill_offsets(collection)
    assert again["patched"] == 0
    assert again["current"] == expected + 1


def test_a_dry_run_backfill_changes_nothing(store):
    collection, _ = store
    counts = pipeline.backfill_offsets(collection, dry_run=True)
    assert counts["patched"] > 0
    assert _offsets(collection, "a", 1) == [None] * len(chunk_spans(PAGE))


def test_backfilled_pages_read_the_same_as_before(store):
    collection, _ = store
    before = collection.get(include=["documents", "metadatas"])
    pipeline.backfill_offsets(collection)
    after = collection.get(include=["documents", "metadatas"])

    def pages(got):
        by_page: dict = {}
        for text, meta in zip(got["documents"], got["metadatas"], strict=True):
            by_page.setdefault((meta["document_id"], meta["page"]), []).append((meta["chunk"], text, meta))
        return {key: _join_page(parts) for key, parts in by_page.items()}

    assert pages(after) == pages(before)


@pytest.mark.parametrize(
    "chunks",
    [
        pytest.param([(0, "x" * CHUNK_SIZE), (2, "y")], id="index-gap"),
        pytest.param([(0, "x" * (CHUNK_SIZE - 1)), (1, "y")], id="short-chunk-before-the-last"),
        pytest.param([(0, "x" * CHUNK_SIZE), (1, "y" * 10)], id="overlap-mismatch"),
    ],
)
def test_pages_not_in_the_fixed_layout_get_no_offsets(chunks):
    assert pipeline.fixed_layout_offsets(chunks) is None


def test_read_pages_rebuilds_a_non_fixed_layout_that_the_old_join_would_garble():
    spans = [(0, 300), (300, 1300), (1250, len(PAGE))]  # variable sizes, one 50-char overlap
    parts = [(i, PAGE[s:e], {"char_start": s, "char_end": e}) for i, (s, e) in enumerate(spans)]
    assert _join_page(parts) == PAGE
    assert _join_chunks([t for _, t, _ in parts]) != PAGE


def test_the_cli_backfills_the_store_without_docsvc_credentials(tmp_path, monkeypatch, capsys):
    from sme_chatbot.ingestion import ingest_docsvc

    monkeypatch.setattr(ingest_docsvc.config, "CHROMA_DOCSVC_DIR", str(tmp_path))
    collection = chromadb.PersistentClient(path=str(tmp_path)).get_or_create_collection(ingest_docsvc.COLLECTION_NAME)
    rows = _legacy_chunks("a", 1, PAGE)
    collection.add(
        ids=[r[0] for r in rows],
        documents=[r[1] for r in rows],
        metadatas=[r[2] for r in rows],
        embeddings=[[1.0, float(i)] for i in range(len(rows))],
    )

    assert ingest_docsvc.main(["--backfill-offsets", "--dry-run"]) == 0
    assert "would patch" in capsys.readouterr().out
    assert _offsets(collection, "a", 1) == [None] * len(rows)

    assert ingest_docsvc.main(["--backfill-offsets"]) == 0
    assert _offsets(collection, "a", 1) == chunk_spans(PAGE)
    assert ingest_docsvc.main(["--backfill-offsets", "--prune"]) == 2
