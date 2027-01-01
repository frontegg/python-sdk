"""Public key refresh and backoff, for the sync and async identity clients."""
import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from frontegg.common import (
    FronteggAsyncAuthenticator,
    FronteggAuthenticator,
    IdentityAsyncClientMixin,
    IdentityClientMixin,
)
from frontegg.common.clients.types import AuthHeaderType
from frontegg.helpers import public_key_cache
from frontegg.helpers.exceptions import UnauthenticatedException, UnauthorizedException
from tests.conftest import create_key_set


def _create_key_pair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return key, public_pem.decode()


OLD_PRIVATE_KEY, OLD_PUBLIC_KEY = _create_key_pair()
NEW_PRIVATE_KEY, NEW_PUBLIC_KEY = _create_key_pair()
UNKNOWN_PRIVATE_KEY, _ = _create_key_pair()


def _create_token(private_key, expires_in=3600, kid="vendor"):
    payload = {"sub": "user-123", "type": "userToken", "roles": ["viewer"], "exp": int(time.time()) + expires_in}
    return jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": kid} if kid else None)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class _KeyEndpoint:
    def __init__(self):
        self.key_set = create_key_set(OLD_PUBLIC_KEY)
        self.error = None
        self.calls = 0

    def respond(self):
        self.calls += 1
        if self.error:
            raise self.error
        return self.key_set


class _SyncDriver:
    def __init__(self, endpoint):
        self.client = IdentityClientMixin(FronteggAuthenticator("client", "secret"))

        def fetch():
            time.sleep(0.01)
            return endpoint.respond()

        self.client.fetch_key_set = fetch

    def validate(self, token, options=None):
        return self.client.validate_identity_on_token(token, options, AuthHeaderType.JWT.value)

    def decode(self, token, verify=True):
        return self.client.decode_jwt("Bearer " + token, verify)

    def validate_concurrently(self, token, count):
        barrier = threading.Barrier(count)

        def run():
            barrier.wait()
            try:
                return self.validate(token)
            except UnauthenticatedException as error:
                return error

        with ThreadPoolExecutor(count) as executor:
            futures = [executor.submit(run) for _ in range(count)]
            return [future.result() for future in futures]


class _AsyncDriver:
    def __init__(self, endpoint):
        self.client = IdentityAsyncClientMixin(FronteggAsyncAuthenticator("client", "secret"))

        async def fetch():
            await asyncio.sleep(0.01)
            return endpoint.respond()

        self.client.fetch_key_set = fetch

    def validate(self, token, options=None):
        return asyncio.run(self.client.validate_identity_on_token(token, options, AuthHeaderType.JWT.value))

    def decode(self, token, verify=True):
        return asyncio.run(self.client.decode_jwt("Bearer " + token, verify))

    def validate_concurrently(self, token, count):
        async def run_all():
            calls = [
                self.client.validate_identity_on_token(token, None, AuthHeaderType.JWT.value) for _ in range(count)
            ]
            return await asyncio.gather(*calls, return_exceptions=True)

        return asyncio.run(run_all())


@pytest.fixture
def clock(monkeypatch):
    fake_clock = _Clock()
    monkeypatch.setattr(public_key_cache, "time", fake_clock)
    monkeypatch.setattr(public_key_cache.random, "uniform", lambda low, high: high)
    return fake_clock


@pytest.fixture
def endpoint():
    return _KeyEndpoint()


@pytest.fixture(params=[_SyncDriver, _AsyncDriver], ids=["sync", "async"])
def driver(request, clock, endpoint, fake_vendor_session, fake_async_vendor_session):
    return request.param(endpoint)


@pytest.fixture
def replaced_key(driver, clock, endpoint):
    driver.validate(_create_token(OLD_PRIVATE_KEY))
    endpoint.key_set = create_key_set(NEW_PUBLIC_KEY)
    clock.now += 30


def test_accepts_token_signed_with_new_key(driver, endpoint, replaced_key):
    assert driver.validate(_create_token(NEW_PRIVATE_KEY))["sub"] == "user-123"
    assert endpoint.calls == 2


def test_decode_jwt_accepts_token_signed_with_new_key(driver, endpoint, replaced_key):
    assert driver.decode(_create_token(NEW_PRIVATE_KEY))["sub"] == "user-123"
    assert endpoint.calls == 2


def test_decode_jwt_still_raises_invalid_signature_for_unknown_key(driver, replaced_key):
    with pytest.raises(jwt.InvalidSignatureError):
        driver.decode(_create_token(UNKNOWN_PRIVATE_KEY))


def test_concurrent_bad_signatures_fetch_once_per_cooldown(driver, clock, endpoint):
    driver.validate(_create_token(OLD_PRIVATE_KEY))
    bad_token = _create_token(UNKNOWN_PRIVATE_KEY)

    driver.validate_concurrently(bad_token, 100)
    assert endpoint.calls == 1

    clock.now += 30
    results = driver.validate_concurrently(bad_token, 100)
    driver.validate_concurrently(bad_token, 100)

    assert endpoint.calls == 2
    assert all(isinstance(result, UnauthenticatedException) for result in results)


def test_concurrent_requests_share_first_fetch(driver, endpoint):
    results = driver.validate_concurrently(_create_token(OLD_PRIVATE_KEY), 20)

    assert endpoint.calls == 1
    assert all(result["sub"] == "user-123" for result in results)


