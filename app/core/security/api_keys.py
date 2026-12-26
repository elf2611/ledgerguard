from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass

API_KEY_SCHEME_PREFIX = "lg_live_"
KEY_LOOKUP_PREFIX_LENGTH = 16
MIN_API_KEY_LENGTH = 24


@dataclass(frozen=True, slots=True)
class GeneratedApiKey:
    """One-time generated API key bundle; raw_key must never be persisted or logged."""

    raw_key: str
    key_prefix: str
    key_hash: str


def hash_api_key(raw_key: str) -> str:
    """Compute SHA-256 hex digest of a raw API key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def extract_key_prefix(raw_key: str) -> str | None:
    """Return the non-secret lookup prefix if the key matches lg_live_ format, else None."""
    if not raw_key.startswith(API_KEY_SCHEME_PREFIX) or len(raw_key) < MIN_API_KEY_LENGTH:
        return None
    return raw_key[:KEY_LOOKUP_PREFIX_LENGTH]


def generate_api_key() -> GeneratedApiKey:
    """Generate a high-entropy lg_live_ API key, lookup prefix, and SHA-256 digest."""
    token = secrets.token_urlsafe(32)
    raw_key = f"{API_KEY_SCHEME_PREFIX}{token}"
    return GeneratedApiKey(
        raw_key=raw_key,
        key_prefix=raw_key[:KEY_LOOKUP_PREFIX_LENGTH],
        key_hash=hash_api_key(raw_key),
    )


def verify_api_key_digest(raw_key: str, stored_hash: str) -> bool:
    """Verify a raw API key against a stored SHA-256 digest in constant time."""
    if extract_key_prefix(raw_key) is None:
        return False
    computed = hash_api_key(raw_key)
    return hmac.compare_digest(computed, stored_hash)
