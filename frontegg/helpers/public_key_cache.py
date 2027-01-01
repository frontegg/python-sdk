import random
import time
from typing import Optional

from cryptography.hazmat.primitives.serialization import load_pem_public_key

REFRESH_COOLDOWN_SECONDS = 30
INITIAL_FAILURE_DELAY_SECONDS = 1
MAX_FAILURE_DELAY_SECONDS = 30


class PublicKeyCache:
    """Holds the last good public key and decides when the next fetch is allowed."""

    def __init__(self):
        self.key: Optional[str] = None
        self.__next_fetch_at = 0.0
        self.__consecutive_failures = 0

    def can_fetch(self) -> bool:
        return time.monotonic() >= self.__next_fetch_at

    def store(self, key: Optional[str]) -> None:
        if not key:
            raise ValueError('public key is missing from the response')
        load_pem_public_key(key.encode())

        self.key = key
        self.__consecutive_failures = 0
        self.__next_fetch_at = time.monotonic() + REFRESH_COOLDOWN_SECONDS

    def record_failure(self) -> None:
        delay = min(INITIAL_FAILURE_DELAY_SECONDS * 2 ** self.__consecutive_failures, MAX_FAILURE_DELAY_SECONDS)
        jitter_ratio = random.uniform(0.5, 1)
        self.__consecutive_failures += 1
        self.__next_fetch_at = time.monotonic() + delay * jitter_ratio
