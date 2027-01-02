from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.errors import register_exception_handlers
from app.api.middleware import MAX_REQUEST_BODY_BYTES, OperationalMiddleware
from app.api.ops import router as ops_router
from app.api.v1.accounts import router as accounts_router
from app.api.v1.api_keys import router as api_keys_router
from app.api.v1.payment_chains import router as payment_chains_router
from app.api.v1.transfers import router as transfers_router
from app.core.config import Settings
from app.core.metrics import OperationalMetrics
from app.infrastructure.cache.redis_rate_limiter import RedisTokenBucketRateLimiter
from app.infrastructure.db.session import create_engine_and_sessionmaker


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage PostgreSQL, Redis, rate-limiter, and metrics lifecycles safely."""
    settings: Settings = getattr(app.state, "settings", None) or Settings()
    engine: AsyncEngine | None = None
    redis_client: Redis | None = None
    try:
        engine, session_factory = create_engine_and_sessionmaker(settings.database_url)
        redis_client = Redis.from_url(settings.redis_url, decode_responses=False)
        rate_limiter = RedisTokenBucketRateLimiter(
            client=redis_client,
            capacity=settings.rate_limit_capacity,
            refill_per_sec=settings.rate_limit_refill_per_sec,
            timeout_sec=settings.rate_limit_redis_timeout_sec,
        )
        app.state.settings = settings
        app.state.db_engine = engine
        app.state.session_factory = session_factory
        app.state.redis_client = redis_client
        app.state.rate_limiter = rate_limiter
        if getattr(app.state, "metrics", None) is None:
            app.state.metrics = OperationalMetrics()
        yield
    finally:
        if redis_client is not None:
            await redis_client.aclose()
        if engine is not None:
            await engine.dispose()


def create_app(*, settings: Settings | None = None) -> FastAPI:
    """Composition root assembling FastAPI, middleware, routers, and exception handlers."""
    application = FastAPI(
        title="LedgerGuard",
        max_body_size=MAX_REQUEST_BODY_BYTES,
        lifespan=lifespan,
    )
    if settings is not None:
        application.state.settings = settings
    application.state.metrics = OperationalMetrics()
    application.add_middleware(OperationalMiddleware, max_bytes=MAX_REQUEST_BODY_BYTES)
    register_exception_handlers(application)
    application.include_router(ops_router)
    application.include_router(api_keys_router)
    application.include_router(accounts_router)
    application.include_router(transfers_router)
    application.include_router(payment_chains_router)
    return application


app = create_app()
