"""Ejecución idempotente de operaciones que mueven dinero.

Dos capas:

1. **Redis (rápida, opcional):** un ``SET NX`` detecta reintentos simultáneos de la misma
   ``Idempotency-Key``. Los duplicados no ocupan una conexión a PostgreSQL: esperan
   consultando el resultado ya confirmado y lo devuelven.
2. **PostgreSQL (fuente de verdad):** el registro de idempotencia se inserta con
   ``ON CONFLICT DO NOTHING`` *en la misma transacción* que los asientos. Si dos requests
   llegan a la base a la vez, el segundo queda bloqueado en el índice único hasta que el
   primero confirme, y entonces recibe la respuesta guardada. Clave y movimiento se
   confirman juntos o no se confirma ninguno.

Los errores de dominio (p. ej. saldo insuficiente) también se guardan, así que un
reintento recibe siempre la misma respuesta.
"""

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import errors
from app.config import get_settings
from app.db import get_sessionmaker
from app.models import IdempotencyKey, IdempotencyStatus, utcnow
from app.redis_client import InFlightLock, get_redis

Handler = Callable[[AsyncSession], Awaitable[tuple[int, dict[str, Any]]]]


@dataclass(frozen=True, slots=True)
class IdempotentResult:
    status_code: int
    body: dict[str, Any]
    replayed: bool


def request_fingerprint(endpoint: str, payload: dict[str, Any]) -> str:
    """SHA-256 de una representación canónica (claves ordenadas) del request."""
    canonical = json.dumps(
        {"endpoint": endpoint, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def execute_idempotent(
    *, key: str, endpoint: str, payload: dict[str, Any], handler: Handler
) -> IdempotentResult:
    settings = get_settings()
    fingerprint = request_fingerprint(endpoint, payload)
    lock = InFlightLock(get_redis(), key, settings.idempotency_lock_ttl_ms)

    if not await lock.acquire():
        replay = await _wait_for_result(key, endpoint, fingerprint, lock)
        if replay is not None:
            return replay
    try:
        return await _execute_in_db(key, endpoint, fingerprint, handler)
    finally:
        await lock.release()


async def _wait_for_result(
    key: str, endpoint: str, fingerprint: str, lock: InFlightLock
) -> IdempotentResult | None:
    """Espera a que el request original termine. None = ahora este request tiene el lock."""
    settings = get_settings()
    deadline = time.monotonic() + settings.idempotency_wait_timeout_s
    while time.monotonic() < deadline:
        async with get_sessionmaker()() as session:
            record = await session.scalar(select(IdempotencyKey).where(IdempotencyKey.key == key))
        if record is not None and record.status == IdempotencyStatus.COMPLETED:
            return _replay(record, endpoint, fingerprint)
        if await lock.acquire():
            # El original terminó sin confirmar (error inesperado o TTL vencido).
            return None
        await asyncio.sleep(settings.idempotency_poll_interval_s)
    raise errors.IdempotencyRequestInProgress(
        "Hay un request con la misma Idempotency-Key en curso; reintentá en unos segundos"
    )


async def _execute_in_db(
    key: str, endpoint: str, fingerprint: str, handler: Handler
) -> IdempotentResult:
    async with get_sessionmaker()() as session, session.begin():
        inserted = await session.scalar(
            pg_insert(IdempotencyKey)
            .values(
                key=key,
                endpoint=endpoint,
                request_hash=fingerprint,
                status=IdempotencyStatus.IN_PROGRESS,
                created_at=utcnow(),
            )
            .on_conflict_do_nothing(index_elements=[IdempotencyKey.key])
            .returning(IdempotencyKey.key)
        )
        if inserted is None:
            # Otro request con la misma clave ya confirmó (READ COMMITTED: lo vemos).
            record = await session.get(IdempotencyKey, key, populate_existing=True)
            if record is None or record.status != IdempotencyStatus.COMPLETED:
                raise errors.IdempotencyRequestInProgress(
                    "Hay un request con la misma Idempotency-Key en curso"
                )
            return _replay(record, endpoint, fingerprint)

        try:
            async with session.begin_nested():
                status_code, body = await handler(session)
        except errors.DomainError as exc:
            # Se revierte solo el savepoint; se persiste la respuesta de error.
            status_code, body = exc.status_code, exc.to_body()

        await session.execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.key == key)
            .values(
                status=IdempotencyStatus.COMPLETED,
                response_code=status_code,
                response_body=body,
                completed_at=utcnow(),
            )
        )
    return IdempotentResult(status_code=status_code, body=body, replayed=False)


def _replay(record: IdempotencyKey, endpoint: str, fingerprint: str) -> IdempotentResult:
    if record.endpoint != endpoint or record.request_hash != fingerprint:
        raise errors.IdempotencyKeyReused(
            "La Idempotency-Key ya se usó con un request distinto",
            details={"original_endpoint": record.endpoint},
        )
    if record.response_code is None or record.response_body is None:
        raise errors.IdempotencyRequestInProgress("El request original aún no terminó")
    return IdempotentResult(
        status_code=record.response_code, body=record.response_body, replayed=True
    )
