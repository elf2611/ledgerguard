from __future__ import annotations

import hashlib

from app.core.security.api_keys import (
    API_KEY_SCHEME_PREFIX,
    KEY_LOOKUP_PREFIX_LENGTH,
    extract_key_prefix,
    generate_api_key,
    hash_api_key,
    verify_api_key_digest,
)


def test_generate_api_key_format_entropy_and_hash() -> None:
    k1 = generate_api_key()
    k2 = generate_api_key()

    assert k1.raw_key.startswith(API_KEY_SCHEME_PREFIX)
    assert len(k1.raw_key) >= 48
    assert k1.key_prefix == k1.raw_key[:KEY_LOOKUP_PREFIX_LENGTH]
    assert len(k1.key_hash) == 64
    assert k1.key_hash == hashlib.sha256(k1.raw_key.encode("utf-8")).hexdigest()
    assert k1.raw_key != k2.raw_key
    assert k1.key_hash != k2.key_hash


def test_extract_key_prefix_and_constant_time_verification() -> None:
    generated = generate_api_key()

    assert extract_key_prefix(generated.raw_key) == generated.key_prefix
    assert extract_key_prefix("bad_prefix_1234567890123456") is None
    assert extract_key_prefix("lg_live_short") is None

    assert verify_api_key_digest(generated.raw_key, generated.key_hash) is True
    assert verify_api_key_digest(generated.raw_key + "x", generated.key_hash) is False
    assert verify_api_key_digest("lg_live_short", hash_api_key("lg_live_short")) is False
