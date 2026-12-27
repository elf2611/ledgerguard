from __future__ import annotations


class DomainError(Exception):
    """Base exception for pure financial domain invariant violations."""


class InsufficientFundsError(DomainError):
    """Raised when available balance cannot cover a debit or hold."""


class InvalidStateTransitionError(DomainError):
    """Raised on illegal payment-chain or outbox state transitions."""


class CurrencyMismatchError(DomainError):
    """Raised when accounts or journal lines mix currencies."""


class WebhookCipherError(DomainError):
    """Base exception for webhook secret encryption/decryption failures."""


class KeyRotationRequiredError(WebhookCipherError):
    """Raised when an encryption key reaches its 1,000,000 invocation or 90-day limit."""


class KeySequenceMissingError(WebhookCipherError):
    """Raised when the PostgreSQL usage sequence for an active kid does not exist."""


class UnknownKeyIdError(WebhookCipherError):
    """Raised when decryption is requested for an unknown key ID."""


class InvalidCiphertextError(WebhookCipherError):
    """Raised when ciphertext is malformed or AES-GCM authentication fails."""


class AuthenticationError(DomainError):
    """Raised when API-key authentication fails."""


class AuthorizationError(DomainError):
    """Raised when an authenticated key lacks the required scope."""


class CannotRevokeLastAdminKeyError(DomainError):
    """Raised when revoking an admin key would leave a tenant without an active admin key."""


class ResourceNotFoundError(DomainError):
    """Raised when a tenant-scoped resource does not exist."""
