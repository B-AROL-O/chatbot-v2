"""``get_identity`` FastAPI dependency — ``AUTH_MODE=dev|jwt`` (plan §4.2).

- ``dev`` (default): no ``Authorization`` required; ``user_id`` comes from the
  optional ``X-User-Id`` header; identity is unrestricted.
- ``jwt``: validates an ``Authorization: Bearer`` token against Entra ID via
  ``PyJWT``, fetching the tenant's JWKS lazily (and caching it) rather
  than at import time, so importing this module never makes a network call
  and dev-mode usage is never affected. A token must be signed by a key of
  the configured tenant, name that tenant as its issuer (v1 or v2 format) and
  in ``tid``, carry one of the ``JWT_AUDIENCE`` values, and have an expiry
  that has not passed. With
  ``JWT_REQUIRED_ROLE`` set, its ``roles`` claim must also contain that app
  role, or the request gets 403: the token is valid, but its holder is not the
  client the API serves. An unknown ``kid``
  refreshes the keys at most once per ``_JWKS_MIN_REFRESH_SECONDS`` (a failed
  download counts too), so junk tokens cannot turn every request into a key
  download, and concurrent requests share one download. With ``ACCESS_MAP_FILE``,
  the token's app roles decide which documents the identity may read
  (``access_map.py``, ADR-0009); without it, a valid token is unrestricted.

Handlers/tools never see headers or tokens directly — only the
``RequestIdentity`` returned here.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future

import httpx
import jwt
from fastapi import Header, HTTPException, status

from sme_chatbot import config
from sme_chatbot.api.access_map import AccessMap, load_access_map
from sme_chatbot.core.events import RequestIdentity

logger = logging.getLogger(__name__)

_JWKS_TTL_SECONDS = 3600
# The least time between two key downloads forced by an unknown ``kid``.
_JWKS_MIN_REFRESH_SECONDS = 60

# Lazy, process-wide JWKS state, guarded by ``_jwks_lock``. The lock is only ever held to read or
# update this state, never across the HTTP call: one thread downloads (single flight, via
# ``_jwks_inflight``) and the others wait for its result or error, so a slow or dead JWKS
# endpoint costs every request at most one timeout, in parallel, not one after another.
_jwks_cache: dict | None = None
_jwks_cache_time: float = 0.0  # last successful download
_jwks_attempt_time: float | None = None  # last download attempt, successful or not
# The last attempt's failure, as text only: each caller gets a fresh exception built from it
# (``_jwks_unavailable``). Re-raising one stored exception object would append every caller's
# frames to its traceback, so during an outage each logged traceback would be longer than the
# last, and the failed requests' frames (tokens included) would stay alive.
_jwks_error: str | None = None
# The download in progress. Its result is the keys, or the failure's text: never an exception,
# which ``Future.result()`` would re-raise as one shared object.
_jwks_inflight: Future[dict | str] | None = None
_jwks_lock = threading.Lock()


def _jwks_url() -> str:
    return f"https://login.microsoftonline.com/{config.JWT_TENANT_ID}/discovery/v2.0/keys"


def _fetch_jwks() -> dict:
    resp = httpx.get(_jwks_url(), timeout=10.0)
    resp.raise_for_status()
    # A body that is not a JWKS (an HTML error page from a proxy, say) is a failed download
    # like any other: an httpx.HTTPError, so the request gets the same 401 as the requests
    # waiting on this download, not a 500.
    # The parser's own message stays on the chained exception (logged), out of the error text.
    try:
        jwks = resp.json()
    except ValueError as exc:
        raise httpx.DecodingError("JWKS response is not JSON", request=resp.request) from exc
    keys = jwks.get("keys") if isinstance(jwks, dict) else None
    # Every entry an object too: a cached {"keys": [null]} would crash every jwt request in
    # _find_key, a 500 for the whole TTL.
    if not isinstance(keys, list) or not all(isinstance(k, dict) for k in keys):
        raise httpx.DecodingError("JWKS response has no 'keys' list of key objects", request=resp.request)
    return jwks


class _JwksUnavailable(httpx.TransportError):
    """A request turned away because of another request's failed download, not its own."""


def _jwks_unavailable(error: str) -> httpx.TransportError:
    return _JwksUnavailable(f"JWKS unavailable (last attempt failed: {error})")


