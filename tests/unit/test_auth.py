"""Auth hardening: ``AUTH_MODE`` parsing, jwt-mode settings, and token checks.

Tokens are signed with a throwaway RSA key whose public half is served as the
JWKS, so ``_validate_jwt`` runs exactly as in production minus the download.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib
import json
import threading
import time
import traceback
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException

from sme_chatbot import config
from sme_chatbot.api import auth

TENANT = "11111111-2222-3333-4444-555555555555"
OTHER_TENANT = "99999999-8888-7777-6666-555555555555"
AUDIENCE = "api://chatbot-test"


def _key_pair(kid: str):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    # No "alg", like the keys Entra publishes.
    public_jwk = {**jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key(), as_dict=True), "kid": kid}
    return private_pem, public_jwk


_PRIVATE, _PUBLIC = _key_pair("k1")
_PRIVATE_2, _PUBLIC_2 = _key_pair("k2")


def _token(private=_PRIVATE, kid="k1", **overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "tid": TENANT,
        "aud": AUDIENCE,
        "oid": "caller-oid",
        "iat": now,
        "nbf": now,
        "exp": now + 600,
        **overrides,
    }
    return _sign(claims, private, kid)


def _sign(claims: dict, private=_PRIVATE, kid="k1") -> str:
    # Not jwt.encode, which refuses the malformed claims some tests need.
    return jwt.PyJWS().encode(json.dumps(claims).encode(), private, algorithm="RS256", headers={"kid": kid})


@pytest.fixture()
def jwks(monkeypatch):
    """jwt mode against a fake JWKS; returns the served keys, the fetch log and the clock."""
    state = SimpleNamespace(keys=[_PUBLIC], fetches=0, now=1000.0)

    def _fetch():
        state.fetches += 1
        return {"keys": list(state.keys)}

    monkeypatch.setattr(config, "AUTH_MODE", "jwt")
    monkeypatch.setattr(config, "JWT_TENANT_ID", TENANT)
    monkeypatch.setattr(config, "JWT_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(config, "JWT_REQUIRED_ROLE", "")
    monkeypatch.setattr(auth, "_fetch_jwks", _fetch)
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=lambda: state.now))
    monkeypatch.setattr(auth, "_jwks_cache", None)
    monkeypatch.setattr(auth, "_jwks_cache_time", 0.0)
    monkeypatch.setattr(auth, "_jwks_attempt_time", None)
    monkeypatch.setattr(auth, "_jwks_error", None)
    monkeypatch.setattr(auth, "_jwks_inflight", None)
    return state


_real_fetch_jwks = auth._fetch_jwks


def _identity(token: str):
    return auth.get_identity(authorization=f"Bearer {token}", x_user_id=None)


def _rejected(token: str) -> str:
    with pytest.raises(HTTPException) as exc:
        _identity(token)
    assert exc.value.status_code == 401
    return exc.value.detail


def test_a_token_without_an_expiry_is_refused(jwks):
    claims = jwt.decode(_token(), options={"verify_signature": False})
    del claims["exp"]
    _rejected(_sign(claims))


@pytest.mark.parametrize("claim", ["exp", "nbf", "iat"])
@pytest.mark.parametrize("value", [None, [1], float("inf"), "soon"])
def test_a_time_claim_that_is_not_a_number_is_a_401_not_a_500(jwks, claim, value):
    _rejected(_token(**{claim: value}))


@pytest.mark.parametrize("aud", [1, True, [{"a": 1}], {AUDIENCE: 1}])
def test_a_malformed_audience_is_a_401_not_a_500(jwks, aud):
    _rejected(_token(aud=aud))


@pytest.mark.parametrize("encoding", [serialization.Encoding.PEM, serialization.Encoding.DER])
def test_the_public_key_is_not_accepted_as_an_hmac_secret(jwks, encoding):
    """Anyone can read the public key: a token "signed" with it must not pass (CVE-2024-33663)."""
    public = serialization.load_pem_private_key(_PRIVATE, None).public_key()
    secret = public.public_bytes(encoding, serialization.PublicFormat.SubjectPublicKeyInfo)

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    header = b64(json.dumps({"alg": "HS256", "typ": "JWT", "kid": "k1"}).encode())
    signed = f"{header}.{_token().split('.')[1]}"
    _rejected(f"{signed}.{b64(hmac.new(secret, signed.encode(), hashlib.sha256).digest())}")


# ---------------------------------------------------------------------------
# AUTH_MODE and jwt-mode settings: fail at startup, never fall back to dev
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [("jwt", "jwt"), ("JWT", "jwt"), (" jwt ", "jwt"), ("Dev", "dev"), ("", "dev")])
def test_auth_mode_is_normalised(monkeypatch, raw, expected):
    monkeypatch.setenv("AUTH_MODE", raw)
    importlib.reload(config)
    try:
        assert expected == config.AUTH_MODE
    finally:
        monkeypatch.undo()
        importlib.reload(config)


@pytest.mark.parametrize("raw", ["jtw", "jwt-mode", "none", "off"])
def test_an_unknown_auth_mode_stops_the_api(raw):
    with pytest.raises(ValueError, match="AUTH_MODE"):
        config.check_auth_settings(raw, TENANT, AUDIENCE)


def test_the_api_refuses_to_start_with_a_mistyped_auth_mode(monkeypatch):
    """Before: any value but "jwt" silently ran dev mode, which trusts X-User-Id."""
    from sme_chatbot.api import main

    monkeypatch.setattr(config, "AUTH_MODE", "jwt_")
    with pytest.raises(ValueError, match="AUTH_MODE"):
        main.create_app()


def test_bad_auth_settings_do_not_break_importing_config(monkeypatch):
    """The ingestion and eval CLIs share the .env but never check tokens."""
    monkeypatch.setenv("AUTH_MODE", "none")
    monkeypatch.setenv("JWT_TENANT_ID", "contoso.onmicrosoft.com")
    try:
        importlib.reload(config)
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_an_unknown_auth_mode_does_not_skip_token_checks(monkeypatch):
    monkeypatch.setattr(config, "AUTH_MODE", "none")
    with pytest.raises(HTTPException) as exc:
        auth.get_identity(authorization=None, x_user_id="someone")
    assert exc.value.status_code == 401


@pytest.mark.parametrize(
    ("tenant", "audience"),
    [
        ("", AUDIENCE),
        ("changeme", AUDIENCE),
        ("contoso.onmicrosoft.com", AUDIENCE),
        (TENANT, ""),
        (TENANT, "changeme"),
        (TENANT, "CHANGEME"),
        (TENANT, " , "),
        (TENANT, f"{AUDIENCE},changeme"),
    ],
)
def test_jwt_mode_without_real_settings_stops_startup(tenant, audience):
    with pytest.raises(ValueError, match="AUTH_MODE=jwt"):
        config.check_auth_settings("jwt", tenant, audience)


def test_jwt_settings_are_accepted_when_real_and_ignored_in_dev_mode():
    config.check_auth_settings("jwt", TENANT, AUDIENCE)
    config.check_auth_settings("jwt", TENANT.upper(), AUDIENCE)
    config.check_auth_settings("jwt", TENANT, f"{AUDIENCE}, {TENANT}")
    config.check_auth_settings("dev", "", "changeme")


def test_dev_mode_warns_at_startup(monkeypatch, caplog):
    from fastapi.testclient import TestClient

    from sme_chatbot.api import main

    monkeypatch.setattr(config, "AUTH_MODE", "dev")
    monkeypatch.setattr(config, "RETRIEVAL_WARMUP", "off")
    with caplog.at_level("WARNING", logger="sme_chatbot.api.main"), TestClient(main.create_app()):
        pass
    assert any("AUTH_MODE=dev" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# Token checks: issuer, tenant, audience
# ---------------------------------------------------------------------------


def test_a_v2_token_of_the_tenant_is_accepted(jwks):
    assert _identity(_token()).user_id == "caller-oid"


def test_a_v1_token_of_the_tenant_is_accepted(jwks):
    assert _identity(_token(iss=f"https://sts.windows.net/{TENANT}/")).user_id == "caller-oid"


def test_a_token_of_another_tenant_is_rejected(jwks):
    """Entra signing keys are shared across tenants: the signature alone proves nothing."""
    _rejected(_token(iss=f"https://login.microsoftonline.com/{OTHER_TENANT}/v2.0", tid=OTHER_TENANT))


def test_a_token_whose_tid_disagrees_with_its_issuer_is_rejected(jwks):
    assert "tenant" in _rejected(_token(tid=OTHER_TENANT))


def test_a_token_without_an_issuer_is_rejected(jwks):
    _rejected(_token(iss=None))


def test_a_token_for_another_audience_is_rejected(jwks):
    _rejected(_token(aud="api://someone-else"))


def test_a_token_for_any_configured_audience_is_accepted(jwks, monkeypatch):
    """A v1.0 token's aud is whatever resource the caller asked for: the GUID or the App ID URI."""
    guid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    monkeypatch.setattr(config, "JWT_AUDIENCE", f"{guid}, {AUDIENCE}")
    assert _identity(_token(aud=guid)).user_id == "caller-oid"
    assert _identity(_token(aud=AUDIENCE)).user_id == "caller-oid"
    assert _identity(_token(aud=["other", guid])).user_id == "caller-oid"
    _rejected(_token(aud="api://someone-else"))