@pytest.mark.parametrize(
    "token, options, error",
    [
        (_create_token(OLD_PRIVATE_KEY, expires_in=-10), None, jwt.ExpiredSignatureError),
        ("not-a-token", None, UnauthenticatedException),
        (_create_token(OLD_PRIVATE_KEY), {"roles": ["admin"]}, UnauthorizedException),
    ],
    ids=["expired", "malformed", "missing-role"],
)
def test_other_failures_do_not_refresh(driver, endpoint, replaced_key, token, options, error):
    with pytest.raises(error):
        driver.validate(token, options)
    assert endpoint.calls == 1


@pytest.mark.parametrize(
    "error, key_set",
    [
        (RuntimeError("HTTP 500"), None),
        (None, {}),
        (None, {"keys": []}),
        (None, {"keys": [{"kty": "RSA", "kid": "vendor"}]}),
    ],
    ids=["error", "no-key-set", "empty-key-set", "malformed-key"],
)
def test_failed_refresh_keeps_last_good_key(driver, clock, endpoint, replaced_key, error, key_set):
    endpoint.error = error
    endpoint.key_set = key_set
    new_token = _create_token(NEW_PRIVATE_KEY)

    for _ in range(2):
        with pytest.raises(UnauthenticatedException):
            driver.validate(new_token)
    assert driver.validate(_create_token(OLD_PRIVATE_KEY))["sub"] == "user-123"
    assert endpoint.calls == 2

    endpoint.error = None
    endpoint.key_set = create_key_set(NEW_PUBLIC_KEY)
    clock.now += 1
    assert driver.validate(new_token)["sub"] == "user-123"


def test_first_fetch_failures_back_off_up_to_30_seconds(driver, clock, endpoint):
    endpoint.error = RuntimeError("HTTP 500")
    token = _create_token(OLD_PRIVATE_KEY)

    def assert_rejected(expected_calls):
        with pytest.raises(UnauthenticatedException):
            driver.validate(token)
        assert endpoint.calls == expected_calls

    assert_rejected(1)
    for attempt, delay in enumerate([1, 2, 4, 8, 16, 30, 30], start=1):
        clock.now += delay - 0.5
        assert_rejected(attempt)
        clock.now += 0.5
        assert_rejected(attempt + 1)

    endpoint.error = None
    clock.now += 30
    assert driver.validate(token)["sub"] == "user-123"


def test_decode_jwt_without_any_key(driver, endpoint):
    endpoint.error = RuntimeError("HTTP 500")
    token = _create_token(OLD_PRIVATE_KEY)

    with pytest.raises(UnauthenticatedException):
        driver.decode(token)
    assert driver.decode(token, verify=False)["sub"] == "user-123"


@pytest.mark.parametrize(
    "old_kid, new_kid, token_kid",
    [("vendor", "vendor", "vendor"), ("old", "vendor", "vendor"), ("old", "new", "vendor"), ("old", "new", None)],
    ids=["same-kid", "different-kids", "unknown-kid", "token-without-kid"],
)
def test_accepts_any_published_key(driver, endpoint, old_kid, new_kid, token_kid):
    endpoint.key_set = create_key_set(OLD_PUBLIC_KEY, NEW_PUBLIC_KEY, kids=[old_kid, new_kid])
    token = _create_token(NEW_PRIVATE_KEY, kid=token_kid)

    assert driver.validate(token)["sub"] == "user-123"
    assert driver.decode(token)["sub"] == "user-123"
    assert endpoint.calls == 1


def test_ignores_keys_that_cannot_verify_rs256(driver, endpoint):
    unusable_keys = [{"kty": "AKP", "alg": "ML-DSA-65"}, {"kty": "RSA", "use": "enc"}]
    endpoint.key_set["keys"] = unusable_keys + endpoint.key_set["keys"]

    assert driver.validate(_create_token(OLD_PRIVATE_KEY))["sub"] == "user-123"


@pytest.mark.parametrize("malformed_key", [{}, {"n": "%", "e": "AQAB"}, {"n": 1, "e": 1}])
def test_uses_the_valid_keys_when_another_key_is_malformed(driver, endpoint, malformed_key):
    endpoint.key_set["keys"].insert(0, {"kty": "RSA", "kid": "vendor", **malformed_key})

    assert driver.validate(_create_token(OLD_PRIVATE_KEY))["sub"] == "user-123"


def test_removed_key_is_rejected_when_the_keys_expire(driver, clock, endpoint):
    old_token = _create_token(OLD_PRIVATE_KEY)
    endpoint.key_set = create_key_set(OLD_PUBLIC_KEY, NEW_PUBLIC_KEY)
    driver.validate(old_token)
    endpoint.key_set = create_key_set(NEW_PUBLIC_KEY)

    clock.now += 299
    driver.validate(old_token)
    assert endpoint.calls == 1

    clock.now += 1
    with pytest.raises(UnauthenticatedException):
        driver.validate(old_token)
    assert endpoint.calls == 2


def test_expired_keys_are_reloaded_once_and_kept_on_failure(driver, clock, endpoint):
    token = _create_token(OLD_PRIVATE_KEY)
    driver.validate(token)
    endpoint.error = RuntimeError("HTTP 500")
    clock.now += 300

    results = driver.validate_concurrently(token, 20)
    assert all(result["sub"] == "user-123" for result in results)
    assert endpoint.calls == 2
