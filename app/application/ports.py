from __future__ import annotations

from typing import Protocol
from uuid import UUID


class UnitOfWorkPort(Protocol):
    """Abstract transactional boundary implemented by infrastructure adapters."""

    async def __aenter__(self) -> UnitOfWorkPort: ...

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class SecretCipherPort(Protocol):
    """Abstract AEAD cipher port for tenant webhook secrets."""

    def encrypt(self, *, tenant_id: UUID, plaintext: str) -> tuple[str, str]: ...

    def decrypt(self, *, tenant_id: UUID, ciphertext: str, kid: str) -> str: ...


class WebhookGatewayPort(Protocol):
    """Abstract SSRF-safe outbound HTTP webhook delivery port."""

    async def deliver(
        self,
        *,
        url: str,
        payload_bytes: bytes,
        headers: dict[str, str],
    ) -> int: ...