def test_a_token_without_an_audience_is_rejected(jwks):
    _rejected(_token(aud=None))


# ---------------------------------------------------------------------------
# JWT_REQUIRED_ROLE: only the client holding the app role gets in
# ---------------------------------------------------------------------------

ROLE = "Chatbot.Query"


def _forbidden(token: str) -> str:
    with pytest.raises(HTTPException) as exc:
        _identity(token)
    assert exc.value.status_code == 403
    return exc.value.detail


def test_without_a_required_role_a_token_without_roles_is_accepted(jwks):
    assert _identity(_token()).user_id == "caller-oid"


def test_a_token_with_the_required_role_is_accepted(jwks, monkeypatch):
    monkeypatch.setattr(config, "JWT_REQUIRED_ROLE", ROLE)
    assert _identity(_token(roles=[ROLE])).user_id == "caller-oid"
    assert _identity(_token(roles=["Other.Role", ROLE])).user_id == "caller-oid"


@pytest.mark.parametrize(
    "roles",
    [None, [], ["Other.Role"], [ROLE.lower()], ROLE, f"{ROLE} Other.Role"],
    ids=["no-claim", "empty", "other-role", "different-case", "string-not-list", "space-separated-string"],
)
def test_a_token_of_the_tenant_without_the_required_role_is_forbidden(jwks, monkeypatch, roles):
    """Any app of the tenant can get a token for the audience: without the role it is not the client."""
    monkeypatch.setattr(config, "JWT_REQUIRED_ROLE", ROLE)
    assert "role" in _forbidden(_token(roles=roles))


