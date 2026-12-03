"""``get_identity`` FastAPI dependency — ``AUTH_MODE=dev|jwt`` (plan §4.2).

- ``dev`` (default): no ``Authorization`` required; ``user_id`` comes from the
  optional ``X-User-Id`` header; identity is unrestricted.
- ``jwt``: validates an ``Authorization: Bearer`` token against Entra ID via
  ``python-jose``, fetching the tenant's JWKS lazily (and caching it) rather
  than at import time, so importing this module never makes a network call
  and dev-mode usage is never affected. A token must be signed by a key of
  the configured tenant, name that tenant as its issuer (v1 or v2 format) and
  in ``tid``, and carry ``JWT_AUDIENCE``. An unknown ``kid`` refreshes the
  keys at most once per ``_JWKS_MIN_REFRESH_SECONDS``, so junk tokens cannot
  turn every request into a key download. Claim→scope mapping is a stub:
  any validated token yields an unrestricted ``RequestIdentity``.

Handlers/tools never see headers or tokens directly — only the
``RequestIdentity`` returned here.
"""

from __future__ import annotations

import logging
import threading
import time

import httpx
from fastapi import Header, HTTPException, status
from jose import jwt
from jose.exceptions import JOSEError

from sme_chatbot import config
from sme_chatbot.core.events import RequestIdentity

logger = logging.getLogger(__name__)

_JWKS_TTL_SECONDS = 3600
# The least time between two key downloads forced by an unknown ``kid``.
_JWKS_MIN_REFRESH_SECONDS = 60

# Lazy, process-wide JWKS cache. Populated on first ``jwt``-mode request.
# The lock also makes concurrent requests share one download instead of each starting one.
_jwks_cache: dict | None = None
_jwks_cache_time: float = 0.0
_jwks_lock = threading.Lock()


def _jwks_url() -> str:
    return f"https://login.microsoftonline.com/{config.JWT_TENANT_ID}/discovery/v2.0/keys"


def _fetch_jwks() -> dict:
    resp = httpx.get(_jwks_url(), timeout=10.0)
    resp.raise_for_status()
    return resp.json()


def _get_jwks(force_refresh: bool = False) -> dict:
    """Return the cached JWKS, fetching it when missing or older than the TTL.

    ``force_refresh`` (an unknown ``kid``: the keys may have rotated) fetches
    again only if the last download is older than ``_JWKS_MIN_REFRESH_SECONDS``.
    """
    global _jwks_cache, _jwks_cache_time
    with _jwks_lock:
        age = time.monotonic() - _jwks_cache_time
        stale = _jwks_cache is None or age > _JWKS_TTL_SECONDS
        if stale or (force_refresh and age >= _JWKS_MIN_REFRESH_SECONDS):
            _jwks_cache = _fetch_jwks()
            _jwks_cache_time = time.monotonic()
        return _jwks_cache


def _issuers() -> tuple[str, str]:
    """The configured tenant's issuers: v2.0 tokens, and v1.0 ones.

    An API whose app registration leaves ``accessTokenAcceptedVersion`` unset
    receives v1.0 access tokens, client-credentials ones included.
    """
    tenant = config.JWT_TENANT_ID.lower()
    return (f"https://login.microsoftonline.com/{tenant}/v2.0", f"https://sts.windows.net/{tenant}/")


def _find_key(jwks: dict, kid: str | None) -> dict | None:
    return next((k for k in jwks.get("keys", []) if k.get("kid") == kid), None)


def _validate_jwt(token: str) -> dict:
    try:
        header = jwt.get_unverified_header(token)
    except JOSEError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid token header: {exc}",
        ) from exc

    kid = header.get("kid")
    try:
        jwks = _get_jwks()
        key = _find_key(jwks, kid)
        if key is None:
            # Key rotation: force one refresh before giving up.
            jwks = _get_jwks(force_refresh=True)
            key = _find_key(jwks, kid)
    except httpx.HTTPError as exc:
        logger.exception("Failed to fetch Entra JWKS")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Could not fetch signing keys: {exc}",
        ) from exc

    if key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unknown signing key (kid)",
        )

    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=[key.get("alg", "RS256")],
            audience=config.JWT_AUDIENCE,
            issuer=_issuers(),
        )
    except JOSEError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid token: {exc}",
        ) from exc
    if str(claims.get("tid", "")).lower() != config.JWT_TENANT_ID.lower():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token: wrong tenant",
        )
    return claims


def get_identity(
    authorization: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
) -> RequestIdentity:
    """FastAPI dependency resolving the caller's :class:`RequestIdentity`."""
    if config.AUTH_MODE == "jwt":
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing Authorization: Bearer token",
            )
        token = authorization.split(" ", 1)[1].strip()
        claims = _validate_jwt(token)
        user_id = claims.get("oid") or claims.get("sub")
        # Claim -> scope mapping stub (report §12.3 fills this in later):
        # a validated token always yields an unrestricted identity for now.
        return RequestIdentity(user_id=user_id, permitted_document_ids=None, scopes={})

    # AUTH_MODE=dev (default): no auth required.
    return RequestIdentity(user_id=x_user_id, permitted_document_ids=None, scopes={})
