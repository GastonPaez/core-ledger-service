import uuid
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import text

from app.db import get_engine


def idem() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid.uuid4())}


async def create_account(
    client: httpx.AsyncClient, currency: str = "ARS", owner_id: str = "user-1"
) -> str:
    response = await client.post("/v1/accounts", json={"owner_id": owner_id, "currency": currency})
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def deposit(
    client: httpx.AsyncClient, account_id: str, amount: str, currency: str = "ARS"
) -> dict[str, Any]:
    response = await client.post(
        "/v1/deposits",
        json={"account_id": account_id, "amount": amount, "currency": currency},
        headers=idem(),
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def transfer_payload(
    source: str, destination: str, amount: str, currency: str = "ARS"
) -> dict[str, Any]:
    return {
        "source_account_id": source,
        "destination_account_id": destination,
        "amount": amount,
        "currency": currency,
    }


async def balance(client: httpx.AsyncClient, account_id: str) -> Decimal:
    response = await client.get(f"/v1/accounts/{account_id}")
    assert response.status_code == 200, response.text
    return Decimal(response.json()["available_amount"])


async def assert_ledger_consistent() -> None:
    """Invariantes contables globales, verificadas directamente en la base."""
    async with get_engine().connect() as conn:
        # 1) Saldo materializado == créditos - débitos de cada cuenta.
        mismatches = (
            await conn.execute(
                text(
                    """
                    SELECT b.account_id, b.available_amount,
                           COALESCE(SUM(CASE WHEN e.direction = 'CREDIT' THEN e.amount
                                             ELSE -e.amount END), 0) AS ledger_sum
                      FROM account_balances b
                      LEFT JOIN ledger_entries e ON e.account_id = b.account_id
                     GROUP BY b.account_id, b.available_amount
                    HAVING b.available_amount <> COALESCE(SUM(CASE WHEN e.direction = 'CREDIT'
                                                   THEN e.amount ELSE -e.amount END), 0)
                    """
                )
            )
        ).all()
        assert mismatches == [], f"saldos desalineados con el ledger: {mismatches}"

        # 2) Partida doble global: la suma de todos los asientos es cero.
        total = (
            await conn.execute(
                text(
                    "SELECT COALESCE(SUM(CASE WHEN direction = 'CREDIT' THEN amount "
                    "ELSE -amount END), 0) FROM ledger_entries"
                )
            )
        ).scalar_one()
        assert total == 0, f"el ledger no balancea: {total}"
