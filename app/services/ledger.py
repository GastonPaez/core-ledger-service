"""Casos de uso del ledger.

Las funciones que mueven dinero (``deposit``, ``transfer``, ``reverse``) asumen que el
llamador ya abrió una transacción: así el registro de idempotencia y los asientos se
confirman en un único COMMIT.
"""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import errors
from app.models import (
    Account,
    AccountBalance,
    AccountStatus,
    AccountType,
    EntryDirection,
    LedgerEntry,
    Transaction,
    TransactionStatus,
    TransactionType,
    utcnow,
)
from app.schemas import (
    AccountOut,
    CreateAccountRequest,
    DepositRequest,
    LedgerEntryOut,
    LedgerPage,
    ReversalRequest,
    TransactionOut,
    TransferRequest,
    money_str,
)

# Las cuentas de liquidación (contrapartida de los depósitos externos) tienen un id
# determinista por moneda, para poder crearlas de forma idempotente y sin coordinación.
SETTLEMENT_NAMESPACE = uuid.UUID("0c6f5a52-8a3c-4c1e-9a43-5d1b2f0e7a10")
SYSTEM_OWNER = "system"


@dataclass(frozen=True, slots=True)
class Leg:
    account_id: uuid.UUID
    direction: EntryDirection
    amount: Decimal


@dataclass(slots=True)
class LockedAccount:
    account: Account
    balance: AccountBalance


def settlement_account_id(currency: str) -> uuid.UUID:
    return uuid.uuid5(SETTLEMENT_NAMESPACE, f"settlement:{currency}")


def account_out(account: Account, balance: AccountBalance) -> AccountOut:
    return AccountOut(
        id=account.id,
        owner_id=account.owner_id,
        currency=account.currency,
        type=account.type,
        status=account.status,
        available_amount=balance.available_amount,
        held_amount=balance.held_amount,
        created_at=account.created_at,
    )


def transaction_out(txn: Transaction, entries: Sequence[LedgerEntry]) -> TransactionOut:
    return TransactionOut(
        id=txn.id,
        type=txn.type,
        status=txn.status,
        amount=txn.amount,
        currency=txn.currency,
        reference=txn.reference,
        parent_transaction_id=txn.parent_transaction_id,
        created_at=txn.created_at,
        entries=[LedgerEntryOut.model_validate(e) for e in entries],
    )


# --------------------------------------------------------------------------- lecturas


async def create_account(session: AsyncSession, request: CreateAccountRequest) -> AccountOut:
    now = utcnow()
    account = Account(
        id=uuid.uuid4(),
        owner_id=request.owner_id,
        currency=request.currency,
        type=AccountType.USER_WALLET,
        status=AccountStatus.ACTIVE,
        created_at=now,
    )
    balance = AccountBalance(
        account_id=account.id,
        available_amount=Decimal("0"),
        held_amount=Decimal("0"),
        version=0,
        updated_at=now,
    )
    # Sin relationship() el ORM no garantiza el orden de INSERT entre tablas: se fuerza.
    session.add(account)
    await session.flush()
    session.add(balance)
    await session.flush()
    return account_out(account, balance)


async def get_account(session: AsyncSession, account_id: uuid.UUID) -> AccountOut:
    row = (
        await session.execute(
            select(Account, AccountBalance)
            .join(AccountBalance, AccountBalance.account_id == Account.id)
            .where(Account.id == account_id)
        )
    ).one_or_none()
    if row is None:
        raise errors.NotFound(f"La cuenta {account_id} no existe")
    return account_out(row[0], row[1])


async def list_ledger(
    session: AsyncSession, account_id: uuid.UUID, *, limit: int, cursor: int | None
) -> LedgerPage:
    if await session.get(Account, account_id) is None:
        raise errors.NotFound(f"La cuenta {account_id} no existe")

    stmt = select(LedgerEntry).where(LedgerEntry.account_id == account_id)
    if cursor is not None:
        stmt = stmt.where(LedgerEntry.id < cursor)
    stmt = stmt.order_by(LedgerEntry.id.desc()).limit(limit + 1)  # keyset pagination

    rows = list((await session.scalars(stmt)).all())
    has_more = len(rows) > limit
    rows = rows[:limit]
    return LedgerPage(
        items=[LedgerEntryOut.model_validate(r) for r in rows],
        next_cursor=rows[-1].id if has_more and rows else None,
    )


