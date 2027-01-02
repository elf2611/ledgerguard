from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.db.base import Base


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    webhook_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    webhook_secret_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    webhook_secret_kid: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class ApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = (
        CheckConstraint("scope IN ('read_write', 'admin')", name="scope_valid"),
        Index("ix_api_keys_tenant_revoked", "tenant_id", "revoked_at"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=False,
    )
    key_prefix: Mapped[str] = mapped_column(Text, nullable=False)
    key_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    scope: Mapped[str] = mapped_column(Text, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", "currency", name="uq_accounts_tenant_id_currency"),
        CheckConstraint("normal_side IN ('CREDIT', 'DEBIT')", name="normal_side_valid"),
        CheckConstraint("held_minor >= 0", name="held_non_negative"),
        CheckConstraint(
            "allow_overdraft OR (balance_minor >= 0 AND balance_minor - held_minor >= 0)",
            name="overdraft_and_available",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=False,
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    normal_side: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'CREDIT'"))
    name: Mapped[str] = mapped_column(Text, nullable=False)
    balance_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    held_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    allow_overdraft: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class JournalEntry(Base):
    __tablename__ = "journal_entries"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_journal_entries_tenant_id"),
        UniqueConstraint(
            "tenant_id", "id", "currency", name="uq_journal_entries_tenant_id_currency"
        ),
        Index(
            "uq_journal_entries_payment_chain_ref",
            "tenant_id",
            "reference_type",
            "reference_id",
            unique=True,
            postgresql_where=text(
                "reference_type IN ('PAYMENT_CHAIN_CAPTURE', 'PAYMENT_CHAIN_REVERSAL')"
            ),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=False,
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    reference_type: Mapped[str] = mapped_column(Text, nullable=False)
    reference_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    external_reference: Mapped[str | None] = mapped_column(Text, nullable=True)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class JournalLine(Base):
    __tablename__ = "journal_lines"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "entry_id", "currency"],
            ["journal_entries.tenant_id", "journal_entries.id", "journal_entries.currency"],
            ondelete="RESTRICT",
            name="fk_journal_lines_entry_currency",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "account_id", "currency"],
            ["accounts.tenant_id", "accounts.id", "accounts.currency"],
            ondelete="RESTRICT",
            name="fk_journal_lines_account_currency",
        ),
        CheckConstraint(
            "(debit_minor > 0 AND credit_minor = 0) OR (credit_minor > 0 AND debit_minor = 0)",
            name="strict_one_side",
        ),
        Index("ix_journal_lines_tenant_account_entry", "tenant_id", "account_id", "entry_id"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    entry_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    debit_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    credit_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))


class PaymentChain(Base):
    __tablename__ = "payment_chains"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "id", "currency", name="uq_payment_chains_tenant_id_currency"
        ),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint(
            "status IN ('PENDING', 'AUTHORIZED', 'CAPTURED', 'REVERSED', 'FAILED')",
            name="status_valid",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=False,
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'PENDING'"))
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class PaymentLeg(Base):
    __tablename__ = "payment_legs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "chain_id", "seq_no", name="uq_payment_legs_chain_seq"),
        UniqueConstraint("tenant_id", "leg_key", name="uq_payment_legs_tenant_leg_key"),
        ForeignKeyConstraint(
            ["tenant_id", "chain_id", "currency"],
            ["payment_chains.tenant_id", "payment_chains.id", "payment_chains.currency"],
            ondelete="RESTRICT",
            name="fk_payment_legs_chain_currency",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "source_account_id", "currency"],
            ["accounts.tenant_id", "accounts.id", "accounts.currency"],
            ondelete="RESTRICT",
            name="fk_payment_legs_source_account",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "dest_account_id", "currency"],
            ["accounts.tenant_id", "accounts.id", "accounts.currency"],
            ondelete="RESTRICT",
            name="fk_payment_legs_dest_account",
        ),
        CheckConstraint("seq_no IN (1, 2)", name="seq_no_valid"),
        CheckConstraint("op IN ('DEBIT_HOLD', 'CAPTURE', 'REVERSE')", name="op_valid"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint(
            "status IN ('PENDING', 'AUTHORIZED', 'CAPTURED', 'REVERSED', 'FAILED')",
            name="status_valid",
        ),
        CheckConstraint("source_account_id <> dest_account_id", name="distinct_accounts"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    chain_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    seq_no: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    op: Mapped[str] = mapped_column(Text, nullable=False)
    leg_key: Mapped[str] = mapped_column(Text, nullable=False)
    source_account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    dest_account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'PENDING'"))


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("tenant_id", "key", name="uq_idempotency_keys_tenant_key"),
        CheckConstraint("status IN ('IN_PROGRESS', 'COMPLETED')", name="status_valid"),
        CheckConstraint(
            "(status = 'IN_PROGRESS' AND response_status IS NULL AND response_body IS NULL) "
            "OR (status = 'COMPLETED' AND response_status IS NOT NULL)",
            name="status_response_consistent",
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=False,
    )
    key: Mapped[str] = mapped_column(Text, nullable=False)
    request_hash: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    response_status: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'DELIVERED', 'DLQ')",
            name="status_valid",
        ),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint(
            "(status = 'PROCESSING' AND lease_until IS NOT NULL AND claim_token IS NOT NULL) "
            "OR (status <> 'PROCESSING' AND lease_until IS NULL AND claim_token IS NULL)",
            name="processing_lease_consistent",
        ),
        CheckConstraint(
            "(status = 'DELIVERED' AND delivered_at IS NOT NULL) "
            "OR (status <> 'DELIVERED' AND delivered_at IS NULL)",
            name="delivered_at_consistent",
        ),
        Index(
            "ix_outbox_claimable",
            "next_attempt_at",
            "created_at",
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index(
            "ix_outbox_expired_lease",
            "lease_until",
            postgresql_where=text("status = 'PROCESSING'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_token: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class ReconBatch(Base):
    __tablename__ = "recon_batches"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_recon_batches_tenant_id"),
        CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'COMPLETED', 'FAILED')",
            name="status_valid",
        ),
        CheckConstraint("total_rows >= 0", name="total_rows_non_negative"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=False,
    )
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReconItem(Base):
    __tablename__ = "recon_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "batch_id"],
            ["recon_batches.tenant_id", "recon_batches.id"],
            ondelete="RESTRICT",
            name="fk_recon_items_batch",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "journal_entry_id"],
            ["journal_entries.tenant_id", "journal_entries.id"],
            ondelete="RESTRICT",
            name="fk_recon_items_journal_entry",
        ),
        CheckConstraint(
            "discrepancy_type IN ('MISSING_IN_GATEWAY', 'MISSING_IN_LEDGER', "
            "'AMOUNT_MISMATCH', 'DUPLICATE_SETTLEMENT', 'TIMING_DRIFT')",
            name="discrepancy_type_valid",
        ),
        Index("ix_recon_items_cursor", "tenant_id", "batch_id", "id"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    batch_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    discrepancy_type: Mapped[str] = mapped_column(Text, nullable=False)
    journal_entry_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    gateway_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    ledger_amount_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    gateway_amount_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
