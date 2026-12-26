"""Initial 11-table LedgerGuard schema and least-privilege grants.

Revision ID: 001_initial_schema
Revises: None
Create Date: 2026-12-26
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tenants",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("webhook_url", sa.Text(), nullable=True),
        sa.Column("webhook_secret_ciphertext", sa.Text(), nullable=True),
        sa.Column("webhook_secret_kid", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_tenants"),
        schema="ledgerguard",
    )

    op.create_table(
        "api_keys",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("key_prefix", sa.Text(), nullable=False),
        sa.Column("key_hash", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("scope IN ('read_write', 'admin')", name="scope_valid"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["ledgerguard.tenants.id"],
            name="fk_api_keys_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_api_keys"),
        sa.UniqueConstraint("key_hash", name="uq_api_keys_key_hash"),
        schema="ledgerguard",
    )
    op.create_index(
        "ix_api_keys_tenant_revoked",
        "api_keys",
        ["tenant_id", "revoked_at"],
        unique=False,
        schema="ledgerguard",
    )

    op.create_table(
        "accounts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("normal_side", sa.Text(), server_default=sa.text("'CREDIT'"), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("balance_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("held_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("allow_overdraft", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("normal_side IN ('CREDIT', 'DEBIT')", name="normal_side_valid"),
        sa.CheckConstraint("held_minor >= 0", name="held_non_negative"),
        sa.CheckConstraint(
            "allow_overdraft OR (balance_minor >= 0 AND balance_minor - held_minor >= 0)",
            name="overdraft_and_available",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["ledgerguard.tenants.id"],
            name="fk_accounts_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_accounts"),
        sa.UniqueConstraint("tenant_id", "id", "currency", name="uq_accounts_tenant_id_currency"),
        schema="ledgerguard",
    )

    op.create_table(
        "journal_entries",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("reference_type", sa.Text(), nullable=False),
        sa.Column("reference_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["ledgerguard.tenants.id"],
            name="fk_journal_entries_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_journal_entries"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_journal_entries_tenant_id"),
        sa.UniqueConstraint(
            "tenant_id", "id", "currency", name="uq_journal_entries_tenant_id_currency"
        ),
        schema="ledgerguard",
    )

    op.create_table(
        "journal_lines",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("entry_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("debit_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("credit_minor", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.CheckConstraint(
            "(debit_minor > 0 AND credit_minor = 0) OR (credit_minor > 0 AND debit_minor = 0)",
            name="strict_one_side",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "account_id", "currency"],
            [
                "ledgerguard.accounts.tenant_id",
                "ledgerguard.accounts.id",
                "ledgerguard.accounts.currency",
            ],
            name="fk_journal_lines_account_currency",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "entry_id", "currency"],
            [
                "ledgerguard.journal_entries.tenant_id",
                "ledgerguard.journal_entries.id",
                "ledgerguard.journal_entries.currency",
            ],
            name="fk_journal_lines_entry_currency",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_journal_lines"),
        schema="ledgerguard",
    )
    op.create_index(
        "ix_journal_lines_tenant_account_entry",
        "journal_lines",
        ["tenant_id", "account_id", "entry_id"],
        unique=False,
        schema="ledgerguard",
    )

    op.create_table(
        "payment_chains",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'PENDING'"), nullable=False),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount_minor > 0", name="amount_positive"),
        sa.CheckConstraint(
            "status IN ('PENDING', 'AUTHORIZED', 'CAPTURED', 'REVERSED', 'FAILED')",
            name="status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["ledgerguard.tenants.id"],
            name="fk_payment_chains_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_payment_chains"),
        sa.UniqueConstraint(
            "tenant_id", "id", "currency", name="uq_payment_chains_tenant_id_currency"
        ),
        schema="ledgerguard",
    )

    op.create_table(
        "payment_legs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("chain_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("seq_no", sa.SmallInteger(), nullable=False),
        sa.Column("op", sa.Text(), nullable=False),
        sa.Column("leg_key", sa.Text(), nullable=False),
        sa.Column("source_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("dest_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'PENDING'"), nullable=False),
        sa.CheckConstraint("amount_minor > 0", name="amount_positive"),
        sa.CheckConstraint("source_account_id <> dest_account_id", name="distinct_accounts"),
        sa.CheckConstraint("op IN ('DEBIT_HOLD', 'CAPTURE', 'REVERSE')", name="op_valid"),
        sa.CheckConstraint("seq_no IN (1, 2)", name="seq_no_valid"),
        sa.CheckConstraint(
            "status IN ('PENDING', 'AUTHORIZED', 'CAPTURED', 'REVERSED', 'FAILED')",
            name="status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "chain_id", "currency"],
            [
                "ledgerguard.payment_chains.tenant_id",
                "ledgerguard.payment_chains.id",
                "ledgerguard.payment_chains.currency",
            ],
            name="fk_payment_legs_chain_currency",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "dest_account_id", "currency"],
            [
                "ledgerguard.accounts.tenant_id",
                "ledgerguard.accounts.id",
                "ledgerguard.accounts.currency",
            ],
            name="fk_payment_legs_dest_account",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "source_account_id", "currency"],
            [
                "ledgerguard.accounts.tenant_id",
                "ledgerguard.accounts.id",
                "ledgerguard.accounts.currency",
            ],
            name="fk_payment_legs_source_account",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_payment_legs"),
        sa.UniqueConstraint("tenant_id", "chain_id", "seq_no", name="uq_payment_legs_chain_seq"),
        sa.UniqueConstraint("tenant_id", "leg_key", name="uq_payment_legs_tenant_leg_key"),
        schema="ledgerguard",
    )

    op.create_table(
        "idempotency_keys",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("request_hash", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("response_status", sa.SmallInteger(), nullable=True),
        sa.Column("response_body", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(status = 'IN_PROGRESS' AND response_status IS NULL AND response_body IS NULL) "
            "OR (status = 'COMPLETED' AND response_status IS NOT NULL)",
            name="status_response_consistent",
        ),
        sa.CheckConstraint("status IN ('IN_PROGRESS', 'COMPLETED')", name="status_valid"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["ledgerguard.tenants.id"],
            name="fk_idempotency_keys_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_idempotency_keys"),
        sa.UniqueConstraint("tenant_id", "key", name="uq_idempotency_keys_tenant_key"),
        schema="ledgerguard",
    )

    op.create_table(
        "outbox_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claim_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        sa.CheckConstraint(
            "(status = 'PROCESSING' AND lease_until IS NOT NULL AND claim_token IS NOT NULL) "
            "OR (status <> 'PROCESSING' AND lease_until IS NULL AND claim_token IS NULL)",
            name="processing_lease_consistent",
        ),
        sa.CheckConstraint(
            "(status = 'DELIVERED' AND delivered_at IS NOT NULL) "
            "OR (status <> 'DELIVERED' AND delivered_at IS NULL)",
            name="delivered_at_consistent",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'DELIVERED', 'DLQ')",
            name="status_valid",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["ledgerguard.tenants.id"],
            name="fk_outbox_events_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_outbox_events"),
        schema="ledgerguard",
    )
    op.create_index(
        "ix_outbox_claimable",
        "outbox_events",
        ["next_attempt_at", "created_at"],
        unique=False,
        schema="ledgerguard",
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index(
        "ix_outbox_expired_lease",
        "outbox_events",
        ["lease_until"],
        unique=False,
        schema="ledgerguard",
        postgresql_where=sa.text("status = 'PROCESSING'"),
    )

    op.create_table(
        "recon_batches",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("total_rows", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'COMPLETED', 'FAILED')",
            name="status_valid",
        ),
        sa.CheckConstraint("total_rows >= 0", name="total_rows_non_negative"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["ledgerguard.tenants.id"],
            name="fk_recon_batches_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_recon_batches"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_recon_batches_tenant_id"),
        schema="ledgerguard",
    )

    op.create_table(
        "recon_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("batch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("discrepancy_type", sa.Text(), nullable=False),
        sa.Column("journal_entry_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("gateway_ref", sa.Text(), nullable=True),
        sa.Column("ledger_amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("gateway_amount_minor", sa.BigInteger(), nullable=True),
        sa.Column("details", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "discrepancy_type IN ('MISSING_IN_GATEWAY', 'MISSING_IN_LEDGER', "
            "'AMOUNT_MISMATCH', 'DUPLICATE_SETTLEMENT', 'TIMING_DRIFT')",
            name="discrepancy_type_valid",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "batch_id"],
            ["ledgerguard.recon_batches.tenant_id", "ledgerguard.recon_batches.id"],
            name="fk_recon_items_batch",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "journal_entry_id"],
            ["ledgerguard.journal_entries.tenant_id", "ledgerguard.journal_entries.id"],
            name="fk_recon_items_journal_entry",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_recon_items"),
        schema="ledgerguard",
    )
    op.create_index(
        "ix_recon_items_cursor",
        "recon_items",
        ["tenant_id", "batch_id", "id"],
        unique=False,
        schema="ledgerguard",
    )

    # Least-privilege grants for ledgerguard_app (no TRUNCATE, no DELETE, no direct journal writes)
    op.execute("REVOKE ALL ON ALL TABLES IN SCHEMA ledgerguard FROM PUBLIC;")
    op.execute(
        "GRANT SELECT (id, name, webhook_url, created_at) "
        "ON ledgerguard.tenants TO ledgerguard_app;"
    )
    op.execute(
        "GRANT SELECT (id, tenant_id, key_prefix, key_hash, scope, revoked_at, created_at), "
        "INSERT (id, tenant_id, key_prefix, key_hash, scope, revoked_at, created_at), "
        "UPDATE (revoked_at) ON ledgerguard.api_keys TO ledgerguard_app;"
    )
    op.execute(
        "GRANT SELECT (id, tenant_id, currency, normal_side, name, balance_minor, held_minor, "
        "allow_overdraft, created_at), "
        "INSERT (id, tenant_id, currency, normal_side, name, allow_overdraft, created_at) "
        "ON ledgerguard.accounts TO ledgerguard_app;"
    )
    op.execute("GRANT SELECT ON ledgerguard.journal_entries TO ledgerguard_app;")
    op.execute("GRANT SELECT ON ledgerguard.journal_lines TO ledgerguard_app;")
    op.execute(
        "GRANT SELECT, INSERT (id, tenant_id, currency, amount_minor, created_at) "
        "ON ledgerguard.payment_chains TO ledgerguard_app;"
    )
    op.execute(
        "GRANT SELECT, INSERT (id, tenant_id, chain_id, currency, seq_no, op, leg_key, "
        "source_account_id, dest_account_id, amount_minor) "
        "ON ledgerguard.payment_legs TO ledgerguard_app;"
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE (status, response_status, response_body) "
        "ON ledgerguard.idempotency_keys TO ledgerguard_app;"
    )
    op.execute("GRANT SELECT, INSERT ON ledgerguard.outbox_events TO ledgerguard_app;")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE (status, total_rows, completed_at) "
        "ON ledgerguard.recon_batches TO ledgerguard_app;"
    )
    op.execute("GRANT SELECT, INSERT ON ledgerguard.recon_items TO ledgerguard_app;")


def downgrade() -> None:
    op.drop_index("ix_recon_items_cursor", table_name="recon_items", schema="ledgerguard")
    op.drop_table("recon_items", schema="ledgerguard")
    op.drop_table("recon_batches", schema="ledgerguard")
    op.drop_index("ix_outbox_expired_lease", table_name="outbox_events", schema="ledgerguard")
    op.drop_index("ix_outbox_claimable", table_name="outbox_events", schema="ledgerguard")
    op.drop_table("outbox_events", schema="ledgerguard")
    op.drop_table("idempotency_keys", schema="ledgerguard")
    op.drop_table("payment_legs", schema="ledgerguard")
    op.drop_table("payment_chains", schema="ledgerguard")
    op.drop_index(
        "ix_journal_lines_tenant_account_entry",
        table_name="journal_lines",
        schema="ledgerguard",
    )
    op.drop_table("journal_lines", schema="ledgerguard")
    op.drop_table("journal_entries", schema="ledgerguard")
    op.drop_table("accounts", schema="ledgerguard")
    op.drop_index("ix_api_keys_tenant_revoked", table_name="api_keys", schema="ledgerguard")
    op.drop_table("api_keys", schema="ledgerguard")
    op.drop_table("tenants", schema="ledgerguard")
