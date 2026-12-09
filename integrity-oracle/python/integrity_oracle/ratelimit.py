"""Fixed-window rate limiting with Redis + automatic in-process fallback (port of `ratelimit.rs`)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import redis.asyncio as aioredis

logger = logging.getLogger(__name__)

LOCAL_SWEEP_THRESHOLD: int = 10_000


class RateLimiter:
    """Fixed-window per-minute counter backed by Redis when available, falling back
    transparently to an in-process dictionary if Redis is absent or fails at request time.
    """

    def __init__(self, redis_client: aioredis.Redis | None = None) -> None:
        self._redis = redis_client
        self._local: dict[str, tuple[int, int]] = {}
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
        """Count one hit against `key` in fixed `window` and return total hits. Never raises."""
        if self._redis is not None:
            try:
                full_key = f"{key}:{window}"
                count = int(await self._redis.incr(full_key))
                if count == 1:
                    await self._redis.expire(full_key, 60)
                return count
            except Exception as exc:  # noqa: BLE001
                if not self._warned_fallback:
                    self._warned_fallback = True
                    logger.warning(
                        "redis rate limiter failed; counting in-process until it recovers: %s",
                        exc,
                    )
        return self._local_hit(key, window)

    def _local_hit(self, key: str, window: int) -> int:
        if len(self._local) > LOCAL_SWEEP_THRESHOLD:
            self._local = {
                k: v for k, v in self._local.items() if v[0] >= window
            }
        prev = self._local.get(key)
        if prev is None or prev[0] != window:
            self._local[key] = (window, 1)
            return 1
        new_count = prev[1] + 1
        self._local[key] = (window, new_count)
        return new_count


async def connect_redis(url: str, timeout_secs: float = 3.0) -> Any | None:
    """Connect to Redis bounded by `timeout_secs`. Returns `None` if invalid or unreachable."""
    try:
        client = aioredis.from_url(
            url,
            socket_connect_timeout=timeout_secs,
            socket_timeout=timeout_secs,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("REDIS_URL is invalid; rate limits are per-process: %s", exc)
        return None

    try:
        await asyncio.wait_for(client.ping(), timeout=timeout_secs)
        return client
    except TimeoutError:
        logger.warning(
            "redis did not answer within %.1fs at start-up; rate limits are per-process",
            timeout_secs,
        )
        await client.aclose()
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "redis unreachable at start-up; rate limits are per-process: %s", exc
        )
        await client.aclose()
        return None
