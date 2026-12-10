"""Fixed-window rate limiting that never takes the Oracle down with it.

Matches Rust backend/src/ratelimit.rs.
Fallback from Redis to an in-process counter when Redis is unavailable or unconfigured.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Dict, Optional, Tuple
import redis.asyncio as aioredis

logger = logging.getLogger(__name__)

LOCAL_SWEEP_THRESHOLD = 10_000


class RateLimiter:
    """Fixed-window rate limiter with local in-memory fallback and optional Redis backend."""

    def __init__(self, redis_client: Optional[aioredis.Redis] = None) -> None:
        self._redis: Optional[aioredis.Redis] = redis_client
        # key -> (window, count)
        self._local: Dict[str, Tuple[int, int]] = {}
        self._lock = asyncio.Lock()
        self._warned_fallback = False

    @classmethod
    def local_only(cls) -> RateLimiter:
        return cls(redis_client=None)

    @classmethod
    def with_redis(cls, redis_client: aioredis.Redis) -> RateLimiter:
        return cls(redis_client=redis_client)

    @property
    def is_shared(self) -> bool:
        return self._redis is not None

    async def hit(self, key: str, window: int) -> int:
        """Count one hit against `key` in fixed window `window` and return the count. Never fails."""
        if self._redis is not None:
            try:
                return await self._redis_hit(key, window)
            except Exception as e:
                if not self._warned_fallback:
                    self._warned_fallback = True
                    logger.warning(
                        "Redis rate limiter failed (%s); counting in-process until it recovers", e
                    )

        return await self._local_hit(key, window)

    async def _redis_hit(self, key: str, window: int) -> int:
        assert self._redis is not None
        full_key = f"{key}:{window}"
        count = await self._redis.incr(full_key, 1)
        if count == 1:
            await self._redis.expire(full_key, 60)
        return int(count)

    async def _local_hit(self, key: str, window: int) -> int:
        async with self._lock:
            if len(self._local) > LOCAL_SWEEP_THRESHOLD:
                # Sweep stale windows
                self._local = {
                    k: v for k, v in self._local.items() if v[0] >= window
                }

            stored_window, count = self._local.get(key, (window, 0))
            if stored_window != window:
                stored_window = window
                count = 0
            count += 1
            self._local[key] = (stored_window, count)
            return count


async def connect_redis(url: str, timeout: float = 3.0) -> Optional[aioredis.Redis]:
    """Connect to Redis bounded by `timeout`.

    Returns None when it cannot be reached or the URL is invalid.
    """
    if not url.startswith("redis://") and not url.startswith("rediss://"):
        logger.warning("REDIS_URL is invalid; rate limits are per-process")
        return None

    try:
        client = aioredis.from_url(url, socket_timeout=timeout, socket_connect_timeout=timeout)
        # Test connection with ping
        await asyncio.wait_for(client.ping(), timeout=timeout)
        return client
    except asyncio.TimeoutError:
        logger.warning("Redis did not answer within %.1fs at start-up; rate limits are per-process", timeout)
        return None
    except Exception as e:
        logger.warning("Redis unreachable at start-up (%s); rate limits are per-process", e)
        return None


InMemoryRateLimiter = RateLimiter
