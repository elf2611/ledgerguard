from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import text

from app.core.metrics import OperationalMetrics

router = APIRouter(tags=["operations"])


async def _check_postgres(request: Request, *, timeout_sec: float = 1.0) -> str:
    session_factory = getattr(request.app.state, "session_factory", None)
    if session_factory is None:
        return "unavailable"
    try:
        async with asyncio.timeout(timeout_sec):
            async with session_factory() as session:
                await session.execute(text("SELECT 1"))
        return "ok"
    except Exception:
        return "unavailable"


async def _check_redis(request: Request, *, timeout_sec: float = 1.0) -> str:
    redis_client: Any = getattr(request.app.state, "redis_client", None)
    if redis_client is None:
        return "unavailable"
    try:
        async with asyncio.timeout(timeout_sec):
            pong = await redis_client.ping()
        return "ok" if pong else "unavailable"
    except Exception:
        return "unavailable"


@router.get("/health")
async def health_check(request: Request) -> JSONResponse:
    """Readiness check verifying live PostgreSQL and Redis connectivity without leaking secrets."""
    pg_status, redis_status = await asyncio.gather(
        _check_postgres(request),
        _check_redis(request),
    )
    all_ok = pg_status == "ok" and redis_status == "ok"
    http_status = status.HTTP_200_OK if all_ok else status.HTTP_503_SERVICE_UNAVAILABLE
    return JSONResponse(
        status_code=http_status,
        content={
            "status": "healthy" if all_ok else "unhealthy",
            "application": "LedgerGuard",
            "checks": {
                "postgres": pg_status,
                "redis": redis_status,
            },
        },
    )


@router.get("/metrics")
async def metrics_endpoint(request: Request) -> Response:
    """Expose aggregate, secret-free operational counters in Prometheus text format."""
    metrics: OperationalMetrics | None = getattr(request.app.state, "metrics", None)
    if metrics is None:
        metrics = OperationalMetrics()
        request.app.state.metrics = metrics
    return PlainTextResponse(
        content=metrics.render_prometheus(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
