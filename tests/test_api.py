"""Tests de integración de la API contra PostgreSQL real."""

import uuid
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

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


async def test_health(client: httpx.AsyncClient) -> None:
    response = await client.get("/health/ready")
    assert response.status_code == 200
    assert response.json()["checks"]["postgres"] == "ok"


async def test_create_and_get_account(client: httpx.AsyncClient) -> None:
    account_id = await create_account(client, currency="USD", owner_id="alice")
    response = await client.get(f"/v1/accounts/{account_id}")
    body = response.json()
    assert response.status_code == 200
    assert body["owner_id"] == "alice"
    assert body["currency"] == "USD"
    assert body["status"] == "ACTIVE"
    assert body["available_amount"] == "0.0000"


async def test_unknown_account_returns_404(client: httpx.AsyncClient) -> None:
    response = await client.get(f"/v1/accounts/{uuid.uuid4()}")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_deposit_credits_wallet_against_settlement(client: httpx.AsyncClient) -> None:
    account_id = await create_account(client)
    txn = await deposit(client, account_id, "1500.50")

    assert txn["type"] == "DEPOSIT"
    assert txn["amount"] == "1500.5000"
    directions = {(e["account_id"] == account_id, e["direction"]) for e in txn["entries"]}
    assert directions == {(True, "CREDIT"), (False, "DEBIT")}
    assert await balance(client, account_id) == Decimal("1500.50")
    await assert_ledger_consistent()


async def test_transfer_moves_funds(client: httpx.AsyncClient) -> None:
    a = await create_account(client)
    b = await create_account(client, owner_id="user-2")
    await deposit(client, a, "1000")

    response = await client.post(
        "/v1/transfers", json=transfer_payload(a, b, "250.25"), headers=idem()
    )
    assert response.status_code == 201, response.text
    assert response.headers["Idempotent-Replayed"] == "false"
    assert await balance(client, a) == Decimal("749.75")
    assert await balance(client, b) == Decimal("250.25")
    await assert_ledger_consistent()


async def test_insufficient_funds_is_422_and_replayed(client: httpx.AsyncClient) -> None:
    a = await create_account(client)
    b = await create_account(client, owner_id="user-2")
    await deposit(client, a, "10")
    headers = idem()

    first = await client.post(
        "/v1/transfers", json=transfer_payload(a, b, "10.01"), headers=headers
    )
    assert first.status_code == 422
    assert first.json()["error"]["code"] == "insufficient_funds"

    # Aunque luego haya saldo, la misma clave devuelve la misma respuesta (determinismo).
    await deposit(client, a, "100")
    again = await client.post(
        "/v1/transfers", json=transfer_payload(a, b, "10.01"), headers=headers
    )
    assert again.status_code == 422
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json() == first.json()
    assert await balance(client, b) == Decimal("0")


