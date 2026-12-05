"""Esquema inicial del ledger.

Revision ID: 0001
Revises:
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MONEY = sa.Numeric(20, 4)
TS = sa.DateTime(timezone=True)


def _in(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({quoted})"


def upgrade() -> None:
    op.create_table(
        "accounts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("owner_id", sa.String(64), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name="ck_accounts_currency_iso4217"),
        sa.CheckConstraint(
            _in("type", ("USER_WALLET", "SETTLEMENT", "SYSTEM_FEE")), name="ck_accounts_type"
        ),
        sa.CheckConstraint(
            _in("status", ("ACTIVE", "FROZEN", "CLOSED")), name="ck_accounts_status"
        ),
    )
    op.create_index("ix_accounts_owner_id", "accounts", ["owner_id"])

    op.create_table(
        "account_balances",
        sa.Column(
            "account_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id"),
            primary_key=True,
        ),
        sa.Column("available_amount", MONEY, nullable=False, server_default="0"),
        sa.Column("held_amount", MONEY, nullable=False, server_default="0"),
        sa.Column("version", sa.Integer, nullable=False, server_default="0"),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("held_amount >= 0", name="ck_account_balances_held_non_negative"),
    )

    op.create_table(
        "transactions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("amount", MONEY, nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("reference", sa.String(255)),
        sa.Column(
            "parent_transaction_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("transactions.id"),
        ),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("amount > 0", name="ck_transactions_amount_positive"),
        sa.CheckConstraint(
            _in("type", ("DEPOSIT", "TRANSFER", "REVERSAL")), name="ck_transactions_type"
        ),
        sa.CheckConstraint(_in("status", ("COMPLETED", "FAILED")), name="ck_transactions_status"),
        sa.CheckConstraint(
            "(type = 'REVERSAL') = (parent_transaction_id IS NOT NULL)",
            name="ck_transactions_reversal_has_parent",
        ),
    )
    op.create_index(
        "uq_transactions_single_reversal",
        "transactions",
        ["parent_transaction_id"],
        unique=True,
        postgresql_where=sa.text("type = 'REVERSAL'"),
    )

    op.create_table(
        "ledger_entries",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("transactions.id"),
            nullable=False,
        ),
        sa.Column(
            "account_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("accounts.id"),
            nullable=False,
        ),
        sa.Column("direction", sa.String(20), nullable=False),
        sa.Column("amount", MONEY, nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("amount > 0", name="ck_ledger_entries_amount_positive"),
        sa.CheckConstraint(
            _in("direction", ("DEBIT", "CREDIT")), name="ck_ledger_entries_direction"
        ),
    )
    op.create_index("ix_ledger_entries_transaction_id", "ledger_entries", ["transaction_id"])
    op.create_index("ix_ledger_entries_account_id_id", "ledger_entries", ["account_id", "id"])

    op.create_table(
        "idempotency_keys",
        sa.Column("key", sa.String(255), primary_key=True),
        sa.Column("endpoint", sa.String(255), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("response_code", sa.Integer),
        sa.Column("response_body", postgresql.JSONB),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", TS),
        sa.CheckConstraint(
            _in("status", ("IN_PROGRESS", "COMPLETED")), name="ck_idempotency_keys_status"
        ),
    )

    # --- Garantías a nivel base de datos (defensa en profundidad) ---

    # 1) El ledger es append-only: nadie puede modificar ni borrar asientos.
    op.execute(
        """
        CREATE FUNCTION forbid_ledger_mutation() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'ledger_entries es inmutable: % no permitido', TG_OP
                USING ERRCODE = 'restrict_violation';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER ledger_entries_immutable
        BEFORE UPDATE OR DELETE ON ledger_entries
        FOR EACH ROW EXECUTE FUNCTION forbid_ledger_mutation();
        """
    )

    # 2) Partida doble: al hacer COMMIT, créditos - débitos de cada transacción debe ser 0.
    op.execute(
        """
        CREATE FUNCTION assert_transaction_balanced() RETURNS trigger AS $$
        DECLARE
            diff NUMERIC;
        BEGIN
            SELECT COALESCE(SUM(CASE WHEN direction = 'CREDIT' THEN amount ELSE -amount END), 0)
              INTO diff
              FROM ledger_entries
             WHERE transaction_id = NEW.transaction_id;
            IF diff <> 0 THEN
                RAISE EXCEPTION 'la transacción % no balancea (diferencia=%)',
                    NEW.transaction_id, diff USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER ledger_entries_balanced
        AFTER INSERT ON ledger_entries
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION assert_transaction_balanced();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS ledger_entries_balanced ON ledger_entries")
    op.execute("DROP TRIGGER IF EXISTS ledger_entries_immutable ON ledger_entries")
    op.execute("DROP FUNCTION IF EXISTS assert_transaction_balanced()")
    op.execute("DROP FUNCTION IF EXISTS forbid_ledger_mutation()")
    op.drop_table("idempotency_keys")
    op.drop_table("ledger_entries")
    op.drop_table("transactions")
    op.drop_table("account_balances")
    op.drop_table("accounts")
