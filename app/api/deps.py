import secrets
from typing import Annotated

from fastapi import Header, Request
from fastapi.responses import JSONResponse

from app import errors
from app.config import get_settings
from app.idempotency import IdempotentResult


async def verify_api_key(
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> None:
    expected = get_settings().api_key
    if not expected:
        return
    if x_api_key is None or not secrets.compare_digest(x_api_key, expected):
        raise errors.Unauthorized("Falta el header X-API-Key o es inválido")


async def require_idempotency_key(
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> str:
    key = (idempotency_key or "").strip()
    if not key or len(key) > 255:
        raise errors.IdempotencyKeyRequired(
            "Este endpoint requiere el header Idempotency-Key (1 a 255 caracteres, p. ej. un UUID)"
        )
    return key


def client_identifier(request: Request) -> str:
    """IP del cliente para el rate limit, sin confiar en lo que manda el propio cliente.

    Cada proxy agrega una IP al *final* de X-Forwarded-For; lo que viene antes lo puede
    escribir cualquiera. Con N proxies de confianza, la IP real es la N-ésima desde la
    derecha. Si el header tiene menos entradas de las esperadas, no se usa.
    """
    peer = request.client.host if request.client else "unknown"
    hops = get_settings().trusted_proxy_count
    if hops == 0:
        return peer
    hosts = [
        host.strip()
        for header in request.headers.getlist("x-forwarded-for")
        for host in header.split(",")
        if host.strip()
    ]
    return hosts[-hops] if len(hosts) >= hops else peer


def idempotent_response(result: IdempotentResult) -> JSONResponse:
    return JSONResponse(
        content=result.body,
        status_code=result.status_code,
        headers={"Idempotent-Replayed": "true" if result.replayed else "false"},
    )
