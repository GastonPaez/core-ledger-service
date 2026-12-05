"""Contratos HTTP (Pydantic v2)."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    model_validator,
)

from app.models import (
    AccountStatus,
    AccountType,
    EntryDirection,
    TransactionStatus,
    TransactionType,
)

SUPPORTED_CURRENCIES = frozenset({"ARS", "USD", "EUR", "BRL", "CLP", "UYU", "MXN"})
FOUR_PLACES = Decimal("0.0001")


def money_str(value: Decimal) -> str:
    return format(value.quantize(FOUR_PLACES), "f")


def _reject_float(value: Any) -> Any:
    # Un float JSON ya perdió precisión antes de llegar acá: se exige string (o entero).
    if isinstance(value, bool | float):
        raise ValueError('los montos deben enviarse como string, p. ej. "1500.50"')
    return value


def _check_currency(value: str) -> str:
    if value not in SUPPORTED_CURRENCIES:
        supported = ", ".join(sorted(SUPPORTED_CURRENCIES))
        raise ValueError(f"moneda no soportada; valores válidos: {supported}")
    return value


Amount = Annotated[
    Decimal,
    BeforeValidator(_reject_float),
    Field(gt=0, max_digits=20, decimal_places=4, allow_inf_nan=False, examples=["1500.50"]),
    AfterValidator(lambda v: v.quantize(FOUR_PLACES)),
]
Currency = Annotated[
    str,
    Field(pattern=r"^[A-Z]{3}$", examples=["ARS"]),
    AfterValidator(_check_currency),
]
MoneyOut = Annotated[Decimal, PlainSerializer(money_str, return_type=str)]
Reference = Annotated[str | None, Field(max_length=255)]


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CreateAccountRequest(RequestModel):
    owner_id: str = Field(min_length=1, max_length=64)
    currency: Currency


class DepositRequest(RequestModel):
    account_id: uuid.UUID
    amount: Amount
    currency: Currency
    reference: Reference = None


class TransferRequest(RequestModel):
    source_account_id: uuid.UUID
    destination_account_id: uuid.UUID
    amount: Amount
    currency: Currency
    reference: Reference = None

    @model_validator(mode="after")
    def _distinct_accounts(self) -> Self:
        if self.source_account_id == self.destination_account_id:
            raise ValueError("la cuenta origen y destino deben ser distintas")
        return self


class ReversalRequest(RequestModel):
    reason: Reference = None


class AccountOut(BaseModel):
    id: uuid.UUID
    owner_id: str
    currency: str
    type: AccountType
    status: AccountStatus
    available_amount: MoneyOut
    held_amount: MoneyOut
    created_at: datetime


class LedgerEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    transaction_id: uuid.UUID
    account_id: uuid.UUID
    direction: EntryDirection
    amount: MoneyOut
    currency: str
    created_at: datetime


class TransactionOut(BaseModel):
    id: uuid.UUID
    type: TransactionType
    status: TransactionStatus
    amount: MoneyOut
    currency: str
    reference: str | None
    parent_transaction_id: uuid.UUID | None
    created_at: datetime
    entries: list[LedgerEntryOut]


class LedgerPage(BaseModel):
    items: list[LedgerEntryOut]
    next_cursor: int | None = Field(description="Pasar como ?cursor= para la página siguiente")


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: dict[str, Any] | None = None


class ErrorResponse(BaseModel):
    error: ErrorDetail
