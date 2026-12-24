"""The source-independent write step shared by the documents-domain ingestors.

``sme-ingest-docsvc`` and ``sme-ingest-s3`` differ in where a document comes
from and how its metadata is built; once a document is chunks, ids and
metadata, writing it is the same: embed, add to Chroma, delete the chunks of
every other version, then mirror both into the lexical index. So is keeping
what is already indexed in step with its source: the chunks carry the keys
the access filter reads (ADR-0003), so each run refreshes their metadata.

Batch sizes and the embedding model are passed in by the caller, so each
ingestor keeps its own module-level knobs (and the tests that patch them).
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Document ids of the S3 source start with this; DocumentService ids (UUIDs) never do. It is
# what tells the two apart in the collection they share, so that each --prune keeps to its own.
S3_DOCUMENT_ID_PREFIX = "s3-"

# Metadata that says which content a chunk holds, not what the source says about its
# document: refreshing a document's metadata never changes them.
_CONTENT_KEYS = frozenset({"version_id", "version_number", "page", "chunk"})


def index_document(
    collection,
    *,
    document_id: str,
    version_id: str,
    ids: list[str],
    documents: list[str],
    metadatas: list[dict[str, Any]],
    embedding_model,
    embed_batch_size: int,
    add_batch_size: int,
) -> None:
    """Embed and add one document version, then delete its other versions.

    The delete runs only after every add succeeded, so a failure leaves the
    previous version searchable. Raises whatever the model or Chroma raise.
    """
    vecs = embedding_model.encode(documents, batch_size=embed_batch_size)
    embeddings = [v.tolist() for v in vecs]

    for i in range(0, len(ids), add_batch_size):
        collection.add(
            ids=ids[i : i + add_batch_size],
            embeddings=embeddings[i : i + add_batch_size],
            documents=documents[i : i + add_batch_size],
            metadatas=metadatas[i : i + add_batch_size],
        )

    # Stale-version delete (§4.3 of the ingestion plan).
    collection.delete(
        where={
            "$and": [
                {"document_id": document_id},
                {"version_id": {"$ne": version_id}},
            ]
        }
    )


def sync_lexical(
    lexical,
    *,
    document_id: str,
    ids: list[str],
    documents: list[str],
    metadatas: list[dict[str, Any]],
    display_name: str,
) -> None:
    """Mirror a written document into the lexical index; never raises.

    Chroma is the source of truth, and a missed document only costs lexical
    recall until the next ``sme-ingest-docsvc --build-lexical-index``.
    """
    if lexical is None:
        return
    try:
        lexical.add(ids, documents, metadatas)
        lexical.delete_document(document_id, keep_ids=ids)
    except Exception as exc:
        logger.warning("Failed to update lexical index for %s: %s", display_name, exc)


def first_chunk(collection, **query: Any) -> tuple[str, dict[str, Any]] | None:
    """``(id, metadata)`` of the first chunk ``query`` (``ids`` or ``where``) finds, or ``None``."""
    got = collection.get(limit=1, include=["metadatas"], **query)
    return (got["ids"][0], got["metadatas"][0] or {}) if got.get("ids") else None


def document_chunk_ids(collection, document_id: str, stored: dict[str, Any]) -> list[str]:
    """The ids of all indexed chunks of a document, whatever their version.

    A chunk id starts with the id of its document and is what decides. The stored
    ``document_id`` only finds the candidates: DocumentService ``metadata`` could once
    overwrite it, so the one in ``stored`` (one of the document's chunks) is looked up too.
    """
    names = sorted({document_id, str(stored.get("document_id") or document_id)})
    ids = collection.get(where={"document_id": {"$in": names}}, include=[])["ids"]
    return [chunk_id for chunk_id in ids if chunk_id.startswith(f"{document_id}::")]


def metadata_patch(stored: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    """What to write over ``stored`` to make it say what ``expected`` does (``None`` removes a key)."""
    patch = {key: value for key, value in expected.items() if key not in _CONTENT_KEYS and stored.get(key) != value}
    patch.update(dict.fromkeys(key for key in stored if key not in expected and key not in _CONTENT_KEYS))
    return patch


def refresh_metadata(
    collection,
    *,
    document_id: str,
    chunk: tuple[str, dict[str, Any]],
    expected: dict[str, Any],
    batch_size: int,
    display_name: str,
    dry_run: bool = False,
    lexical=None,
) -> bool:
    """Bring an indexed document's metadata in line with ``expected``; text and vectors stay.

    ``chunk`` is the document's chunk the caller looked up (``first_chunk``); it stands for the
    others, which differ only in ``_CONTENT_KEYS``. Returns whether there was anything to
    change. Raises whatever Chroma raises.
    """
    chunk_id, stored = chunk
    patch = metadata_patch(stored, expected)
    if not patch:
        return False
    keys = ", ".join(sorted(patch))
    if dry_run:
        logger.info("[dry-run] would refresh %s: %s", display_name, keys)
        return True

    # The chunk the caller looked up goes last: the next run compares that one again, so a run
    # stopped half-way is finished then, instead of passing for done.
    ids = [i for i in document_chunk_ids(collection, document_id, stored) if i != chunk_id] + [chunk_id]
    for start in range(0, len(ids), batch_size):
        batch = ids[start : start + batch_size]
        collection.update(ids=batch, metadatas=[patch] * len(batch))
    if lexical is not None:
        try:
            lexical.set_metadata(ids, expected)
        except Exception as exc:
            logger.warning("Failed to update lexical index for %s: %s", display_name, exc)
    logger.info("%s: refreshed %s on %d chunks", display_name, keys, len(ids))
    return True


def remove_document(
    collection, *, document_id: str, stored: dict[str, Any], batch_size: int, display_name: str, lexical=None
) -> int:
    """Delete every chunk of a document, here and in the lexical index. Returns how many."""
    ids = document_chunk_ids(collection, document_id, stored)
    for start in range(0, len(ids), batch_size):
        collection.delete(ids=ids[start : start + batch_size])
    if lexical is not None:
        try:
            lexical.delete_document(document_id)
        except Exception as exc:
            logger.warning("Failed to remove %s from the lexical index: %s", display_name, exc)
    return len(ids)