def test_the_role_is_checked_after_the_token_itself(jwks, monkeypatch):
    """A token from another tenant carrying the role name is still a 401, not let through by the role."""
    monkeypatch.setattr(config, "JWT_REQUIRED_ROLE", ROLE)
    _rejected(_token(roles=[ROLE], tid=OTHER_TENANT))
    _rejected(_token(roles=[ROLE], aud="api://someone-else"))


@pytest.mark.parametrize("role", ["changeme", "CHANGEME"])
def test_a_placeholder_required_role_stops_startup(role):
    with pytest.raises(ValueError, match="JWT_REQUIRED_ROLE"):
        config.check_auth_settings("jwt", TENANT, AUDIENCE, role)


def test_a_real_required_role_is_accepted_at_startup():
    config.check_auth_settings("jwt", TENANT, AUDIENCE, ROLE)
    config.check_auth_settings("jwt", TENANT, AUDIENCE, "")


def _startup_warnings(monkeypatch, caplog, role: str) -> list[str]:
    from fastapi.testclient import TestClient

    from sme_chatbot.api import main

    monkeypatch.setattr(config, "AUTH_MODE", "jwt")
    monkeypatch.setattr(config, "JWT_TENANT_ID", TENANT)
    monkeypatch.setattr(config, "JWT_AUDIENCE", AUDIENCE)
    monkeypatch.setattr(config, "JWT_REQUIRED_ROLE", role)
    monkeypatch.setattr(config, "RETRIEVAL_WARMUP", "off")
    with caplog.at_level("WARNING", logger="sme_chatbot.api.main"), TestClient(main.create_app()):
        pass
    return [r.getMessage() for r in caplog.records if "JWT_REQUIRED_ROLE" in r.getMessage()]


