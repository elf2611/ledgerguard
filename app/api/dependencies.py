from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.api_keys import AuthenticateApiKeyUseCase
from app.application.ports import RateLimiterPort, UnitOfWorkPort
from app.domain.entities import ApiKey
from app.domain.exceptions import (
    AuthenticationError,
    RateLimiterUnavailableError,
    RateLimitExceededError,
)
from app.infrastructure.db.uow import SqlAlchemyUnitOfWork


def get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    return factory


def get_uow(
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> UnitOfWorkPort:
    return SqlAlchemyUnitOfWork(session_factory)


async def get_current_api_key(
    authorization: Annotated[str | None, Header()] = None,
    uow: UnitOfWorkPort = Depends(get_uow),  # noqa: B008
) -> ApiKey:
    """Authenticate Bearer lg_live_... token and return the verified ApiKey."""
    if authorization is None or not authorization.startswith("Bearer "):
        raise AuthenticationError("Missing or malformed Authorization Bearer header")

    raw_key = authorization.removeprefix("Bearer ").strip()
    if not raw_key:
        raise AuthenticationError("Empty Bearer API key")

    return await AuthenticateApiKeyUseCase(uow).execute(raw_key=raw_key)


def get_rate_limiter(request: Request) -> RateLimiterPort:
    limiter: RateLimiterPort | None = getattr(request.app.state, "rate_limiter", None)
    if limiter is None:
        raise RateLimiterUnavailableError("Rate limiter is not initialized")
    return limiter


async def get_rate_limited_api_key(
    actor: Annotated[ApiKey, Depends(get_current_api_key)],
    limiter: Annotated[RateLimiterPort, Depends(get_rate_limiter)],
) -> ApiKey:
    """Enforce per-tenant fail-closed Redis rate limit after API-key authentication."""
    decision = await limiter.check_and_consume(tenant_id=actor.tenant_id)
    if not decision.allowed:
        raise RateLimitExceededError(decision.retry_after_seconds)
    return actor
