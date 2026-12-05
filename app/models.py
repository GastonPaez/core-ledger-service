"""Modelo de datos del ledger de partida doble."""

from __future__ import annotations

import enum
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    Enum,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

MONEY = Numeric(20, 4)


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class AccountType(enum.StrEnum):
    USER_WALLET = "USER_WALLET"
    SETTLEMENT = "SETTLEMENT"
    SYSTEM_FEE = "SYSTEM_FEE"


class AccountStatus(enum.StrEnum):
    ACTIVE = "ACTIVE"
    FROZEN = "FROZEN"
    CLOSED = "CLOSED"


class TransactionType(enum.StrEnum):
    DEPOSIT = "DEPOSIT"
    TRANSFER = "TRANSFER"
    REVERSAL = "REVERSAL"


class TransactionStatus(enum.StrEnum):
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class EntryDirection(enum.StrEnum):
    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


class IdempotencyStatus(enum.StrEnum):
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"


def _enum(enum_cls: type[enum.StrEnum]) -> Enum:
    # Se guarda como VARCHAR + CHECK (definido en la migración): evita la fricción de los
    # ENUM nativos de PostgreSQL al agregar valores.
    return Enum(enum_cls, native_enum=False, length=20, create_constraint=False)


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64), index=True)
    currency: Mapped[str] = mapped_column(String(3))
    type: Mapped[AccountType] = mapped_column(_enum(AccountType))
    status: Mapped[AccountStatus] = mapped_column(_enum(AccountStatus))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )


class AccountBalance(Base):
    """Saldo materializado; se actualiza en la misma transacción que los asientos."""

    __tablename__ = "account_balances"

    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("accounts.id"), primary_key=True
    )
    available_amount: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    held_amount: Mapped[Decimal] = mapped_column(MONEY, default=Decimal("0"))
    version: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        # Una transacción solo puede revertirse una vez.
        Index(
            "uq_transactions_single_reversal",
            "parent_transaction_id",
            unique=True,
            postgresql_where=text("type = 'REVERSAL'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    type: Mapped[TransactionType] = mapped_column(_enum(TransactionType))
    status: Mapped[TransactionStatus] = mapped_column(_enum(TransactionStatus))
    amount: Mapped[Decimal] = mapped_column(MONEY)
    currency: Mapped[str] = mapped_column(String(3))
    reference: Mapped[str | None] = mapped_column(String(255))
    parent_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("transactions.id")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )


class LedgerEntry(Base):
    """Asiento contable inmutable (un trigger bloquea UPDATE/DELETE)."""

    __tablename__ = "ledger_entries"
    __table_args__ = (Index("ix_ledger_entries_account_id_id", "account_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("transactions.id"), index=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("accounts.id"))
    direction: Mapped[EntryDirection] = mapped_column(_enum(EntryDirection))
    amount: Mapped[Decimal] = mapped_column(MONEY)
    currency: Mapped[str] = mapped_column(String(3))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(255))
    request_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[IdempotencyStatus] = mapped_column(_enum(IdempotencyStatus))
    response_code: Mapped[int | None] = mapped_column(Integer)
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
