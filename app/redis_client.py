"""Cliente Redis opcional y lock de idempotencia en vuelo.

Redis es una optimización operativa, nunca la fuente de verdad: si no está configurado
o falla, todas las operaciones degradan a "permitir" y PostgreSQL sigue garantizando
la consistencia.
"""

import logging
import secrets

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import get_settings

logger = logging.getLogger(__name__)

_redis: Redis | None = None

_RELEASE_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


def get_redis() -> Redis | None:
    global _redis
    url = get_settings().redis_url
    if not url:
        return None
    if _redis is None:
        _redis = Redis.from_url(
            url,
            decode_responses=True,
            socket_timeout=1.0,
            socket_connect_timeout=1.0,
            health_check_interval=30,
        )
    return _redis


async def close_redis() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
    _redis = None


class InFlightLock:
    """Lock corto (SET NX PX) para detectar reintentos simultáneos de una misma clave."""

    def __init__(self, redis: Redis | None, key: str, ttl_ms: int) -> None:
        self._redis = redis
        self._name = f"idem:inflight:{key}"
        self._ttl_ms = ttl_ms
        self._token = secrets.token_hex(16)
        self._held = False

    @property
    def enabled(self) -> bool:
        return self._redis is not None

    async def acquire(self) -> bool:
        """True si este request puede ejecutar la operación."""
        if self._redis is None:
            return True
        try:
            acquired = await self._redis.set(self._name, self._token, nx=True, px=self._ttl_ms)
        except RedisError:
            logger.warning("Redis no disponible; idempotencia solo vía PostgreSQL", exc_info=True)
            self._redis = None
            return True
        self._held = bool(acquired)
        return self._held

    async def release(self) -> None:
        if self._redis is None or not self._held:
            return
        try:
            await self._redis.eval(_RELEASE_SCRIPT, 1, self._name, self._token)  # type: ignore[misc]
        except RedisError:
            logger.warning("No se pudo liberar el lock de idempotencia", exc_info=True)
        finally:
            self._held = False
