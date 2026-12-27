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


class RateLimitExceededError(DomainError):
    """Raised when a tenant exceeds its token-bucket rate limit."""

    def __init__(self, retry_after_seconds: int) -> None:
        self.retry_after_seconds = max(1, retry_after_seconds)
        super().__init__(f"Rate limit exceeded; retry after {self.retry_after_seconds}s")


class RateLimiterUnavailableError(DomainError):
    """Raised when the rate-limiter backend is unreachable (fail-closed)."""


class InvalidPaginationCursorError(DomainError):
    """Raised when a statement pagination cursor is malformed."""
