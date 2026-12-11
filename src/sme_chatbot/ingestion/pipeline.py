"""The source-independent write step shared by the documents-domain ingestors.

``sme-ingest-docsvc`` and ``sme-ingest-s3`` differ in where a document comes
from and how its metadata is built; once a document is chunks, ids and
metadata, writing it is the same: embed, add to Chroma, delete the chunks of
every other version, then mirror both into the lexical index.

Batch sizes and the embedding model are passed in by the caller, so each
ingestor keeps its own module-level knobs (and the tests that patch them).
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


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