# ------------------------------------------------------------------ movimientos de dinero


async def deposit(session: AsyncSession, request: DepositRequest) -> TransactionOut:
    settlement_id = await _ensure_settlement_account(session, request.currency)
    locked = await _lock_accounts(session, [request.account_id, settlement_id])
    _ensure_wallet_usable(locked[request.account_id].account, request.currency)

    txn = _new_transaction(
        TransactionType.DEPOSIT, request.amount, request.currency, request.reference
    )
    session.add(txn)
    entries = await _post_entries(
        session,
        txn,
        [
            Leg(settlement_id, EntryDirection.DEBIT, request.amount),
            Leg(request.account_id, EntryDirection.CREDIT, request.amount),
        ],
        locked,
    )
    return transaction_out(txn, entries)


async def transfer(session: AsyncSession, request: TransferRequest) -> TransactionOut:
    source_id, destination_id = request.source_account_id, request.destination_account_id
    locked = await _lock_accounts(session, [source_id, destination_id])
    _ensure_wallet_usable(locked[source_id].account, request.currency)
    _ensure_wallet_usable(locked[destination_id].account, request.currency)

    txn = _new_transaction(
        TransactionType.TRANSFER, request.amount, request.currency, request.reference
    )
    session.add(txn)
    entries = await _post_entries(
        session,
        txn,
        [
            Leg(source_id, EntryDirection.DEBIT, request.amount),
            Leg(destination_id, EntryDirection.CREDIT, request.amount),
        ],
        locked,
    )
    return transaction_out(txn, entries)


