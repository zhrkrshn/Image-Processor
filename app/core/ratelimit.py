"""Fixed-window rate limiting backed by Redis.

If Redis is unreachable, requests are allowed (and a warning is logged): losing rate
limiting briefly is better than locking every user out.
"""

import logging
import time

from fastapi import HTTPException, status
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_redis: Redis | None = None


def get_redis() -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_url(
            get_settings().redis_url, socket_connect_timeout=1, socket_timeout=1
        )
    return _redis


async def close_redis() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None


async def hit(scope: str, identity: str, limit: int, window_seconds: int = 60) -> None:
    """Count one request for (scope, identity); raise 429 once `limit` is exceeded."""
    if limit <= 0:  # 0 disables this limit
        return
    window = int(time.time() // window_seconds)
    key = f"ratelimit:{scope}:{identity}:{window}"
    try:
        async with get_redis().pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, window_seconds)
            count, _ = await pipe.execute()
    except RedisError:
        logger.warning("Rate limiter unavailable; allowing request", exc_info=True)
        return
    if count > limit:
        retry_after = window_seconds - int(time.time()) % window_seconds
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many requests; try again later",
            headers={"Retry-After": str(retry_after)},
        )
