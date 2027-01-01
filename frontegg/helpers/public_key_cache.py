import random
import time
from typing import List, NamedTuple, Optional

import jwt
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from jwt.algorithms import RSAAlgorithm

from frontegg.helpers.logger import logger

KEYS_LIFETIME_SECONDS = 5 * 60
REFRESH_COOLDOWN_SECONDS = 30
INITIAL_FAILURE_DELAY_SECONDS = 1
MAX_FAILURE_DELAY_SECONDS = 30


class PublicKey(NamedTuple):
    kid: Optional[str]
    pem: str


def parse_key_set(key_set: dict) -> List[PublicKey]:
    """Malformed keys are skipped, so that they do not block the valid ones."""
    public_keys = []
    for key in key_set['keys']:
        if key.get('kty') != 'RSA' or key.get('use') == 'enc':
            continue
        try:
            public_keys.append(PublicKey(key.get('kid'), _to_pem(key)))
        except Exception as e:
            logger.warning('skipping a malformed public key, ' + str(e))

    if not public_keys:
        raise ValueError('the response has no usable public keys')
    return public_keys


def _to_pem(json_web_key: dict) -> str:
    public_key = RSAAlgorithm.from_jwk(json_web_key)
    return public_key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()


def select_public_keys(public_keys: List[PublicKey], token: str) -> List[PublicKey]:
    """Returns every key when none has the key id of the token."""
    token_key_id = _get_key_id(token)
    matching_keys = [key for key in public_keys if token_key_id and key.kid == token_key_id]
    return matching_keys or public_keys


def _get_key_id(token: str) -> Optional[str]:
    try:
        return jwt.get_unverified_header(token).get('kid')
    except jwt.InvalidTokenError:
        return None


class PublicKeyCache:
    """Holds the last good public keys and decides when the next fetch is allowed."""

    def __init__(self):
        self.keys: List[PublicKey] = []
        self.__expires_at = 0.0
        self.__next_fetch_at = 0.0
        self.__consecutive_failures = 0

    def is_expired(self) -> bool:
        return time.monotonic() >= self.__expires_at

    def can_fetch(self) -> bool:
        return time.monotonic() >= self.__next_fetch_at

    def store(self, key_set: dict) -> None:
        self.keys = parse_key_set(key_set)
        self.__consecutive_failures = 0
        self.__expires_at = time.monotonic() + KEYS_LIFETIME_SECONDS
        self.__next_fetch_at = time.monotonic() + REFRESH_COOLDOWN_SECONDS

    def record_failure(self) -> None:
        delay = min(INITIAL_FAILURE_DELAY_SECONDS * 2 ** self.__consecutive_failures, MAX_FAILURE_DELAY_SECONDS)
        jitter_ratio = random.uniform(0.5, 1)
        self.__consecutive_failures += 1
        self.__next_fetch_at = time.monotonic() + delay * jitter_ratio
