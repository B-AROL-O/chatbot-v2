"""Read-only client for an S3-compatible object store (issue #49).

Used by ``sme-ingest-s3`` only. It issues ``ListObjectsV2``, ``HeadObject`` and
``GetObject`` and nothing else, so a read-only access key is enough. Any store
that speaks the S3 API works (Cubbit DS3, MinIO, AWS S3, ...); what differs
between them is configuration: endpoint URL, region, addressing style, TLS.

``boto3`` is imported on first use, never at module import, so importing this
module stays fast (the lazy-loading rule in AGENTS.md).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sme_chatbot import config

logger = logging.getLogger(__name__)

DOWNLOAD_CHUNK_BYTES = 1024 * 1024


class S3Error(Exception):
    """Base class for all S3 client errors."""


class S3ConfigError(S3Error):
    """Required settings are missing."""


class S3AccessError(S3Error):
    """The bucket cannot be listed: unreachable endpoint, bad credentials, no such bucket."""


class S3ObjectChanged(S3Error):
    """The object changed (or vanished) between listing and download."""


class S3ObjectTooLarge(S3Error):
    """A download passed its size limit; nothing is left on disk."""


@dataclass(frozen=True)
class S3Settings:
    endpoint_url: str
    region: str
    bucket: str
    prefix: str
    access_key_id: str = field(repr=False)
    secret_access_key: str = field(repr=False)
    addressing_style: str = "auto"
    verify_ssl: bool = True
    ca_bundle: str = ""

    @classmethod
    def from_env(cls) -> S3Settings:
        return cls(
            endpoint_url=config.S3_ENDPOINT_URL,
            region=config.S3_REGION,
            bucket=config.S3_BUCKET,
            prefix=config.S3_PREFIX,
            access_key_id=config.S3_ACCESS_KEY_ID,
            secret_access_key=config.S3_SECRET_ACCESS_KEY,
            addressing_style=config.S3_ADDRESSING_STYLE,
            verify_ssl=config.S3_VERIFY_SSL,
            ca_bundle=config.S3_CA_BUNDLE,
        )

    def insecure_transport(self) -> list[str]:
        """Why responses from the endpoint could be altered in transit, if they could.

        SigV4 never sends the secret, but without verified TLS someone on the
        network path can rewrite the ``x-amz-meta-*`` headers the access keys
        come from.
        """
        reasons = []
        if self.endpoint_url.lower().startswith("http://"):
            reasons.append("S3_ENDPOINT_URL uses plain http://")
        elif not self.ca_bundle and not self.verify_ssl:
            reasons.append("S3_VERIFY_SSL=false")
        return reasons

    def missing(self) -> list[str]:
        """Names of the required settings that are empty."""
        required = {
            "S3_ENDPOINT_URL": self.endpoint_url,
            "S3_BUCKET": self.bucket,
            "S3_ACCESS_KEY_ID": self.access_key_id,
            "S3_SECRET_ACCESS_KEY": self.secret_access_key,
        }
        return [name for name, value in required.items() if not value]


@dataclass(frozen=True)
class S3Object:
    """One listed object."""

    key: str
    etag: str
    size: int


@dataclass(frozen=True)
class S3Head:
    """What ``HeadObject`` says about an object right before it is downloaded."""

    etag: str
    version_id: str | None
    size: int
    metadata: dict[str, str]

    @property
    def version(self) -> str:
        """The id of this exact content: the S3 version when the bucket is versioned, else the ETag."""
        return self.version_id or self.etag


def _strip_etag(etag: str | None) -> str:
    return (etag or "").strip('"')


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None) or {}
    error = response.get("Error") or {}
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return str(error.get("Code") or status or type(exc).__name__)


class S3Source:
    """Lists and fetches the objects of one bucket."""

    def __init__(self, settings: S3Settings | None = None, *, client: Any = None):
        self.settings = settings or S3Settings.from_env()
        self._client = client

    @property
    def client(self):
        if self._client is None:
            missing = self.settings.missing()
            if missing:
                raise S3ConfigError(f"S3 settings missing: {', '.join(missing)}")
            import boto3
            from botocore.config import Config

            s = self.settings
            insecure = s.insecure_transport()
            if insecure:
                logger.warning(
                    "%s: responses from %s are not protected in transit, so the object "
                    "metadata that decides who may see each document could be altered. "
                    "Use a verified https:// endpoint outside local development.",
                    ", ".join(insecure),
                    s.endpoint_url,
                )
            self._client = boto3.client(
                "s3",
                endpoint_url=s.endpoint_url,
                region_name=s.region,
                aws_access_key_id=s.access_key_id,
                aws_secret_access_key=s.secret_access_key,
                verify=s.ca_bundle or s.verify_ssl,
                config=Config(
                    s3={"addressing_style": s.addressing_style},
                    retries={"mode": "standard", "max_attempts": 5},
                ),
            )
        return self._client

    def iter_objects(self, prefix: str | None = None) -> Iterator[S3Object]:
        """Every object under ``prefix`` (default: the configured one), folder markers excluded.

        Raises ``S3AccessError`` when a listing page cannot be fetched, so a
        caller never mistakes a failed listing for an empty or partial bucket.
        """
        from botocore.exceptions import BotoCoreError, ClientError

        prefix = self.settings.prefix if prefix is None else prefix
        paginator = self.client.get_paginator("list_objects_v2")
        pages = paginator.paginate(Bucket=self.settings.bucket, Prefix=prefix)
        try:
            for page in pages:
                for entry in page.get("Contents") or []:
                    key = entry["Key"]
                    if key.endswith("/"):
                        continue
                    yield S3Object(key=key, etag=_strip_etag(entry.get("ETag")), size=int(entry.get("Size") or 0))
        except (ClientError, BotoCoreError) as exc:
            raise S3AccessError(
                f"cannot list bucket {self.settings.bucket!r} at {self.settings.endpoint_url}: {_error_code(exc)}"
            ) from exc

    def head(self, key: str) -> S3Head:
        from botocore.exceptions import ClientError

        try:
            response = self.client.head_object(Bucket=self.settings.bucket, Key=key)
        except ClientError as exc:
            if _error_code(exc) in ("404", "NoSuchKey", "NotFound"):
                raise S3ObjectChanged(f"{key}: no longer exists") from exc
            raise
        return S3Head(
            etag=_strip_etag(response.get("ETag")),
            version_id=response.get("VersionId") or None,
            size=int(response.get("ContentLength") or 0),
            # boto3 returns user metadata without the x-amz-meta- prefix; S3
            # lowercases the names, but a store that does not is still read right.
            metadata={str(k).lower(): str(v) for k, v in (response.get("Metadata") or {}).items()},
        )

    def download(self, key: str, head: S3Head, dest: Path, *, max_bytes: int | None = None) -> Path:
        """Stream exactly the content ``head`` described into ``dest``.

        Pinned with ``IfMatch`` (and ``VersionId`` on a versioned bucket): if the
        object was replaced in between, ``S3ObjectChanged`` is raised instead of
        returning the other content. With ``max_bytes``, the download stops and
        ``S3ObjectTooLarge`` is raised once more than that has arrived, whatever
        size the store announced.
        """
        from botocore.exceptions import ClientError

        params: dict[str, Any] = {"Bucket": self.settings.bucket, "Key": key, "IfMatch": f'"{head.etag}"'}
        if head.version_id:
            params["VersionId"] = head.version_id
        try:
            response = self.client.get_object(**params)
        except ClientError as exc:
            if _error_code(exc) in ("412", "PreconditionFailed", "404", "NoSuchKey", "NoSuchVersion"):
                raise S3ObjectChanged(f"{key}: changed since it was listed ({_error_code(exc)})") from exc
            raise

        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        body = response["Body"]
        written = 0
        try:
            with dest.open("wb") as fh:
                for chunk in iter(lambda: body.read(DOWNLOAD_CHUNK_BYTES), b""):
                    written += len(chunk)
                    if max_bytes is not None and written > max_bytes:
                        raise S3ObjectTooLarge(f"{key}: more than {max_bytes} bytes")
                    fh.write(chunk)
        except S3ObjectTooLarge:
            dest.unlink(missing_ok=True)
            raise
        finally:
            body.close()
        return dest
