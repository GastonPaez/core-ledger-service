"""Engine y sesiones async de SQLAlchemy."""

import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def normalize_database_url(url: str) -> tuple[str, dict[str, Any]]:
    """Adapta URLs estilo Neon/Heroku (``postgresql://...?sslmode=require``) a asyncpg.

    - Fuerza el driver ``postgresql+asyncpg``.
    - Traduce ``sslmode`` al argumento ``ssl`` de asyncpg y descarta ``channel_binding``.
    - Si el host es un pooler (PgBouncer en modo transacción, p. ej. ``-pooler`` de Neon),
      desactiva las cachés de prepared statements, que no sobreviven al cambio de conexión.
    """
    parts = urlsplit(url)
    scheme = parts.scheme
    if scheme in ("postgres", "postgresql"):
        scheme = "postgresql+asyncpg"

    query = dict(parse_qsl(parts.query))
    connect_args: dict[str, Any] = {}

    sslmode = query.pop("sslmode", None)
    query.pop("channel_binding", None)
    if "ssl" in query:
        connect_args["ssl"] = query.pop("ssl")
    elif sslmode and sslmode != "disable":
        connect_args["ssl"] = sslmode

    if "-pooler" in (parts.hostname or ""):
        connect_args["statement_cache_size"] = 0
        connect_args["prepared_statement_name_func"] = lambda: f"__asyncpg_{uuid.uuid4()}__"
        query["prepared_statement_cache_size"] = "0"

    normalized = urlunsplit((scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    return normalized, connect_args


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        settings = get_settings()
        url, connect_args = normalize_database_url(settings.database_url)
        _engine = create_async_engine(
            url,
            connect_args=connect_args,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_timeout=settings.db_pool_timeout,
            pool_pre_ping=True,  # Neon suspende el cómputo y corta conexiones ociosas
            pool_recycle=300,
        )
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(get_engine(), expire_on_commit=False)
    return _sessionmaker


async def dispose_engine() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as session:
        yield session
