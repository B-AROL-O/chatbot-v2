"""Unit tests for ``sme_chatbot.ingestion.ingest_s3`` (issue #49).

The per-object pipeline and the CLI run against a fake ``S3Source`` (an
in-memory bucket), a fake embedding model and a tmp-dir Chroma store: no
network. Business rules are referenced as BR-n from the issue.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import chromadb
import pymupdf
import pytest

from sme_chatbot import config, local_models
from sme_chatbot.clients.s3 import S3AccessError, S3Head, S3Object, S3ObjectChanged
from sme_chatbot.core.events import RequestIdentity
from sme_chatbot.ingestion import ingest_s3 as mod
from sme_chatbot.tools.access_filter import build_where
from sme_chatbot.tools.lexical_index import LexicalIndex

BUCKET = "docs"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
def make_pdf(text: str) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(20, 20, 570, 800), text * 40, fontsize=8)
    data = doc.tobytes()
    doc.close()
    return data


class _FakeVector:
    def tolist(self) -> list[float]:
        return [0.1] * 8


class _FakeEmbedder:
    def encode(self, texts, batch_size=32):
        return [_FakeVector() for _ in texts]


class FakeS3Source:
    """An in-memory bucket with the ``S3Source`` interface."""

    def __init__(self):
        self.objects: dict[str, dict] = {}
        self.downloads: list[str] = []
        self.heads: list[str] = []
        self.fail_listing = False
        self.replace_on_download: dict[str, bytes] = {}
        self.replace_on_head: dict[str, bytes] = {}
        self.download_caps: list[int | None] = []

    def put(self, key: str, data: bytes, metadata: dict | None = None, version_id: str | None = None) -> None:
        self.objects[key] = {
            "data": data,
            "etag": hashlib.md5(data).hexdigest(),
            "version_id": version_id,
            "metadata": metadata or {},
        }

    def iter_objects(self, prefix: str | None = None):
        if self.fail_listing:
            raise S3AccessError("cannot list bucket 'docs': AccessDenied")
        for key in sorted(self.objects):
            if key.startswith(prefix or ""):
                obj = self.objects[key]
                yield S3Object(key=key, etag=obj["etag"], size=len(obj["data"]))

    def head(self, key: str) -> S3Head:
        self.heads.append(key)
        if key in self.replace_on_head:
            self.put(key, self.replace_on_head.pop(key))
        if key not in self.objects:
            raise S3ObjectChanged(f"{key}: no longer exists")
        obj = self.objects[key]
        return S3Head(etag=obj["etag"], version_id=obj["version_id"], size=len(obj["data"]), metadata=obj["metadata"])

    def download(self, key: str, head: S3Head, dest: Path, *, max_bytes: int | None = None) -> Path:
        self.download_caps.append(max_bytes)
        if key in self.replace_on_download:
            self.put(key, self.replace_on_download.pop(key))
        if self.objects[key]["etag"] != head.etag:
            raise S3ObjectChanged(f"{key}: changed since it was listed (412)")
        self.downloads.append(key)
        Path(dest).write_bytes(self.objects[key]["data"])
        return Path(dest)


@pytest.fixture(autouse=True)
def _fake_embeddings(monkeypatch):
    monkeypatch.setattr(local_models, "_embedder", _FakeEmbedder())


@pytest.fixture
def collection(tmp_path):
    return chromadb.PersistentClient(path=str(tmp_path / "chroma")).get_or_create_collection("docsvc")


@pytest.fixture
def bucket():
    return FakeS3Source()


def options(prefix: str = "", **kw) -> mod.RunOptions:
    values = {
        "bucket": BUCKET,
        "prefix": prefix,
        "pattern": mod.compile_key_pattern("{category}/{serial}/{filename}"),
        "source_label": "S3",
        "max_bytes": 200 * 1024 * 1024,
    }
    values.update(kw)
    return mod.RunOptions(**values)


def chunks_of(collection, key: str) -> dict:
    return collection.get(where={"document_id": mod.document_id_for(BUCKET, key)}, include=["metadatas", "documents"])


# ---------------------------------------------------------------------------
# Key pattern and business keys (BR-5)
# ---------------------------------------------------------------------------
def test_pattern_takes_one_segment_per_placeholder_and_the_rest_for_the_last():
    pattern = mod.compile_key_pattern("{category}/{serial}/{filename}")
    assert pattern.fullmatch("manual/91123/sub/A.pdf").groupdict() == {
        "category": "manual",
        "serial": "91123",
        "filename": "sub/A.pdf",
    }
    assert pattern.fullmatch("A.pdf") is None


def test_pattern_literals_are_escaped():
    pattern = mod.compile_key_pattern("m.{serial}/{filename}")
    assert pattern.fullmatch("m.1/a.pdf")
    assert pattern.fullmatch("mx1/a.pdf") is None


@pytest.mark.parametrize("bad", ["no-placeholder", "{serial}/{serial}"])
def test_bad_patterns_are_refused(bad):
    with pytest.raises(ValueError):
        mod.compile_key_pattern(bad)


def test_empty_pattern_means_user_metadata_only():
    assert mod.compile_key_pattern("") is None
    assert mod.resolve_business_keys({}, "manual/1/a.pdf", None) == {}


def test_user_metadata_fills_keys_the_path_lacks_and_values_are_normalised():
    pattern = mod.compile_key_pattern("{category}/{serial}/{filename}")
    keys = mod.resolve_business_keys(
        {"serial": " M01691 ", "language": "IT", "customer": "ACME"}, "Manual/m01691/a.pdf", pattern
    )
    assert keys == {"serial": "m01691", "category": "manual", "customer": "acme", "language": "IT"}


def test_metadata_agreeing_with_the_path_in_another_case_is_not_a_conflict():
    pattern = mod.compile_key_pattern("{category}/{serial}/{filename}")
    keys = mod.resolve_business_keys({"serial": "M111", "category": "MANUAL"}, "manual/m111/a.pdf", pattern)
    assert keys == {"serial": "m111", "category": "manual"}


def test_metadata_disagreeing_with_the_path_is_a_conflict():
    # Someone who may only write to manual/m111/ must not label a file as m222's.
    pattern = mod.compile_key_pattern("{category}/{serial}/{filename}")
    with pytest.raises(mod.BusinessKeyConflict, match="serial: metadata 'm222', key 'm111'"):
        mod.resolve_business_keys({"serial": "m222"}, "manual/m111/a.pdf", pattern)


def test_key_outside_the_pattern_gets_no_business_keys():
    pattern = mod.compile_key_pattern("{category}/{serial}/{filename}")
    assert mod.resolve_business_keys({}, "loose.pdf", pattern) == {}


def test_extra_user_metadata_never_overwrites_reserved_keys():
    extra = mod._extra_metadata({"source": "fake", "s3_key": "x", "document_id": "y", "doc_type": "Manual"})
    assert extra == {"doc_type": "manual"}


# ---------------------------------------------------------------------------
# Identity (BR-2) and relative keys (BR-6)
# ---------------------------------------------------------------------------
def test_document_id_is_deterministic_and_prefixed():
    first = mod.document_id_for("docs", "a/b.pdf")
    assert first == mod.document_id_for("docs", "a/b.pdf")
    assert re.fullmatch(r"s3-[0-9a-f]{32}", first)
    assert first != mod.document_id_for("other", "a/b.pdf")


@pytest.mark.parametrize(
    ("key", "prefix", "expected"),
    [("manuals/a/b.pdf", "manuals/", "a/b.pdf"), ("manuals/a.pdf", "manuals", "a.pdf"), ("x.pdf", "", "x.pdf")],
)
def test_relative_key(key, prefix, expected):
    assert mod.relative_key(key, prefix) == expected


# ---------------------------------------------------------------------------
# Per-object pipeline (BR-1, BR-3, BR-4, BR-6, BR-11)
# ---------------------------------------------------------------------------
def _run(bucket, collection, prefix="", lexical=None, **kw):
    opts = options(prefix, **kw)
    return [
        mod.process_object(obj, source=bucket, collection=collection, options=opts, lexical=lexical)
        for obj in bucket.iter_objects(prefix)
    ]


def test_ingests_with_path_keys_and_s3_metadata(bucket, collection):
    bucket.put("manual/91123/A.pdf", make_pdf("alpha "))
    assert _run(bucket, collection) == ["added"]

    got = chunks_of(collection, "manual/91123/A.pdf")
    assert len(got["ids"]) >= 1
    meta = got["metadatas"][0]
    assert meta["source"] == "S3"
    assert meta["filename"] == "manual/91123/A.pdf"
    assert meta["s3_bucket"] == BUCKET
    assert meta["s3_key"] == "manual/91123/A.pdf"
    assert meta["serial"] == "91123"
    assert meta["category"] == "manual"
    assert meta["version_id"] == bucket.objects["manual/91123/A.pdf"]["etag"]
    assert meta["version_number"] == 1
    assert {"page", "chunk"} <= meta.keys()
    for text, chunk_meta in zip(got["documents"], got["metadatas"], strict=True):
        assert chunk_meta["char_end"] - chunk_meta["char_start"] == len(text)  # offsets, #8


def test_second_run_skips_without_downloading(bucket, collection):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    _run(bucket, collection)
    bucket.downloads.clear()
    assert _run(bucket, collection) == ["skipped"]
    assert bucket.downloads == []


def test_changed_object_replaces_its_chunks_everywhere(bucket, collection, tmp_path):
    lexical = LexicalIndex(tmp_path / "fts.sqlite3")
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    _run(bucket, collection, lexical=lexical)
    old_ids = set(chunks_of(collection, "manual/1/A.pdf")["ids"])

    bucket.put("manual/1/A.pdf", make_pdf("omega "))
    assert _run(bucket, collection, lexical=lexical) == ["updated"]

    got = chunks_of(collection, "manual/1/A.pdf")
    assert not old_ids & set(got["ids"])
    assert all("omega" in text for text in got["documents"])
    assert {m["version_id"] for m in got["metadatas"]} == {bucket.objects["manual/1/A.pdf"]["etag"]}
    assert lexical.count() == len(got["ids"])
    assert lexical.search("omega") and not lexical.search("alpha")
    lexical.close()


def test_new_user_metadata_on_the_same_content_is_picked_up(bucket, collection):
    """On an unversioned bucket the version is the ETag, which only the content changes."""
    data = make_pdf("alpha ")
    bucket.put("A.pdf", data, {"serial": "aaa1", "customer": "acme"})
    assert _run(bucket, collection, pattern=None) == ["added"]
    bucket.put("A.pdf", data, {"serial": "bbb2"})

    assert _run(bucket, collection, pattern=None, dry_run=True) == ["skipped"]
    assert {m["serial"] for m in chunks_of(collection, "A.pdf")["metadatas"]} == {"aaa1"}

    assert _run(bucket, collection, pattern=None) == ["refreshed"]
    metas = chunks_of(collection, "A.pdf")["metadatas"]
    assert metas
    assert {m["serial"] for m in metas} == {"bbb2"}
    assert not any("customer" in m for m in metas)
    assert bucket.downloads == ["A.pdf"], "metadata only: no second download"
    assert _run(bucket, collection, pattern=None) == ["skipped"]


def test_versioned_bucket_uses_the_version_id(bucket, collection):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "), version_id="ver-7")
    _run(bucket, collection)
    assert chunks_of(collection, "manual/1/A.pdf")["metadatas"][0]["version_id"] == "ver-7"


@pytest.mark.parametrize(
    ("key", "data"),
    [("manual/1/sheet.xlsx", b"x"), ("manual/1/noext", b"x"), ("manual/1/empty.pdf", b"")],
)
def test_unsupported_or_empty_objects_are_skipped_without_a_request(bucket, collection, key, data):
    bucket.put(key, data)
    assert _run(bucket, collection) == ["skipped"]
    assert bucket.heads == []


def test_extension_is_matched_case_insensitively(bucket, collection):
    bucket.put("manual/1/A.PDF", make_pdf("alpha "))
    assert _run(bucket, collection) == ["added"]


def test_objects_over_the_size_cap_are_skipped(bucket, collection):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    assert _run(bucket, collection, max_bytes=10) == ["skipped"]
    assert bucket.heads == []


def test_object_with_metadata_contradicting_its_folder_is_skipped(bucket, collection, caplog):
    bucket.put("manual/m111/A.pdf", make_pdf("alpha "), metadata={"serial": "m222"})
    with caplog.at_level("WARNING"):
        assert _run(bucket, collection) == ["skipped"]
    assert collection.count() == 0
    assert bucket.downloads == []
    assert "user metadata and key disagree" in caplog.text


def test_object_grown_past_the_cap_after_listing_is_skipped_before_download(bucket, collection):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    small = len(bucket.objects["manual/1/A.pdf"]["data"])
    bucket.replace_on_head["manual/1/A.pdf"] = b"x" * (small * 4)
    assert _run(bucket, collection, max_bytes=small * 2) == ["skipped"]
    assert bucket.downloads == []
    assert collection.count() == 0


def test_download_is_capped_at_s3_max_object_mb(bucket, collection):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    _run(bucket, collection, max_bytes=50 * 1024 * 1024)
    assert bucket.download_caps == [50 * 1024 * 1024]


def test_object_replaced_during_the_run_is_skipped(bucket, collection):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    bucket.replace_on_download["manual/1/A.pdf"] = make_pdf("omega ")
    assert _run(bucket, collection) == ["skipped"]
    assert collection.count() == 0


def test_dry_run_writes_nothing(bucket, collection):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    assert _run(bucket, collection, dry_run=True) == ["skipped"]
    assert collection.count() == 0
    assert bucket.downloads == []


def test_pdf_without_text_is_skipped(bucket, collection):
    doc = pymupdf.open()
    doc.new_page()
    bucket.put("manual/1/blank.pdf", doc.tobytes())
    doc.close()
    assert _run(bucket, collection) == ["skipped"]


# ---------------------------------------------------------------------------
# Access (BR-7): S3 chunks go through the unchanged build_where
# ---------------------------------------------------------------------------
def _visible(collection, identity: RequestIdentity) -> set[str]:
    where = build_where(identity)
    got = collection.get(where=where, include=["metadatas"]) if where else collection.get(include=["metadatas"])
    return {m["filename"] for m in got["metadatas"]}


def test_serial_restriction_applies_to_s3_documents(bucket, collection):
    bucket.put("manual/91123/A.pdf", make_pdf("alpha "))
    bucket.put("manual/91200/B.pdf", make_pdf("beta "))
    bucket.put("loose.pdf", make_pdf("gamma "))
    _run(bucket, collection)

    assert _visible(collection, RequestIdentity()) == {"manual/91123/A.pdf", "manual/91200/B.pdf", "loose.pdf"}
    assert _visible(collection, RequestIdentity(permitted_serials=["91200"])) == {"manual/91200/B.pdf"}


def test_document_id_restriction_excludes_unlisted_s3_documents(bucket, collection):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    bucket.put("manual/2/B.pdf", make_pdf("beta "))
    _run(bucket, collection)
    allowed = mod.document_id_for(BUCKET, "manual/2/B.pdf")
    assert _visible(collection, RequestIdentity(permitted_document_ids=["some-docsvc-uuid", allowed])) == {
        "manual/2/B.pdf"
    }


# ---------------------------------------------------------------------------
# CLI (BR-8, BR-10)
# ---------------------------------------------------------------------------
@pytest.fixture
def cli(monkeypatch, tmp_path, bucket):
    monkeypatch.setattr(config, "S3_ENDPOINT_URL", "https://s3.example.com")
    monkeypatch.setattr(config, "S3_BUCKET", BUCKET)
    monkeypatch.setattr(config, "S3_PREFIX", "")
    monkeypatch.setattr(config, "S3_ACCESS_KEY_ID", "key")
    monkeypatch.setattr(config, "S3_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setattr(config, "CHROMA_DOCSVC_DIR", str(tmp_path / "store"))
    monkeypatch.setattr(config, "LEXICAL_INDEX_PATH", str(tmp_path / "store" / "lexical_fts.sqlite3"))
    monkeypatch.setattr(mod, "S3Source", lambda settings: bucket)

    def collection():
        return chromadb.PersistentClient(path=str(tmp_path / "store")).get_or_create_collection(mod.COLLECTION_NAME)

    return collection


def _docsvc_chunk(collection) -> None:
    collection.add(
        ids=["11111111::v1::p1::c0"],
        embeddings=[[0.1] * 8],
        documents=["docsvc text"],
        metadatas=[{"document_id": "11111111", "version_id": "v1", "source": "Sharepoint", "filename": "d.pdf"}],
    )


def test_missing_settings_exit_2_before_opening_the_store(monkeypatch, tmp_path, capsys, cli):
    monkeypatch.setattr(config, "S3_SECRET_ACCESS_KEY", "")
    assert mod.main([]) == 2
    assert "S3_SECRET_ACCESS_KEY" in capsys.readouterr().err
    assert not (tmp_path / "store").exists()


def test_a_missing_model_stops_the_run_before_any_download(cli, bucket, monkeypatch, tmp_path, capsys):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    monkeypatch.setattr(local_models, "_embedder", None)
    monkeypatch.setattr(config, "EMBEDDING_MODEL_DIR", str(tmp_path / "no_model"))
    assert mod.main([]) == 2
    assert "Run sme-fetch-model" in capsys.readouterr().err
    assert bucket.downloads == []
    assert mod.main(["--dry-run"]) == 0  # needs no model


def test_prune_with_limit_is_refused(cli, capsys):
    assert mod.main(["--prune", "--limit", "1"]) == 2
    assert "complete listing" in capsys.readouterr().err


def test_run_counts_and_failure_does_not_abort(cli, bucket, monkeypatch):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    bucket.put("manual/2/B.pdf", b"not a pdf at all")
    assert mod.main([]) == 0
    assert len(chunks_of(cli(), "manual/1/A.pdf")["ids"]) > 0


def test_limit_caps_processed_objects(cli, bucket):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    bucket.put("manual/2/B.pdf", make_pdf("beta "))
    assert mod.main(["--limit", "1"]) == 0
    assert bucket.downloads == ["manual/1/A.pdf"]


def test_lexical_index_is_kept_in_step_when_present(cli, bucket, tmp_path):
    LexicalIndex(tmp_path / "store" / "lexical_fts.sqlite3")._connect()
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    assert mod.main([]) == 0
    lexical = LexicalIndex(tmp_path / "store" / "lexical_fts.sqlite3")
    assert lexical.count() == len(chunks_of(cli(), "manual/1/A.pdf")["ids"])
    lexical.close()


def test_prune_removes_only_vanished_s3_documents_under_the_prefix(cli, bucket):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    bucket.put("manual/2/B.pdf", make_pdf("beta "))
    bucket.put("other/3/C.pdf", make_pdf("gamma "))
    assert mod.main([]) == 0
    _docsvc_chunk(cli())

    del bucket.objects["manual/2/B.pdf"]
    del bucket.objects["other/3/C.pdf"]
    assert mod.main(["--prefix", "manual/"]) == 0  # no --prune: nothing removed
    assert chunks_of(cli(), "manual/2/B.pdf")["ids"]

    assert mod.main(["--prefix", "manual/", "--prune", "--dry-run"]) == 0
    assert chunks_of(cli(), "manual/2/B.pdf")["ids"]

    assert mod.main(["--prefix", "manual/", "--prune"]) == 0
    coll = cli()
    assert not chunks_of(coll, "manual/2/B.pdf")["ids"]
    assert chunks_of(coll, "manual/1/A.pdf")["ids"]
    assert chunks_of(coll, "other/3/C.pdf")["ids"], "outside the prefix: kept"
    assert coll.get(ids=["11111111::v1::p1::c0"])["ids"], "DocumentService chunk: kept"


def test_prune_leaves_a_docsvc_chunk_that_claims_s3_keys(cli, bucket):
    """Indexed when a DocumentService document's metadata could still set these keys."""
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    coll = cli()
    _docsvc_chunk(coll)
    coll.update(ids=["11111111::v1::p1::c0"], metadatas=[{"source": "S3", "s3_bucket": BUCKET, "s3_key": "gone.pdf"}])
    assert mod.main(["--prune"]) == 0
    assert cli().get(ids=["11111111::v1::p1::c0"])["ids"]


