from __future__ import annotations

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.domain.exceptions import (
    AuthenticationError,
    AuthorizationError,
    CannotRevokeLastAdminKeyError,
    CurrencyMismatchError,
    DomainError,
    IdempotencyConflictError,
    IdempotencyInProgressError,
    IncompatibleNormalSideError,
    InsufficientFundsError,
    InvalidExternalReferenceError,
    InvalidPaymentChainError,
    InvalidStateTransitionError,
    InvalidTransferAmountError,
    MissingIdempotencyKeyError,
    RateLimiterUnavailableError,
    RateLimitExceededError,
    ResourceNotFoundError,
    SameAccountTransferError,
    TransactionRetryExhaustedError,
)


def _error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Map pure domain exceptions to deterministic HTTP status codes and envelopes."""

    @app.exception_handler(AuthenticationError)
    async def handle_auth_error(_request: Request, exc: AuthenticationError) -> JSONResponse:
        return _error_response(status.HTTP_401_UNAUTHORIZED, "UNAUTHORIZED", str(exc))

    @app.exception_handler(AuthorizationError)
    async def handle_authz_error(_request: Request, exc: AuthorizationError) -> JSONResponse:
        return _error_response(status.HTTP_403_FORBIDDEN, "FORBIDDEN", str(exc))

    @app.exception_handler(ResourceNotFoundError)
    async def handle_not_found(_request: Request, exc: ResourceNotFoundError) -> JSONResponse:
        return _error_response(status.HTTP_404_NOT_FOUND, "NOT_FOUND", str(exc))

    @app.exception_handler(CannotRevokeLastAdminKeyError)
    async def handle_last_admin(
        _request: Request, exc: CannotRevokeLastAdminKeyError
    ) -> JSONResponse:
        return _error_response(status.HTTP_409_CONFLICT, "LAST_ADMIN_KEY", str(exc))

    @app.exception_handler(InvalidStateTransitionError)
    async def handle_invalid_state(
        _request: Request, exc: InvalidStateTransitionError
    ) -> JSONResponse:
        return _error_response(status.HTTP_409_CONFLICT, "INVALID_STATE", str(exc))

    @app.exception_handler(IdempotencyConflictError)
    async def handle_idempotency_conflict(
        _request: Request, exc: IdempotencyConflictError
    ) -> JSONResponse:
        return _error_response(status.HTTP_409_CONFLICT, "IDEMPOTENCY_CONFLICT", str(exc))

    @app.exception_handler(IdempotencyInProgressError)
    async def handle_idempotency_in_progress(
        _request: Request, exc: IdempotencyInProgressError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            headers={"Retry-After": str(exc.retry_after_seconds)},
            content={"error": {"code": "IDEMPOTENCY_IN_PROGRESS", "message": str(exc)}},
        )

    @app.exception_handler(MissingIdempotencyKeyError)
    async def handle_missing_idempotency_key(
        _request: Request, exc: MissingIdempotencyKeyError
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "MISSING_IDEMPOTENCY_KEY", str(exc)
        )

    @app.exception_handler(SameAccountTransferError)
    async def handle_same_account(_request: Request, exc: SameAccountTransferError) -> JSONResponse:
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "SAME_ACCOUNT_TRANSFER", str(exc)
        )

    @app.exception_handler(IncompatibleNormalSideError)
    async def handle_incompatible_normal_side(
        _request: Request, exc: IncompatibleNormalSideError
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "INCOMPATIBLE_NORMAL_SIDE", str(exc)
        )

    @app.exception_handler(InvalidTransferAmountError)
    async def handle_invalid_transfer_amount(
        _request: Request, exc: InvalidTransferAmountError
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "INVALID_TRANSFER_AMOUNT", str(exc)
        )

    @app.exception_handler(InvalidPaymentChainError)
    async def handle_invalid_payment_chain(
        _request: Request, exc: InvalidPaymentChainError
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "INVALID_PAYMENT_CHAIN", str(exc)
        )

    @app.exception_handler(InvalidExternalReferenceError)
    async def handle_invalid_external_reference(
        _request: Request, exc: InvalidExternalReferenceError
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "INVALID_EXTERNAL_REFERENCE", str(exc)
        )

    @app.exception_handler(InsufficientFundsError)
    async def handle_insufficient_funds(
        _request: Request, exc: InsufficientFundsError
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "INSUFFICIENT_FUNDS", str(exc)
        )

    @app.exception_handler(CurrencyMismatchError)
    async def handle_currency_mismatch(
        _request: Request, exc: CurrencyMismatchError
    ) -> JSONResponse:
        return _error_response(status.HTTP_422_UNPROCESSABLE_CONTENT, "CURRENCY_MISMATCH", str(exc))

    @app.exception_handler(RateLimitExceededError)
    async def handle_rate_limit(_request: Request, exc: RateLimitExceededError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(exc.retry_after_seconds)},
            content={"error": {"code": "RATE_LIMITED", "message": str(exc)}},
        )

    @app.exception_handler(RateLimiterUnavailableError)
    async def handle_rate_limiter_unavailable(
        _request: Request, exc: RateLimiterUnavailableError
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE, "RATE_LIMITER_UNAVAILABLE", str(exc)
        )

    @app.exception_handler(TransactionRetryExhaustedError)
    async def handle_retry_exhausted(
        _request: Request, _exc: TransactionRetryExhaustedError
    ) -> JSONResponse:
        return _error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "RETRY_EXHAUSTED",
            "Service temporarily unavailable due to transaction contention; please retry",
        )

    @app.exception_handler(DomainError)
    async def handle_domain_error(_request: Request, exc: DomainError) -> JSONResponse:
        return _error_response(status.HTTP_400_BAD_REQUEST, "DOMAIN_ERROR", str(exc))
