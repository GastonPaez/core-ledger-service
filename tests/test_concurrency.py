"""Pruebas de estrés con concurrencia real contra PostgreSQL."""

import asyncio
import uuid
from collections import Counter
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from app.db import get_engine
from tests.helpers import (
    assert_ledger_consistent,
    balance,
    create_account,
    deposit,
    idem,
    transfer_payload,
)

pytestmark = pytest.mark.integration


async def test_double_spend_50_concurrent_transfers(client: httpx.AsyncClient) -> None:
    """$1000 y 50 transferencias simultáneas de $100: exactamente 10 deben pasar."""
    source = await create_account(client)
    destination = await create_account(client, owner_id="user-2")
    await deposit(client, source, "1000.00")

    responses = await asyncio.gather(
        *(
            client.post(
                "/v1/transfers",
                json=transfer_payload(source, destination, "100.00"),
                headers=idem(),
            )
            for _ in range(50)
        )
    )

    statuses = Counter(r.status_code for r in responses)
    assert statuses == {201: 10, 422: 40}, statuses
    assert all(
        r.json()["error"]["code"] == "insufficient_funds" for r in responses if r.status_code == 422
    )
    assert await balance(client, source) == Decimal("0")
    assert await balance(client, destination) == Decimal("1000")
    await assert_ledger_consistent()


async def test_idempotency_10_simultaneous_retries(client: httpx.AsyncClient) -> None:
    """Misma clave y payload x10 en paralelo: una sola ejecución, misma respuesta."""
    source = await create_account(client)
    destination = await create_account(client, owner_id="user-2")
    await deposit(client, source, "1000")
    headers = idem()
    payload = transfer_payload(source, destination, "100")

    responses = await asyncio.gather(
        *(client.post("/v1/transfers", json=payload, headers=headers) for _ in range(10))
    )

    assert {r.status_code for r in responses} == {201}
    assert len({r.json()["id"] for r in responses}) == 1
    assert sum(r.headers["Idempotent-Replayed"] == "false" for r in responses) == 1
    assert await balance(client, source) == Decimal("900")

    async with get_engine().connect() as conn:
        count = (
            await conn.execute(text("SELECT count(*) FROM transactions WHERE type = 'TRANSFER'"))
        ).scalar_one()
    assert count == 1
    await assert_ledger_consistent()


async def test_reusing_key_with_different_payload_is_409(client: httpx.AsyncClient) -> None:
    source = await create_account(client)
    destination = await create_account(client, owner_id="user-2")
    await deposit(client, source, "1000")
    headers = idem()

    first = await client.post(
        "/v1/transfers", json=transfer_payload(source, destination, "100"), headers=headers
    )
    second = await client.post(
        "/v1/transfers", json=transfer_payload(source, destination, "150"), headers=headers
    )
    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "idempotency_key_reused"
    assert await balance(client, source) == Decimal("900")


async def test_cross_transfers_do_not_deadlock(client: httpx.AsyncClient) -> None:
    """A→B y B→A en simultáneo: el orden determinista de locks evita deadlocks."""
    a = await create_account(client)
    b = await create_account(client, owner_id="user-2")
    await deposit(client, a, "1000")
    await deposit(client, b, "1000")

    requests = [
        client.post("/v1/transfers", json=transfer_payload(a, b, "10"), headers=idem())
        for _ in range(25)
    ] + [
        client.post("/v1/transfers", json=transfer_payload(b, a, "10"), headers=idem())
        for _ in range(25)
    ]
    responses = await asyncio.wait_for(asyncio.gather(*requests), timeout=60)

    assert all(r.status_code == 201 for r in responses), [
        r.text for r in responses if r.status_code != 201
    ]
    assert await balance(client, a) == Decimal("1000")
    assert await balance(client, b) == Decimal("1000")
    await assert_ledger_consistent()


async def test_concurrent_first_deposits_create_single_settlement(
    client: httpx.AsyncClient,
) -> None:
    """La cuenta de liquidación se crea sin carreras aunque lleguen depósitos simultáneos."""
    accounts = [await create_account(client, currency="BRL", owner_id=f"u{i}") for i in range(10)]

    responses = await asyncio.gather(
        *(
            client.post(
                "/v1/deposits",
                json={"account_id": acc, "amount": "50", "currency": "BRL"},
                headers=idem(),
            )
            for acc in accounts
        )
    )
    assert all(r.status_code == 201 for r in responses), [r.text for r in responses]

    async with get_engine().connect() as conn:
        settlements = (
            await conn.execute(
                text("SELECT count(*) FROM accounts WHERE type = 'SETTLEMENT' AND currency = 'BRL'")
            )
        ).scalar_one()
    assert settlements == 1
    await assert_ledger_consistent()


async def test_concurrent_double_reversal_only_one_wins(client: httpx.AsyncClient) -> None:
    a = await create_account(client)
    b = await create_account(client, owner_id="user-2")
    await deposit(client, a, "100")
    t = await client.post("/v1/transfers", json=transfer_payload(a, b, "100"), headers=idem())
    txn_id = t.json()["id"]

    responses = await asyncio.gather(
        *(client.post(f"/v1/transactions/{txn_id}/reversals", headers=idem()) for _ in range(10))
    )
    statuses = Counter(r.status_code for r in responses)
    assert statuses == {201: 1, 409: 9}, statuses
    assert await balance(client, a) == Decimal("100")
    assert uuid.UUID(txn_id)
    await assert_ledger_consistent()
