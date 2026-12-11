"""S3-compatible object store -> ChromaDB ingestion (issue #49).

``sme-ingest-s3`` indexes the PDF/DOCX/DOC objects of one bucket into the
documents-domain collection (``CHROMA_DOCSVC_COLLECTION``), next to what
``sme-ingest-docsvc`` writes there. Search, ``read_pages`` and the access
filter treat both sources alike; S3 chunks carry ``source = S3_SOURCE_LABEL``.

Per object (business rules BR-1..BR-12 of issue #49):

- identity: ``document_id = "s3-" + sha256("<bucket>/<key>")[:32]``, so it is
  stable, never a DocumentService UUID, and safe inside chunk ids;
  ``version_id`` is the S3 ``VersionId`` on a versioned bucket, else the ETag;
- an object whose ``(document_id, version_id)`` is indexed already is skipped
  without a download; a changed one is re-indexed and its other versions'
  chunks deleted (the shared ``pipeline.index_document``);
- the download is pinned to the version just read, so a file replaced
  mid-run is skipped and picked up next time, never half old, half new;
- ``serial``/``category``/``customer``/``language`` come from the object's
  user metadata (``x-amz-meta-serial``...), else from ``S3_KEY_PATTERN``
  matched against the key relative to the prefix;
- ``--prune`` deletes the S3 chunks (this bucket, this prefix) whose object
  was not in a complete listing. It never touches DocumentService chunks.

Chunk ids are ``{document_id}::v{h}::p{page}::c{n}`` where ``h`` is a short
hash of ``version_id``: unlike DocumentService, S3 has no ordered version
numbers, and two versions of one object must never share chunk ids (Chroma's
``add`` ignores ids it already holds).
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import logging
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

import chromadb

from sme_chatbot import config
from sme_chatbot.clients.s3 import S3AccessError, S3Head, S3Object, S3ObjectChanged, S3Settings, S3Source
from sme_chatbot.ingestion import ingest_docsvc, pipeline

logger = logging.getLogger(__name__)

COLLECTION_NAME = config.CHROMA_DOCSVC_COLLECTION
SUPPORTED_EXTENSIONS = ingest_docsvc.SUPPORTED_EXTENSIONS
EMBED_BATCH_SIZE = ingest_docsvc.EMBED_BATCH_SIZE
ADD_BATCH_SIZE = ingest_docsvc.ADD_BATCH_SIZE
PRUNE_PAGE_SIZE = 1000

# Business keys read from user metadata or the key pattern, in that order.
BUSINESS_KEYS = ("serial", "category", "customer", "language")
# Their values are folded to lowercase, as access_filter.build_where expects.
# `language` is stored as given: build_where matches either case.
_LOWERCASE_KEYS = {"serial", "category", "customer"}
_RESERVED_METADATA_KEYS = ingest_docsvc._RESERVED_METADATA_KEYS | set(BUSINESS_KEYS)

_MISSING_SETTINGS_GUIDANCE = (
    "S3 settings are not configured: {missing}. Set S3_ENDPOINT_URL (e.g. "
    "https://s3.cubbit.eu), S3_BUCKET and a read-only S3_ACCESS_KEY_ID / "
    "S3_SECRET_ACCESS_KEY — see docs/procedures/s3-ingestion.md."
)

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


# ---------------------------------------------------------------------------
# Identity and metadata
# ---------------------------------------------------------------------------
def document_id_for(bucket: str, key: str) -> str:
    return "s3-" + hashlib.sha256(f"{bucket}/{key}".encode()).hexdigest()[:32]


def _version_tag(version_id: str) -> str:
    return hashlib.sha256(version_id.encode()).hexdigest()[:12]


def _chunk_id(document_id: str, version_id: str, page: int, chunk_idx: int) -> str:
    return f"{document_id}::v{_version_tag(version_id)}::p{page}::c{chunk_idx}"


def relative_key(key: str, prefix: str) -> str:
    """The key without the listing prefix: what users see as the filename."""
    rest = key[len(prefix) :] if prefix and key.startswith(prefix) else key
    return rest.lstrip("/") or key


def compile_key_pattern(pattern: str) -> re.Pattern[str] | None:
    """Turn ``{category}/{serial}/{filename}`` into a full-match regex.

    Each placeholder matches one path segment, except the last one, which
    takes the rest of the key (subfolders included). Literal text matches
    itself. Empty pattern = ``None`` (user metadata only).
    """
    if not pattern:
        return None
    parts = _PLACEHOLDER.split(pattern)
    names = parts[1::2]
    if not names:
        raise ValueError(f"S3_KEY_PATTERN={pattern!r} has no {{placeholder}}")
    if len(set(names)) != len(names):
        raise ValueError(f"S3_KEY_PATTERN={pattern!r} repeats a placeholder")
    regex = ""
    for index, part in enumerate(parts):
        if index % 2 == 0:
            regex += re.escape(part)
        else:
            last = index == len(parts) - 2
            regex += f"(?P<{part}>{'.+' if last else '[^/]+'})"
    return re.compile(regex)


def resolve_business_keys(
    user_metadata: dict[str, str], rel_key: str, pattern: re.Pattern[str] | None
) -> dict[str, str]:
    """``serial``/``category``/``customer``/``language`` for one object.

    User metadata wins over the key pattern; a key neither provides is left
    out (the chunk is then visible only to identities not restricted on it).
    """
    from_path: dict[str, str] = {}
    if pattern is not None:
        match = pattern.fullmatch(rel_key)
        if match:
            from_path = match.groupdict()
    keys: dict[str, str] = {}
    for name in BUSINESS_KEYS:
        value = (user_metadata.get(name) or "").strip() or (from_path.get(name) or "").strip()
        if value:
            keys[name] = value.lower() if name in _LOWERCASE_KEYS else value
    return keys


def _extra_metadata(user_metadata: dict[str, str]) -> dict[str, str]:
    """Other ``x-amz-meta-*`` entries, flattened like DocumentService tags (lowercased values)."""
    return {
        key: value.lower()
        for key, value in user_metadata.items()
        if key not in _RESERVED_METADATA_KEYS and value.strip()
    }


def _base_metadata(
    *,
    bucket: str,
    key: str,
    rel_key: str,
    document_id: str,
    head: S3Head,
    business_keys: dict[str, str],
    source_label: str,
) -> dict[str, Any]:
    metadata: dict[str, Any] = _extra_metadata(head.metadata)
    metadata.update(business_keys)
    metadata.update(
        {
            "document_id": document_id,
            "version_id": head.version,
            # S3 has no ordered versions; version_id is what tells them apart.
            "version_number": 1,
            "source": source_label,
            "filename": rel_key,
            "s3_bucket": bucket,
            "s3_key": key,
        }
    )
    return metadata


def _format_keys(keys: dict[str, str]) -> str:
    return ", ".join(f"{k}={v}" for k, v in keys.items()) or "no business keys"


# ---------------------------------------------------------------------------
# Per-object pipeline
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class RunOptions:
    bucket: str
    prefix: str
    pattern: re.Pattern[str] | None
    source_label: str
    max_bytes: int
    dry_run: bool = False


def _has_chunks(collection, where: dict) -> bool:
    return bool(collection.get(where=where, limit=1, include=[]).get("ids"))


def process_object(obj: S3Object, *, source: S3Source, collection, options: RunOptions, lexical=None) -> str:
    """Index one listed object. Returns ``added``, ``updated``, ``skipped`` or ``failed``."""
    rel_key = relative_key(obj.key, options.prefix)
    extension = Path(obj.key).suffix.lstrip(".").lower()
    if extension not in SUPPORTED_EXTENSIONS:
        logger.info("Skipping %s: unsupported extension %r", rel_key, extension)
        return "skipped"
    if obj.size == 0:
        logger.info("Skipping %s: empty object", rel_key)
        return "skipped"
    if obj.size > options.max_bytes:
        logger.warning(
            "Skipping %s: %.1f MB exceeds S3_MAX_OBJECT_MB=%d",
            rel_key,
            obj.size / 1024 / 1024,
            options.max_bytes // (1024 * 1024),
        )
        return "skipped"

    try:
        head = source.head(obj.key)
    except S3ObjectChanged as exc:
        logger.warning("Skipping %s", exc)
        return "skipped"
    except Exception as exc:
        logger.warning("Failed to read metadata of %s: %s", rel_key, exc)
        return "failed"

    document_id = document_id_for(options.bucket, obj.key)
    business_keys = resolve_business_keys(head.metadata, rel_key, options.pattern)
    if options.pattern is not None and not business_keys:
        logger.warning("%s: no user metadata and the key does not match S3_KEY_PATTERN", rel_key)

    if _has_chunks(collection, {"$and": [{"document_id": document_id}, {"version_id": head.version}]}):
        logger.info("Skipping %s: already ingested", rel_key)
        return "skipped"
    is_update = _has_chunks(collection, {"document_id": document_id})

    if options.dry_run:
        logger.info(
            "[dry-run] would %s %s (%s)",
            "update" if is_update else "ingest",
            rel_key,
            _format_keys(business_keys),
        )
        return "skipped"

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / f"document.{extension}"
            source.download(obj.key, head, dest)
            pages = ingest_docsvc.extract_pages(dest)
    except S3ObjectChanged as exc:
        logger.warning("Skipping %s; it will be picked up on the next run", exc)
        return "skipped"
    except Exception as exc:
        logger.warning("Failed to download/parse %s: %s", rel_key, exc)
        return "failed"

    base = _base_metadata(
        bucket=options.bucket,
        key=obj.key,
        rel_key=rel_key,
        document_id=document_id,
        head=head,
        business_keys=business_keys,
        source_label=options.source_label,
    )
    ids: list[str] = []
    documents: list[str] = []
    metadatas: list[dict[str, Any]] = []
    for page_num, text in pages:
        for chunk_idx, chunk in enumerate(ingest_docsvc.chunk_text(text)):
            ids.append(_chunk_id(document_id, head.version, page_num, chunk_idx))
            documents.append(chunk)
            metadatas.append({**base, "page": page_num, "chunk": chunk_idx})

    if not ids:
        logger.warning("No extractable text for %s; skipping", rel_key)
        return "skipped"

    try:
        pipeline.index_document(
            collection,
            document_id=document_id,
            version_id=head.version,
            ids=ids,
            documents=documents,
            metadatas=metadatas,
            embedding_model=ingest_docsvc._get_embedding_model(),
            embed_batch_size=EMBED_BATCH_SIZE,
            add_batch_size=ADD_BATCH_SIZE,
        )
    except Exception as exc:
        logger.warning("Failed to embed/write chunks for %s: %s", rel_key, exc)
        return "failed"

    pipeline.sync_lexical(
        lexical, document_id=document_id, ids=ids, documents=documents, metadatas=metadatas, display_name=rel_key
    )
    logger.info(
        "%s: %s %d chunks (%s)", rel_key, "updated" if is_update else "added", len(ids), _format_keys(business_keys)
    )
    return "updated" if is_update else "added"


# ---------------------------------------------------------------------------
# Prune
# ---------------------------------------------------------------------------
def indexed_objects(collection, *, bucket: str, prefix: str, source_label: str) -> dict[str, str]:
    """``document_id -> s3_key`` of every S3 document indexed under ``bucket``/``prefix``."""
    where = {"$and": [{"source": source_label}, {"s3_bucket": bucket}]}
    found: dict[str, str] = {}
    offset = 0
    while True:
        page = collection.get(where=where, include=["metadatas"], limit=PRUNE_PAGE_SIZE, offset=offset)
        metadatas = page.get("metadatas") or []
        for meta in metadatas:
            key = str((meta or {}).get("s3_key") or "")
            if key.startswith(prefix):
                found[str(meta["document_id"])] = key
        if len(metadatas) < PRUNE_PAGE_SIZE:
            return found
        offset += PRUNE_PAGE_SIZE


def prune(collection, stale: dict[str, str], *, prefix: str, dry_run: bool, lexical=None) -> int:
    """Delete the chunks of the ``stale`` documents. Returns how many documents."""
    for document_id, key in sorted(stale.items(), key=lambda item: item[1]):
        name = relative_key(key, prefix)
        if dry_run:
            logger.info("[dry-run] would prune %s: no longer in the bucket", name)
            continue
        collection.delete(where={"document_id": document_id})
        if lexical is not None:
            try:
                lexical.delete_document(document_id)
            except Exception as exc:
                logger.warning("Failed to prune %s from the lexical index: %s", name, exc)
        logger.info("Pruned %s: no longer in the bucket", name)
    return len(stale)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sme-ingest-s3",
        description=(
            "Ingest the PDF/DOCX/DOC objects of an S3-compatible bucket (S3_BUCKET at "
            "S3_ENDPOINT_URL) into the documents-domain ChromaDB collection "
            "(CHROMA_DOCSVC_COLLECTION). See docs/procedures/s3-ingestion.md."
        ),
    )
    parser.add_argument("--prefix", default=None, help="List only keys starting with this (default: S3_PREFIX)")
    parser.add_argument("--limit", type=int, default=None, metavar="N", help="Process at most N listed objects")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be ingested (with each object's business keys) or pruned; write nothing",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help=(
            "Also delete the chunks of S3 documents (this bucket and prefix) that are no longer "
            "in the bucket. Needs a complete listing: refused with --limit"
        ),
    )
    parser.add_argument(
        "--allow-empty-prune",
        action="store_true",
        help=(
            "Let --prune remove every indexed document of this bucket and prefix when the listing "
            "finds no object at all (by default that is refused, in case the bucket was emptied by mistake)"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=config.LOG_LEVEL.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = build_arg_parser().parse_args(argv)

    if args.prune and args.limit is not None:
        print("--prune needs a complete listing of the bucket; drop --limit.", file=sys.stderr)
        return 2

    settings = S3Settings.from_env()
    if args.prefix is not None:
        settings = dataclasses.replace(settings, prefix=args.prefix)
    missing = settings.missing()
    if missing:
        print(_MISSING_SETTINGS_GUIDANCE.format(missing=", ".join(missing)), file=sys.stderr)
        return 2
    try:
        pattern = compile_key_pattern(config.S3_KEY_PATTERN)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    options = RunOptions(
        bucket=settings.bucket,
        prefix=settings.prefix,
        pattern=pattern,
        source_label=config.S3_SOURCE_LABEL,
        max_bytes=config.S3_MAX_OBJECT_MB * 1024 * 1024,
        dry_run=args.dry_run,
    )
    source = S3Source(settings)

    chroma_dir = Path(config.CHROMA_DOCSVC_DIR)
    chroma_dir.mkdir(parents=True, exist_ok=True)
    collection = chromadb.PersistentClient(path=str(chroma_dir)).get_or_create_collection(COLLECTION_NAME)

    lexical = None
    if not args.dry_run and Path(config.LEXICAL_INDEX_PATH).exists():
        from sme_chatbot.tools.lexical_index import LexicalIndex

        lexical = LexicalIndex(config.LEXICAL_INDEX_PATH)

    counts = {"added": 0, "updated": 0, "skipped": 0, "failed": 0, "pruned": 0}
    listed: set[str] = set()
    try:
        try:
            for obj in source.iter_objects(settings.prefix):
                if args.limit is not None and len(listed) >= args.limit:
                    break
                listed.add(document_id_for(settings.bucket, obj.key))
                try:
                    outcome = process_object(
                        obj, source=source, collection=collection, options=options, lexical=lexical
                    )
                except Exception as exc:  # never let one bad object abort the run
                    logger.warning("Unexpected error processing %s: %s", obj.key, exc)
                    outcome = "failed"
                counts[outcome] += 1
        except S3AccessError as exc:
            logger.error("%s. Nothing was pruned.", exc)
            return 1

        if args.prune:
            indexed = indexed_objects(
                collection, bucket=settings.bucket, prefix=settings.prefix, source_label=options.source_label
            )
            stale = {doc_id: key for doc_id, key in indexed.items() if doc_id not in listed}
            if not listed and stale and not args.allow_empty_prune:
                print(
                    f"The listing of {settings.bucket!r} under prefix {settings.prefix!r} is empty, but "
                    f"{len(stale)} documents from it are indexed. If the bucket was emptied on purpose, "
                    "pass --allow-empty-prune to remove them all.",
                    file=sys.stderr,
                )
                return 2
            counts["pruned"] = prune(collection, stale, prefix=settings.prefix, dry_run=args.dry_run, lexical=lexical)
    finally:
        if lexical is not None:
            lexical.close()

    logger.info(
        "Done. %d added, %d updated, %d skipped, %d failed, %d %s, collection size: %d",
        counts["added"],
        counts["updated"],
        counts["skipped"],
        counts["failed"],
        counts["pruned"],
        "to prune" if args.dry_run else "pruned",
        collection.count(),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