def test_jwt_mode_without_a_required_role_warns_at_startup(monkeypatch, caplog):
    assert _startup_warnings(monkeypatch, caplog, "")


def test_jwt_mode_with_a_required_role_does_not_warn(monkeypatch, caplog):
    assert not _startup_warnings(monkeypatch, caplog, ROLE)


def test_a_token_signed_by_a_key_not_in_the_jwks_is_rejected(jwks):
    _rejected(_token(private=_PRIVATE_2, kid="k1"))


# ---------------------------------------------------------------------------
# Unknown kid: at most one forced key download per minimum interval
# ---------------------------------------------------------------------------


def test_junk_kids_do_not_download_the_keys_on_every_request(jwks):
    for i in range(20):
        _rejected(_token(kid=f"junk-{i}"))
    assert jwks.fetches == 1

    jwks.now += auth._JWKS_MIN_REFRESH_SECONDS
    for i in range(20):
        _rejected(_token(kid=f"junk-again-{i}"))
    assert jwks.fetches == 2


def test_a_rotated_key_is_picked_up_once_the_interval_has_passed(jwks):
    _identity(_token())
    jwks.keys = [_PUBLIC, _PUBLIC_2]
    rotated = _token(private=_PRIVATE_2, kid="k2")

    _rejected(rotated)
    jwks.now += auth._JWKS_MIN_REFRESH_SECONDS
    assert _identity(rotated).user_id == "caller-oid"
    assert jwks.fetches == 2


def test_the_cache_still_expires_after_its_ttl(jwks):
    _identity(_token())
    jwks.now += auth._JWKS_TTL_SECONDS + 1
    _identity(_token())
    assert jwks.fetches == 2