async def reverse(
    session: AsyncSession, transaction_id: uuid.UUID, request: ReversalRequest
) -> TransactionOut:
    # Bloquear la transacción original serializa reversas concurrentes de la misma operación.
    original = await session.scalar(
        select(Transaction)
        .where(Transaction.id == transaction_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if original is None:
        raise errors.NotFound(f"La transacción {transaction_id} no existe")
    if original.type == TransactionType.REVERSAL:
        raise errors.InvalidReversal("Una reversa no puede revertirse")
    if original.status != TransactionStatus.COMPLETED:
        raise errors.InvalidReversal("Solo se pueden revertir transacciones COMPLETED")

    already = await session.scalar(
        select(Transaction.id).where(
            Transaction.parent_transaction_id == transaction_id,
            Transaction.type == TransactionType.REVERSAL,
        )
    )
    if already is not None:
        raise errors.AlreadyReversed(
            f"La transacción {transaction_id} ya fue revertida",
            details={"reversal_transaction_id": str(already)},
        )

    original_entries = (
        await session.scalars(
            select(LedgerEntry)
            .where(LedgerEntry.transaction_id == transaction_id)
            .order_by(LedgerEntry.id)
        )
    ).all()
    locked = await _lock_accounts(session, (e.account_id for e in original_entries))
    for item in locked.values():
        if item.account.status == AccountStatus.CLOSED:
            raise errors.AccountNotActive(f"La cuenta {item.account.id} está cerrada")

    txn = _new_transaction(
        TransactionType.REVERSAL,
        original.amount,
        original.currency,
        request.reason,
        parent_transaction_id=original.id,
    )
    session.add(txn)
    entries = await _post_entries(
        session,
        txn,
        [Leg(e.account_id, _opposite(e.direction), e.amount) for e in original_entries],
        locked,
    )
    return transaction_out(txn, entries)


# ------------------------------------------------------------------------- internos


def _opposite(direction: EntryDirection) -> EntryDirection:
    return EntryDirection.CREDIT if direction == EntryDirection.DEBIT else EntryDirection.DEBIT


def _new_transaction(
    kind: TransactionType,
    amount: Decimal,
    currency: str,
    reference: str | None,
    *,
    parent_transaction_id: uuid.UUID | None = None,
) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        type=kind,
        status=TransactionStatus.COMPLETED,
        amount=amount,
        currency=currency,
        reference=reference,
        parent_transaction_id=parent_transaction_id,
        created_at=utcnow(),
    )


def _ensure_wallet_usable(account: Account, currency: str) -> None:
    if account.type != AccountType.USER_WALLET:
        raise errors.InvalidAccountType(f"La cuenta {account.id} no es una billetera de usuario")
    if account.status != AccountStatus.ACTIVE:
        raise errors.AccountNotActive(
            f"La cuenta {account.id} no está activa", details={"status": account.status.value}
        )
    if account.currency != currency:
        raise errors.CurrencyMismatch(
            f"La cuenta {account.id} opera en {account.currency}, no en {currency}"
        )


async def _ensure_settlement_account(session: AsyncSession, currency: str) -> uuid.UUID:
    account_id = settlement_account_id(currency)
    now = utcnow()
    await session.execute(
        pg_insert(Account)
        .values(
            id=account_id,
            owner_id=SYSTEM_OWNER,
            currency=currency,
            type=AccountType.SETTLEMENT,
            status=AccountStatus.ACTIVE,
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=[Account.id])
    )
    await session.execute(
        pg_insert(AccountBalance)
        .values(
            account_id=account_id,
            available_amount=Decimal("0"),
            held_amount=Decimal("0"),
            version=0,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[AccountBalance.account_id])
    )
    return account_id


async def _lock_accounts(
    session: AsyncSession, account_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, LockedAccount]:
    """Bloquea (SELECT ... FOR UPDATE) cuentas y saldos en orden ascendente de id.

    Todas las operaciones adquieren los locks en el mismo orden global, por lo que dos
    transferencias cruzadas (A→B y B→A) se serializan en lugar de producir un deadlock.
    Se bloquea fila por fila para que el orden no dependa del plan de ejecución.
    """
    locked: dict[uuid.UUID, LockedAccount] = {}
    for account_id in sorted(set(account_ids)):
        row = (
            await session.execute(
                select(Account, AccountBalance)
                .join(AccountBalance, AccountBalance.account_id == Account.id)
                .where(Account.id == account_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if row is None:
            raise errors.NotFound(f"La cuenta {account_id} no existe")
        locked[account_id] = LockedAccount(account=row[0], balance=row[1])
    return locked


async def _post_entries(
    session: AsyncSession,
    txn: Transaction,
    legs: Sequence[Leg],
    locked: dict[uuid.UUID, LockedAccount],
) -> list[LedgerEntry]:
    """Inserta los asientos y actualiza los saldos materializados (todo o nada)."""
    deltas: dict[uuid.UUID, Decimal] = {}
    for leg in legs:
        signed = leg.amount if leg.direction == EntryDirection.CREDIT else -leg.amount
        deltas[leg.account_id] = deltas.get(leg.account_id, Decimal("0")) + signed

    # Validar todo antes de mutar nada.
    for account_id, delta in deltas.items():
        item = locked[account_id]
        projected = item.balance.available_amount + delta
        if item.account.type == AccountType.USER_WALLET and projected < 0:
            raise errors.InsufficientFunds(
                f"Saldo insuficiente en la cuenta {account_id}",
                details={
                    "available_amount": money_str(item.balance.available_amount),
                    "required_amount": money_str(-delta),
                },
            )

    # La transacción debe existir antes que sus asientos (FK).
    await session.flush()

    now = utcnow()
    for account_id, delta in deltas.items():
        balance = locked[account_id].balance
        balance.available_amount = balance.available_amount + delta
        balance.version = balance.version + 1
        balance.updated_at = now

    entries = [
        LedgerEntry(
            transaction_id=txn.id,
            account_id=leg.account_id,
            direction=leg.direction,
            amount=leg.amount,
            currency=txn.currency,
            created_at=now,
        )
        for leg in legs
    ]
    session.add_all(entries)
    await session.flush()
    return entries