def test_a_run_over_another_prefix_does_not_relabel_indexed_documents(cli, bucket):
    """Under `manual/` the key `manual/91123/sub/A.pdf` would read as category 91123, serial sub."""
    bucket.put("manual/91123/sub/A.pdf", make_pdf("alpha "))
    assert mod.main([]) == 0
    before = chunks_of(cli(), "manual/91123/sub/A.pdf")["metadatas"]
    assert before[0]["serial"] == "91123"
    assert mod.main(["--prefix", "manual/"]) == 0
    assert chunks_of(cli(), "manual/91123/sub/A.pdf")["metadatas"] == before


def test_listing_error_exits_1_and_prunes_nothing(cli, bucket):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    assert mod.main([]) == 0
    bucket.fail_listing = True
    assert mod.main(["--prune"]) == 1
    assert chunks_of(cli(), "manual/1/A.pdf")["ids"]


def test_empty_listing_does_not_prune_without_allow_empty(cli, bucket, capsys):
    bucket.put("manual/1/A.pdf", make_pdf("alpha "))
    assert mod.main([]) == 0
    bucket.objects.clear()

    assert mod.main(["--prune"]) == 2
    assert "--allow-empty-prune" in capsys.readouterr().err
    assert chunks_of(cli(), "manual/1/A.pdf")["ids"]

    assert mod.main(["--prune", "--allow-empty-prune"]) == 0
    assert not chunks_of(cli(), "manual/1/A.pdf")["ids"]
