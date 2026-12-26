from __future__ import annotations

import base64
import binascii
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

from asyncpg.exceptions import UndefinedTableError
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.application.ports import KeyUsageCounterPort
from app.domain.exceptions import (
    InvalidCiphertextError,
    KeyRotationRequiredError,
    KeySequenceMissingError,
    UnknownKeyIdError,
)

KID_PATTERN = re.compile(r"^[a-z0-9_]{1,32}$")
NONCE_BYTES = 12
GCM_TAG_BYTES = 16
AES_256_KEY_BYTES = 32
MAX_KEY_AGE = timedelta(days=90)


def validate_kid(kid: str) -> str:
    """Validate key ID against strict identifier allowlist before SQL regclass resolution."""
    if not KID_PATTERN.fullmatch(kid):
        raise UnknownKeyIdError(f"Invalid key ID format: {kid!r}")
    return kid


def decode_aes256_key(key_b64: str) -> bytes:
    """Decode a base64-encoded AES-256 key and enforce exact 32-byte length."""
    try:
        raw = base64.b64decode(key_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Invalid base64 encoding for AES-256 key") from exc
    if len(raw) != AES_256_KEY_BYTES:
        raise ValueError(f"AES-256 key must be exactly {AES_256_KEY_BYTES} bytes, got {len(raw)}")
    return raw


class PgKeyUsageCounter:
    """Atomic cross-worker key-usage counter backed by per-kid PostgreSQL sequences."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def reserve_invocation(self, *, kid: str) -> int:
        """Reserve one invocation in a dedicated committed DB transaction before encryption."""
        safe_kid = validate_kid(kid)
        seq_name = f"ledgerguard.webhook_key_usage_seq_{safe_kid}"

        try:
            async with self._engine.connect() as conn, conn.begin():
                result = await conn.execute(
                    text("SELECT pg_catalog.nextval(CAST(:seq_name AS regclass))"),
                    {"seq_name": seq_name},
                )
                value = result.scalar_one()
                return int(value)
        except DBAPIError as exc:
            orig = exc.orig
            sqlstate = getattr(orig, "sqlstate", None)
            if sqlstate == "2200H":
                raise KeyRotationRequiredError(
                    f"Key '{safe_kid}' exceeded 1,000,000 invocation limit"
                ) from exc
            if isinstance(orig, UndefinedTableError) or sqlstate == "42P01":
                raise KeySequenceMissingError(
                    f"Usage sequence missing for key '{safe_kid}'"
                ) from exc
            raise


class ApiWebhookEncryptor:
    """API-process encryptor holding ONLY the active encryption key (no historical keyring)."""

    def __init__(
        self,
        *,
        active_kid: str,
        active_key_b64: str,
        activated_at: datetime,
        counter: KeyUsageCounterPort,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._active_kid = validate_kid(active_kid)
        self._aesgcm = AESGCM(decode_aes256_key(active_key_b64))
        if activated_at.tzinfo is None:
            raise ValueError("activated_at must be timezone-aware UTC datetime")
        self._activated_at = activated_at
        self._counter = counter
        self._now_fn = now_fn

    def _current_utc(self) -> datetime:
        if self._now_fn is not None:
            return self._now_fn()
        return datetime.now(UTC)

    async def encrypt_secret(self, *, tenant_id: UUID, plaintext: str) -> tuple[str, str]:
        """Reserve sequence invocation, enforce 90-day policy, and encrypt with AES-256-GCM."""
        if self._current_utc() - self._activated_at >= MAX_KEY_AGE:
            raise KeyRotationRequiredError(
                f"Key '{self._active_kid}' exceeded 90-day rotation age limit"
            )

        await self._counter.reserve_invocation(kid=self._active_kid)

        nonce = os.urandom(NONCE_BYTES)
        aad = f"{tenant_id}:{self._active_kid}".encode()
        ct_and_tag = self._aesgcm.encrypt(nonce, plaintext.encode("utf-8"), aad)
        encoded = base64.b64encode(nonce + ct_and_tag).decode("ascii")
        return encoded, self._active_kid


class WorkerWebhookDecryptor:
    """Worker/rotation decryptor holding historical keyring for AES-256-GCM decryption."""

    def __init__(self, *, keys_b64: dict[str, str]) -> None:
        self._ciphers: dict[str, AESGCM] = {
            validate_kid(kid): AESGCM(decode_aes256_key(key_b64))
            for kid, key_b64 in keys_b64.items()
        }

    def decrypt_secret(self, *, tenant_id: UUID, ciphertext: str, kid: str) -> str:
        """Decrypt tenant-bound AES-256-GCM ciphertext using the specified kid."""
        if kid not in self._ciphers:
            raise UnknownKeyIdError(f"Unknown webhook encryption key ID: {kid!r}")

        try:
            raw = base64.b64decode(ciphertext, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise InvalidCiphertextError("Malformed base64 webhook ciphertext") from exc

        if len(raw) < NONCE_BYTES + GCM_TAG_BYTES:
            raise InvalidCiphertextError("Webhook ciphertext is shorter than nonce + GCM tag")

        nonce = raw[:NONCE_BYTES]
        ct_and_tag = raw[NONCE_BYTES:]
        aad = f"{tenant_id}:{kid}".encode()

        try:
            plaintext_bytes = self._ciphers[kid].decrypt(nonce, ct_and_tag, aad)
        except InvalidTag as exc:
            raise InvalidCiphertextError("Webhook ciphertext authentication failed") from exc

        return plaintext_bytes.decode("utf-8")


class WebhookKeyRotationTool:
    """Controlled key-rotation utility authorized for both old-key decrypt and new-key encrypt."""

    def __init__(
        self,
        *,
        decryptor: WorkerWebhookDecryptor,
        encryptor: ApiWebhookEncryptor,
    ) -> None:
        self._decryptor = decryptor
        self._encryptor = encryptor

    async def rotate_secret(
        self,
        *,
        tenant_id: UUID,
        old_ciphertext: str,
        old_kid: str,
    ) -> tuple[str, str]:
        """Decrypt using historical kid and re-encrypt using active kid + fresh reservation."""
        plaintext = self._decryptor.decrypt_secret(
            tenant_id=tenant_id,
            ciphertext=old_ciphertext,
            kid=old_kid,
        )
        return await self._encryptor.encrypt_secret(tenant_id=tenant_id, plaintext=plaintext)
