import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app import errors
from app.api import health, v1
from app.api.deps import client_identifier
from app.config import get_settings
from app.db import dispose_engine
from app.rate_limit import check_rate_limit
from app.redis_client import close_redis

settings = get_settings()
logging.basicConfig(
    level=settings.log_level, format="%(asctime)s %(levelname)s [%(name)s] %(message)s"
)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await dispose_engine()
    await close_redis()


app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description=(
        "Ledger de partida doble con idempotencia, bloqueo pesimista determinista "
        "y precisión decimal exacta."
    ),
    lifespan=lifespan,
)
app.include_router(health.router)
app.include_router(v1.router)


@app.middleware("http")
async def rate_limit_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    if request.url.path.startswith("/v1/"):
        allowed, retry_after = await check_rate_limit(client_identifier(request))
        if not allowed:
            error = errors.RateLimited("Demasiados requests; reintentá más tarde")
            return JSONResponse(
                status_code=error.status_code,
                content=error.to_body(),
                headers={"Retry-After": str(retry_after)},
            )
    return await call_next(request)


@app.exception_handler(errors.DomainError)
async def domain_error_handler(_: Request, exc: errors.DomainError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.to_body())


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "validation_error",
                "message": "El request no es válido",
                "details": {"errors": jsonable_encoder(exc.errors())},
            }
        },
    )
