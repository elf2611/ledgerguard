from __future__ import annotations

import asyncio
import hashlib
import math
import pathlib
from typing import Any
from uuid import UUID

import redis.asyncio as aioredis
from redis.exceptions import NoScriptError, RedisError

from app.application.ports import RateLimitDecision
from app.domain.exceptions import RateLimiterUnavailableError

_LUA_SCRIPT_PATH = pathlib.Path(__file__).with_name("token_bucket.lua")


class RedisTokenBucketRateLimiter:
    """Fail-closed per-tenant token-bucket rate limiter backed by Redis 7 Lua."""

    def __init__(
        self,
        *,
        client: aioredis.Redis,
        capacity: int = 100,
        refill_per_sec: float = 50.0,
        timeout_sec: float = 1.0,
        key_prefix: str = "lg:ratelimit",
    ) -> None:
        self._client = client
        self._capacity = capacity
        self._refill_per_sec = refill_per_sec
        self._timeout_sec = timeout_sec
        self._key_prefix = key_prefix
        self._ttl_seconds = max(1, math.ceil(capacity / refill_per_sec) * 2)
        self._script = _LUA_SCRIPT_PATH.read_text(encoding="utf-8")
        self._sha = hashlib.sha1(self._script.encode("utf-8")).hexdigest()

    async def check_and_consume(self, *, tenant_id: UUID) -> RateLimitDecision:
        key = f"{self._key_prefix}:{tenant_id}"
        args: tuple[Any, ...] = (
            self._capacity,
            self._refill_per_sec,
            1,
            self._ttl_seconds,
        )

        try:
            async with asyncio.timeout(self._timeout_sec):
                try:
                    raw = await self._client.evalsha(self._sha, 1, key, *args)
                except NoScriptError:
                    raw = await self._client.eval(self._script, 1, key, *args)
        except (RedisError, TimeoutError, OSError) as exc:
            raise RateLimiterUnavailableError("Rate limiter backend unavailable") from exc

        allowed_int, remaining_int, retry_after_int = int(raw[0]), int(raw[1]), int(raw[2])
        return RateLimitDecision(
            allowed=(allowed_int == 1),
            remaining_tokens=remaining_int,
            retry_after_seconds=retry_after_int,
        )
