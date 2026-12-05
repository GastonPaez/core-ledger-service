"""Fixtures. Los tests de integración corren contra PostgreSQL real (y Redis si hay)."""

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# La configuración se fija ANTES de importar la app (get_settings está cacheado).
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://ledger:ledger@localhost:5432/ledger_test"
)
os.environ["DATABASE_URL_DIRECT"] = ""
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "")
os.environ["API_KEY"] = ""
os.environ["RATE_LIMIT_PER_MINUTE"] = "0"
os.environ["DB_POOL_SIZE"] = "10"
os.environ["DB_MAX_OVERFLOW"] = "20"

import httpx  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.db import dispose_engine, get_engine, normalize_database_url  # noqa: E402
from app.main import app  # noqa: E402
from app.redis_client import close_redis, get_redis  # noqa: E402


def _probe_database() -> str | None:
    async def probe() -> None:
        url, connect_args = normalize_database_url(os.environ["DATABASE_URL"])
        engine = create_async_engine(url, poolclass=NullPool, connect_args=connect_args)
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        finally:
            await engine.dispose()

    try:
        asyncio.run(probe())
    except Exception as exc:  # cualquier fallo de conexión
        return f"{type(exc).__name__}: {exc}"
    return None


@pytest.fixture(scope="session")
def database() -> None:
    error = _probe_database()
    if error is not None:
        message = f"PostgreSQL no disponible ({error})"
        if os.environ.get("REQUIRE_DB") == "1":
            pytest.fail(message)
        pytest.skip(message)
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        check=True,
        env=os.environ.copy(),
    )


@pytest.fixture
async def client(database: None) -> AsyncIterator[httpx.AsyncClient]:
    async with get_engine().begin() as conn:
        # TRUNCATE no dispara los triggers de fila que hacen inmutable al ledger.
        await conn.execute(
            text(
                "TRUNCATE ledger_entries, transactions, account_balances, accounts, "
                "idempotency_keys RESTART IDENTITY CASCADE"
            )
        )
    redis = get_redis()
    if redis is not None:
        await redis.flushdb()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http

    await dispose_engine()
    await close_redis()