def _get_jwks(force_refresh: bool = False) -> dict:
    """Return the cached JWKS, downloading it when missing or older than the TTL.

    ``force_refresh`` (an unknown ``kid``: the keys may have rotated) downloads
    again only if the last attempt is older than ``_JWKS_MIN_REFRESH_SECONDS``.
    That interval also applies after a failed attempt: until it passes, callers
    get the stale keys if there are any, else the remembered error.
    """
    global _jwks_cache, _jwks_cache_time, _jwks_attempt_time, _jwks_error, _jwks_inflight
    with _jwks_lock:
        now = time.monotonic()
        expired = _jwks_cache is None or (now - _jwks_cache_time) > _JWKS_TTL_SECONDS
        if not expired and not force_refresh:
            return _jwks_cache
        if _jwks_inflight is not None:
            pending, leader = _jwks_inflight, False
        elif _jwks_attempt_time is not None and (now - _jwks_attempt_time) < _JWKS_MIN_REFRESH_SECONDS:
            if _jwks_cache is not None:
                return _jwks_cache
            # The cache is None here only after a failed attempt, so _jwks_error is set.
            raise _jwks_unavailable(_jwks_error or "unknown error")
        else:
            pending = _jwks_inflight = Future()
            leader = True
    if not leader:
        outcome = pending.result()
        if isinstance(outcome, str):
            raise _jwks_unavailable(outcome)
        return outcome
    try:
        jwks = _fetch_jwks()
    except BaseException as exc:
        error = f"{type(exc).__name__}: {exc}"
        with _jwks_lock:
            _jwks_attempt_time, _jwks_error, _jwks_inflight = time.monotonic(), error, None
            stale = _jwks_cache
        if stale is not None and isinstance(exc, Exception):
            # A failed refresh keeps serving the keys we have, to this request and the ones
            # waiting on it, as the backoff branch above does: an upstream glitch when the TTL
            # runs out must not reject valid tokens.
            logger.warning("JWKS refresh failed (%s); still using the cached keys", error)
            pending.set_result(stale)
            return stale
        pending.set_result(error)
        raise  # the leader's own exception, raised once
    with _jwks_lock:
        _jwks_cache = jwks
        _jwks_cache_time = _jwks_attempt_time = time.monotonic()
        _jwks_error, _jwks_inflight = None, None
    pending.set_result(jwks)
    return jwks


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
    except jwt.PyJWTError as exc:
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
        if isinstance(exc, _JwksUnavailable):
            # Another request's failure, already logged with its traceback by that request:
            # one line here, or an outage would log one traceback per rejected request.
            logger.warning("Rejected a token: %s", exc)
        else:
            logger.exception("Failed to fetch Entra JWKS")
        # A fixed text: the cause is in the log, not for the caller.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not fetch signing keys",
        ) from exc

    if key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unknown signing key (kid)",
        )

    # Entra's keys name no ``alg``; its tokens are RS256.
    algorithm = key.get("alg", "RS256")
    try:
        claims = jwt.decode(
            token,
            jwt.PyJWK(key, algorithm=algorithm),
            algorithms=[algorithm],
            audience=config.parse_audiences(config.JWT_AUDIENCE),
            issuer=_issuers(),
            # Without this, a token with no ``exp`` is accepted: valid forever.
            options={"require": ["exp"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid token: {exc}",
        ) from exc
    if str(claims.get("tid", "")).lower() != config.JWT_TENANT_ID.lower():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token: wrong tenant",
        )
    if config.JWT_REQUIRED_ROLE:
        # Entra puts app roles in ``roles`` as a list; compare exactly, as Entra does.
        roles = claims.get("roles")
        if not isinstance(roles, list) or config.JWT_REQUIRED_ROLE not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Token lacks the required app role",
            )
    return claims


def get_identity(
    authorization: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
) -> RequestIdentity:
    """FastAPI dependency resolving the caller's :class:`RequestIdentity`."""
    # Only an explicit "dev" skips the checks: any other value is treated as jwt (fail closed).
    if config.AUTH_MODE != "dev":
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing Authorization: Bearer token",
            )
        token = authorization.split(" ", 1)[1].strip()
        return identity_from_claims(validate_token(token))

    # AUTH_MODE=dev (default): no auth required.
    return dev_identity(x_user_id)


def validate_token(token: str) -> dict:
    """The claims of a valid Entra ID access token; raises ``HTTPException`` (401/403) otherwise.

    Blocking: the first call, and a key rotation, fetch the JWKS. The MCP endpoint
    (``api/mcp_server.py``) calls it from a worker thread.
    """
    return _validate_jwt(token)


_access_map_cache: tuple[str, AccessMap] | None = None
_access_map_lock = threading.Lock()


def access_map() -> AccessMap | None:
    """The parsed ``ACCESS_MAP_FILE``, read once per path; ``None`` when it is unset.

    ``create_app`` calls it at startup, so a bad file stops the backend there
    rather than failing requests; it raises ``ValueError`` on one.
    """
    global _access_map_cache
    path = config.ACCESS_MAP_FILE
    if not path:
        return None
    cached = _access_map_cache
    if cached is not None and cached[0] == path:
        return cached[1]
    with _access_map_lock:
        if _access_map_cache is None or _access_map_cache[0] != path:
            _access_map_cache = (path, load_access_map(path))
        return _access_map_cache[1]


def identity_from_claims(claims: dict) -> RequestIdentity:
    """The ``RequestIdentity`` of a validated token, for the chat endpoint and MCP alike.

    With an access map, the ``roles`` claim decides what it may read: a token
    with no mapped role gets ``grants=[]``, nothing (ADR-0009).
    """
    user_id = claims.get("oid") or claims.get("sub")
    mapping = access_map()
    grants = None if mapping is None else mapping.grants_for(claims.get("roles"))
    return RequestIdentity(user_id=user_id, permitted_document_ids=None, scopes={}, grants=grants)


def dev_identity(user_id: str | None) -> RequestIdentity:
    """``AUTH_MODE=dev``: the caller is who ``X-User-Id`` says, unrestricted."""
    return RequestIdentity(user_id=user_id, permitted_document_ids=None, scopes={})


def issuer_url() -> str:
    """The v2.0 issuer of the configured tenant: the authorization server MCP clients sign in with."""
    return _issuers()[0]