def test_concurrent_first_requests_share_one_download(jwks, monkeypatch):
    started = threading.Event()

    def _slow_fetch():
        started.set()
        time.sleep(0.2)
        jwks.fetches += 1
        return {"keys": [_PUBLIC]}

    monkeypatch.setattr(auth, "_fetch_jwks", _slow_fetch)
    token = _token()
    results = []
    threads = [threading.Thread(target=lambda: results.append(_identity(token).user_id)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert started.is_set()
    assert results == ["caller-oid"] * 8
    assert jwks.fetches == 1


# ---------------------------------------------------------------------------
# A slow or dead JWKS endpoint must not queue requests behind each other
# ---------------------------------------------------------------------------


def _run_concurrently(n, fn):
    outcomes = []
    threads = [threading.Thread(target=lambda: outcomes.append(fn())) for _ in range(n)]
    start = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return outcomes, time.perf_counter() - start


def test_a_failing_download_is_shared_not_repeated_one_after_another(jwks, monkeypatch):
    import httpx

    calls = []

    def _failing_fetch():
        calls.append(1)
        time.sleep(0.3)
        raise httpx.ConnectTimeout("jwks down")

    monkeypatch.setattr(auth, "_fetch_jwks", _failing_fetch)
    token = _token()

    def _call():
        try:
            _identity(token)
        except HTTPException as exc:
            return exc.status_code

    outcomes, elapsed = _run_concurrently(8, _call)

    assert outcomes == [401] * 8
    assert len(calls) == 1  # before: 8 downloads in a row, ~2.4 s
    assert elapsed < 1.0


def test_the_lock_is_free_while_the_download_runs(jwks, monkeypatch):
    release = threading.Event()
    started = threading.Event()

    def _blocked_fetch():
        started.set()
        release.wait(5)
        return {"keys": [_PUBLIC]}

    monkeypatch.setattr(auth, "_fetch_jwks", _blocked_fetch)
    thread = threading.Thread(target=lambda: _identity(_token()))
    thread.start()
    assert started.wait(5)
    try:
        assert auth._jwks_lock.acquire(timeout=1)  # what /health or any other thread needs
        auth._jwks_lock.release()
    finally:
        release.set()
        thread.join()


def test_a_failed_download_is_not_retried_before_the_minimum_interval(jwks, monkeypatch):
    import httpx

    attempts = []

    def _failing_fetch():
        attempts.append(1)
        raise httpx.ConnectError("jwks down")

    monkeypatch.setattr(auth, "_fetch_jwks", _failing_fetch)
    for _ in range(20):
        assert "signing keys" in _rejected(_token())
    assert len(attempts) == 1

    jwks.now += auth._JWKS_MIN_REFRESH_SECONDS
    _rejected(_token())
    assert len(attempts) == 2


def test_each_request_in_an_outage_gets_its_own_error(jwks, monkeypatch):
    """The remembered failure is raised as a new exception each time, so its traceback cannot
    grow request after request (before: one shared object, 2 frames longer on every raise)."""
    import httpx

    def _failing_fetch():
        raise httpx.ConnectError("jwks down")

    monkeypatch.setattr(auth, "_fetch_jwks", _failing_fetch)
    with pytest.raises(httpx.ConnectError):
        auth._get_jwks()  # the attempt itself: its own exception

    raised = []
    for _ in range(5):  # inside the backoff: the remembered failure
        with pytest.raises(httpx.TransportError) as exc:
            auth._get_jwks()
        raised.append(exc.value)

    assert len({id(e) for e in raised}) == 5
    assert len({len(traceback.extract_tb(e.__traceback__)) for e in raised}) == 1
    assert all("ConnectError: jwks down" in str(e) for e in raised)


def test_requests_waiting_on_a_failed_download_each_get_their_own_error(jwks, monkeypatch):
    """Threads waiting on another thread's download don't re-raise its exception object."""
    import httpx

    started = threading.Event()
    release = threading.Event()

    def _failing_fetch():
        started.set()
        release.wait(5)
        raise httpx.ConnectTimeout("jwks down")

    monkeypatch.setattr(auth, "_fetch_jwks", _failing_fetch)
    raised = []

    def _call():
        try:
            auth._get_jwks()
        except httpx.HTTPError as exc:
            raised.append(exc)

    leader = threading.Thread(target=_call)
    leader.start()
    assert started.wait(5)
    followers = [threading.Thread(target=_call) for _ in range(4)]
    for t in followers:
        t.start()
    time.sleep(0.2)  # let the followers reach the leader's pending download
    release.set()
    for t in [leader, *followers]:
        t.join(5)

    assert len(raised) == 5
    assert len({id(e) for e in raised}) == 5
    assert sum(isinstance(e, httpx.ConnectTimeout) for e in raised) == 1  # the leader's own
    assert all("ConnectTimeout: jwks down" in str(e) for e in raised if not isinstance(e, httpx.ConnectTimeout))


@pytest.mark.parametrize(
    "body",
    ["<html>502 Bad Gateway</html>", "[]", '{"not_keys": 1}', '{"keys": "nope"}', '{"keys": [null]}', '{"keys": [1]}'],
)
def test_a_jwks_response_that_is_not_a_key_set_is_a_401(jwks, monkeypatch, body):
    """The downloading request gets a 401 like the requests waiting on it, never a 500."""
    import httpx

    monkeypatch.setattr(auth, "_fetch_jwks", _real_fetch_jwks)
    monkeypatch.setattr(
        auth.httpx,
        "get",
        lambda url, timeout: httpx.Response(200, text=body, request=httpx.Request("GET", url)),
    )

    assert "signing keys" in _rejected(_token())  # the download itself
    assert "signing keys" in _rejected(_token())  # inside the backoff: the remembered failure


def _serve_body(monkeypatch, body: str, gate: threading.Event | None = None):
    """The real ``_fetch_jwks`` against a JWKS endpoint answering 200 with ``body``."""
    import httpx

    def _get(url, timeout):
        if gate is not None:
            gate.wait(5)
        return httpx.Response(200, text=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(auth, "_fetch_jwks", _real_fetch_jwks)
    monkeypatch.setattr(auth.httpx, "get", _get)


def test_a_bad_jwks_body_raises_a_complete_httpx_error(monkeypatch):
    """``request`` is set like on any httpx.HTTPError, and the parser's text is not in the message."""
    import httpx

    _serve_body(monkeypatch, "<html>oops</html>")
    with pytest.raises(httpx.DecodingError) as exc:
        auth._fetch_jwks()
    assert exc.value.request.url.host == "login.microsoftonline.com"
    assert str(exc.value) == "JWKS response is not JSON"
    assert "Expecting value" in str(exc.value.__cause__)


def test_the_caller_gets_a_fixed_401_text(jwks, monkeypatch):
    _serve_body(monkeypatch, "<html>oops</html>")
    assert _rejected(_token()) == "Could not fetch signing keys"


def test_requests_waiting_on_a_bad_jwks_body_also_get_a_401(jwks, monkeypatch):
    gate = threading.Event()
    _serve_body(monkeypatch, '{"keys": [null]}', gate)
    token = _token()

    def _call():
        try:
            _identity(token)
        except HTTPException as exc:
            return exc.status_code

    threads_done = []
    worker = threading.Thread(target=lambda: threads_done.extend(_run_concurrently(5, _call)[0]))
    worker.start()
    time.sleep(0.2)  # all five reach the download: one leads, four wait on it
    gate.set()
    worker.join(10)
    assert threads_done == [401] * 5


def test_a_failed_refresh_keeps_serving_the_cached_keys(jwks, monkeypatch):
    """When the TTL runs out during an upstream glitch, valid tokens are still accepted, by the
    request that tried the refresh and by the ones waiting on it."""
    import httpx

    assert _identity(_token()).user_id == "caller-oid"  # keys cached
    jwks.now += auth._JWKS_TTL_SECONDS + 1
    gate = threading.Event()

    def _failing_fetch():
        gate.wait(5)
        raise httpx.ConnectError("jwks down")

    monkeypatch.setattr(auth, "_fetch_jwks", _failing_fetch)
    token = _token()
    outcomes = []
    worker = threading.Thread(target=lambda: outcomes.extend(_run_concurrently(5, lambda: _identity(token).user_id)[0]))
    worker.start()
    time.sleep(0.2)
    gate.set()
    worker.join(10)
    assert outcomes == ["caller-oid"] * 5


def test_an_outage_logs_one_traceback_not_one_per_request(jwks, monkeypatch, caplog):
    import httpx

    monkeypatch.setattr(auth, "_fetch_jwks", lambda: (_ for _ in ()).throw(httpx.ConnectError("down")))
    with caplog.at_level("WARNING", logger=auth.__name__):
        for _ in range(10):
            _rejected(_token())
    records = [r for r in caplog.records if r.name == auth.__name__]
    assert len(records) == 10
    assert sum(r.exc_info is not None for r in records) == 1  # the request that downloaded


def test_the_keys_are_picked_up_once_the_endpoint_recovers(jwks, monkeypatch):
    import httpx

    healthy = auth._fetch_jwks
    monkeypatch.setattr(auth, "_fetch_jwks", lambda: (_ for _ in ()).throw(httpx.ConnectError("down")))
    _rejected(_token())

    monkeypatch.setattr(auth, "_fetch_jwks", healthy)
    jwks.now += auth._JWKS_MIN_REFRESH_SECONDS
    assert _identity(_token()).user_id == "caller-oid"
