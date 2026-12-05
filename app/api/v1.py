import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import idempotent_response, require_idempotency_key, verify_api_key
from app.db import get_session
from app.idempotency import execute_idempotent
from app.schemas import (
    AccountOut,
    CreateAccountRequest,
    DepositRequest,
    ErrorResponse,
    LedgerPage,
    ReversalRequest,
    TransactionOut,
    TransferRequest,
)
from app.services import ledger

router = APIRouter(prefix="/v1", dependencies=[Depends(verify_api_key)])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
IdempotencyKeyDep = Annotated[str, Depends(require_idempotency_key)]

_ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"model": ErrorResponse} for code in (400, 401, 404, 409, 422, 429)
}
_IDEMPOTENT_HEADERS = {
    "Idempotent-Replayed": {
        "description": "true si la respuesta proviene de un request anterior con la misma clave",
        "schema": {"type": "string"},
    }
}


@router.post("/accounts", status_code=201, response_model=AccountOut, responses=_ERRORS)
async def create_account(body: CreateAccountRequest, session: SessionDep) -> AccountOut:
    """Crea una billetera de usuario en una moneda específica."""
    async with session.begin():
        return await ledger.create_account(session, body)


@router.get("/accounts/{account_id}", response_model=AccountOut, responses=_ERRORS)
async def get_account(account_id: uuid.UUID, session: SessionDep) -> AccountOut:
    """Estado y saldo actual de la cuenta (lectura O(1) del saldo materializado)."""
    return await ledger.get_account(session, account_id)


@router.get("/accounts/{account_id}/ledger", response_model=LedgerPage, responses=_ERRORS)
async def get_ledger(
    account_id: uuid.UUID,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[int | None, Query(ge=1)] = None,
) -> LedgerPage:
    """Historial de asientos de la cuenta, del más reciente al más antiguo."""
    return await ledger.list_ledger(session, account_id, limit=limit, cursor=cursor)


@router.post(
    "/deposits",
    status_code=201,
    response_model=TransactionOut,
    responses={201: {"headers": _IDEMPOTENT_HEADERS}, **_ERRORS},
)
async def create_deposit(body: DepositRequest, idempotency_key: IdempotencyKeyDep) -> JSONResponse:
    """Acredita fondos externos (contrapartida: cuenta de liquidación de la moneda)."""

    async def handler(session: AsyncSession) -> tuple[int, dict[str, Any]]:
        txn = await ledger.deposit(session, body)
        return 201, txn.model_dump(mode="json")

    result = await execute_idempotent(
        key=idempotency_key,
        endpoint="POST /v1/deposits",
        payload=body.model_dump(mode="json"),
        handler=handler,
    )
    return idempotent_response(result)


@router.post(
    "/transfers",
    status_code=201,
    response_model=TransactionOut,
    responses={201: {"headers": _IDEMPOTENT_HEADERS}, **_ERRORS},
)
async def create_transfer(
    body: TransferRequest, idempotency_key: IdempotencyKeyDep
) -> JSONResponse:
    """Transfiere fondos entre dos billeteras de la misma moneda."""

    async def handler(session: AsyncSession) -> tuple[int, dict[str, Any]]:
        txn = await ledger.transfer(session, body)
        return 201, txn.model_dump(mode="json")

    result = await execute_idempotent(
        key=idempotency_key,
        endpoint="POST /v1/transfers",
        payload=body.model_dump(mode="json"),
        handler=handler,
    )
    return idempotent_response(result)


@router.post(
    "/transactions/{transaction_id}/reversals",
    status_code=201,
    response_model=TransactionOut,
    responses={201: {"headers": _IDEMPOTENT_HEADERS}, **_ERRORS},
)
async def create_reversal(
    transaction_id: uuid.UUID,
    idempotency_key: IdempotencyKeyDep,
    body: ReversalRequest | None = None,
) -> JSONResponse:
    """Revierte una transacción emitiendo asientos compensatorios (nunca borra)."""
    request = body or ReversalRequest()

    async def handler(session: AsyncSession) -> tuple[int, dict[str, Any]]:
        txn = await ledger.reverse(session, transaction_id, request)
        return 201, txn.model_dump(mode="json")

    result = await execute_idempotent(
        key=idempotency_key,
        endpoint=f"POST /v1/transactions/{transaction_id}/reversals",
        payload=request.model_dump(mode="json"),
        handler=handler,
    )
    return idempotent_response(result)