async def test_currency_mismatch(client: httpx.AsyncClient) -> None:
    a = await create_account(client, currency="ARS")
    b = await create_account(client, currency="USD")
    await deposit(client, a, "100")
    response = await client.post(
        "/v1/transfers", json=transfer_payload(a, b, "1", currency="ARS"), headers=idem()
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "currency_mismatch"


async def test_missing_idempotency_key_is_400(client: httpx.AsyncClient) -> None:
    a = await create_account(client)
    response = await client.post(
        "/v1/deposits", json={"account_id": a, "amount": "1", "currency": "ARS"}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "idempotency_key_required"


async def test_float_amount_is_rejected_by_api(client: httpx.AsyncClient) -> None:
    a = await create_account(client)
    response = await client.post(
        "/v1/deposits", json={"account_id": a, "amount": 10.5, "currency": "ARS"}, headers=idem()
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_cannot_deposit_into_settlement_account(client: httpx.AsyncClient) -> None:
    a = await create_account(client)
    txn = await deposit(client, a, "5")
    settlement_id = next(e["account_id"] for e in txn["entries"] if e["account_id"] != a)
    response = await client.post(
        "/v1/deposits",
        json={"account_id": settlement_id, "amount": "1", "currency": "ARS"},
        headers=idem(),
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_account_type"


async def test_reversal_restores_balances_once(client: httpx.AsyncClient) -> None:
    a = await create_account(client)
    b = await create_account(client, owner_id="user-2")
    await deposit(client, a, "500")
    transfer = await client.post(
        "/v1/transfers", json=transfer_payload(a, b, "200"), headers=idem()
    )
    txn_id = transfer.json()["id"]

    reversal = await client.post(
        f"/v1/transactions/{txn_id}/reversals", json={"reason": "Contracargo"}, headers=idem()
    )
    assert reversal.status_code == 201, reversal.text
    body = reversal.json()
    assert body["type"] == "REVERSAL"
    assert body["parent_transaction_id"] == txn_id
    assert await balance(client, a) == Decimal("500")
    assert await balance(client, b) == Decimal("0")

    second = await client.post(f"/v1/transactions/{txn_id}/reversals", headers=idem())
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "already_reversed"

    of_reversal = await client.post(f"/v1/transactions/{body['id']}/reversals", headers=idem())
    assert of_reversal.status_code == 422
    assert of_reversal.json()["error"]["code"] == "invalid_reversal"
    await assert_ledger_consistent()


async def test_reversal_fails_if_destination_already_spent(client: httpx.AsyncClient) -> None:
    a = await create_account(client)
    b = await create_account(client, owner_id="user-2")
    c = await create_account(client, owner_id="user-3")
    await deposit(client, a, "100")
    t1 = await client.post("/v1/transfers", json=transfer_payload(a, b, "100"), headers=idem())
    await client.post("/v1/transfers", json=transfer_payload(b, c, "60"), headers=idem())

    response = await client.post(f"/v1/transactions/{t1.json()['id']}/reversals", headers=idem())
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "insufficient_funds"
    await assert_ledger_consistent()


async def test_ledger_pagination(client: httpx.AsyncClient) -> None:
    a = await create_account(client)
    for i in range(5):
        await deposit(client, a, str(i + 1))

    page1 = (await client.get(f"/v1/accounts/{a}/ledger", params={"limit": 3})).json()
    assert [e["amount"] for e in page1["items"]] == ["5.0000", "4.0000", "3.0000"]
    assert page1["next_cursor"] is not None

    page2 = (
        await client.get(
            f"/v1/accounts/{a}/ledger", params={"limit": 3, "cursor": page1["next_cursor"]}
        )
    ).json()
    assert [e["amount"] for e in page2["items"]] == ["2.0000", "1.0000"]
    assert page2["next_cursor"] is None


async def test_ledger_entries_are_immutable_at_db_level(client: httpx.AsyncClient) -> None:
    a = await create_account(client)
    await deposit(client, a, "10")
    for statement in ("UPDATE ledger_entries SET amount = 999", "DELETE FROM ledger_entries"):
        with pytest.raises(DBAPIError, match="inmutable"):
            async with get_engine().begin() as conn:
                await conn.execute(text(statement))


async def test_unbalanced_transaction_is_rejected_at_commit(client: httpx.AsyncClient) -> None:
    a = await create_account(client)

    async def insert_single_leg() -> None:
        txn_id = uuid.uuid4()
        async with get_engine().begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO transactions (id, type, status, amount, currency) "
                    "VALUES (:id, 'DEPOSIT', 'COMPLETED', 10, 'ARS')"
                ),
                {"id": txn_id},
            )
            await conn.execute(
                text(
                    "INSERT INTO ledger_entries (transaction_id, account_id, direction, amount, "
                    "currency) VALUES (:t, :a, 'CREDIT', 10, 'ARS')"
                ),
                {"t": txn_id, "a": uuid.UUID(a)},
            )

    with pytest.raises(DBAPIError, match="no balancea"):
        await insert_single_leg()
