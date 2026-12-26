from __future__ import annotations


class DomainError(Exception):
    """Base exception for pure financial domain invariant violations."""


class InsufficientFundsError(DomainError):
    """Raised when available balance cannot cover a debit or hold."""


class InvalidStateTransitionError(DomainError):
    """Raised on illegal payment-chain or outbox state transitions."""


class CurrencyMismatchError(DomainError):
    """Raised when accounts or journal lines mix currencies."""
