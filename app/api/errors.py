from __future__ import annotations

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from app.domain.exceptions import (
    AuthenticationError,
    AuthorizationError,
    CannotRevokeLastAdminKeyError,
    CurrencyMismatchError,
    DomainError,
    InsufficientFundsError,
    InvalidStateTransitionError,
    RateLimiterUnavailableError,
    RateLimitExceededError,
    ResourceNotFoundError,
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

    @app.exception_handler(DomainError)
    async def handle_domain_error(_request: Request, exc: DomainError) -> JSONResponse:
        return _error_response(status.HTTP_400_BAD_REQUEST, "DOMAIN_ERROR", str(exc))
