"""Rate limiting de ventana fija sobre Redis (falla abierto si Redis no está)."""

import logging
import time

from redis.exceptions import RedisError

from app.config import get_settings
from app.redis_client import get_redis

logger = logging.getLogger(__name__)


async def check_rate_limit(client_id: str) -> tuple[bool, int]:
    """Devuelve (permitido, segundos hasta la próxima ventana)."""
    limit = get_settings().rate_limit_per_minute
    redis = get_redis()
    if limit <= 0 or redis is None:
        return True, 0

    now = int(time.time())
    window = now // 60
    retry_after = 60 - (now % 60)
    key = f"rl:{client_id}:{window}"
    try:
        async with redis.pipeline(transaction=False) as pipe:
            pipe.incr(key)
            pipe.expire(key, 61)
            count, _ = await pipe.execute()
    except RedisError:
        logger.warning("Redis no disponible; rate limiting desactivado", exc_info=True)
        return True, 0
    return int(count) <= limit, retry_after
