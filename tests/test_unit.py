"""Tests unitarios: no requieren base de datos."""

import uuid
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.db import normalize_database_url
from app.idempotency import request_fingerprint
from app.schemas import DepositRequest, TransferRequest

A = uuid.uuid4()
B = uuid.uuid4()


def _transfer(**overrides: object) -> TransferRequest:
    data: dict[str, object] = {
        "source_account_id": str(A),
        "destination_account_id": str(B),
        "amount": "100.00",
        "currency": "ARS",
    }
    data.update(overrides)
    return TransferRequest.model_validate(data)


class TestMoneyValidation:
    def test_amount_string_is_quantized_to_four_places(self) -> None:
        assert _transfer(amount="1500.5").amount == Decimal("1500.5000")

    def test_integer_amount_is_accepted(self) -> None:
        assert _transfer(amount=10).amount == Decimal("10.0000")

    @pytest.mark.parametrize("amount", [100.5, 0.1, True])
    def test_float_or_bool_amount_is_rejected(self, amount: object) -> None:
        with pytest.raises(ValidationError, match="string"):
            _transfer(amount=amount)

    @pytest.mark.parametrize("amount", ["0", "-5", "1.00001", "NaN", "Infinity", "abc"])
    def test_invalid_amounts_are_rejected(self, amount: str) -> None:
        with pytest.raises(ValidationError):
            _transfer(amount=amount)

    def test_amount_serializes_as_string(self) -> None:
        dumped = DepositRequest.model_validate(
            {"account_id": str(A), "amount": "7", "currency": "USD"}
        ).model_dump(mode="json")
        assert dumped["amount"] == "7.0000"


class TestRequestRules:
    @pytest.mark.parametrize("currency", ["XYZ", "ars", "US", "USDT"])
    def test_unsupported_currency_is_rejected(self, currency: str) -> None:
        with pytest.raises(ValidationError):
            _transfer(currency=currency)

    def test_same_source_and_destination_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="distintas"):
            _transfer(destination_account_id=str(A))

    def test_unknown_fields_are_rejected(self) -> None:
        with pytest.raises(ValidationError):
            _transfer(fee="1.00")


class TestFingerprint:
    def test_key_order_does_not_change_hash(self) -> None:
        a = request_fingerprint("POST /v1/transfers", {"x": "1", "y": "2"})
        b = request_fingerprint("POST /v1/transfers", {"y": "2", "x": "1"})
        assert a == b

    def test_different_amount_or_endpoint_changes_hash(self) -> None:
        base = request_fingerprint("POST /v1/transfers", {"amount": "1.0000"})
        assert base != request_fingerprint("POST /v1/transfers", {"amount": "2.0000"})
        assert base != request_fingerprint("POST /v1/deposits", {"amount": "1.0000"})

    def test_equivalent_amounts_hash_equal_after_normalization(self) -> None:
        one = _transfer(amount="100.5").model_dump(mode="json")
        two = _transfer(amount="100.5000").model_dump(mode="json")
        assert request_fingerprint("e", one) == request_fingerprint("e", two)


class TestDatabaseUrl:
    def test_neon_pooled_url_is_adapted_for_asyncpg(self) -> None:
        url, args = normalize_database_url(
            "postgresql://u:p@ep-cool-name-pooler.us-east-2.aws.neon.tech/neondb"
            "?sslmode=require&channel_binding=require"
        )
        assert url.startswith("postgresql+asyncpg://")
        assert "sslmode" not in url
        assert "channel_binding" not in url
        assert "prepared_statement_cache_size=0" in url
        assert args["ssl"] == "require"
        assert args["statement_cache_size"] == 0
        assert callable(args["prepared_statement_name_func"])

    def test_direct_url_keeps_statement_cache(self) -> None:
        url, args = normalize_database_url(
            "postgres://u:p@ep-cool-name.us-east-2.aws.neon.tech/neondb?sslmode=require"
        )
        assert url == "postgresql+asyncpg://u:p@ep-cool-name.us-east-2.aws.neon.tech/neondb"
        assert args == {"ssl": "require"}

    def test_local_url_is_untouched(self) -> None:
        url, args = normalize_database_url("postgresql+asyncpg://ledger:ledger@db:5432/ledger")
        assert url == "postgresql+asyncpg://ledger:ledger@db:5432/ledger"
        assert args == {}
