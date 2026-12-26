"""Webhook encryption key-usage sequence and write-only tenant update grant.

Revision ID: 003_webhook_key_usage_seq
Revises: 002_triggers_and_posting_fn
Create Date: 2026-12-26
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "003_webhook_key_usage_seq"
down_revision: str | None = "002_triggers_and_posting_fn"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE SEQUENCE ledgerguard.webhook_key_usage_seq_k1
        AS BIGINT
        START WITH 1
        INCREMENT BY 1
        MAXVALUE 1000000
        NO CYCLE
        CACHE 1;
        """
    )
    op.execute("REVOKE ALL ON SEQUENCE ledgerguard.webhook_key_usage_seq_k1 FROM PUBLIC;")
    op.execute("GRANT USAGE ON SEQUENCE ledgerguard.webhook_key_usage_seq_k1 TO ledgerguard_app;")
    op.execute(
        "GRANT UPDATE (webhook_url, webhook_secret_ciphertext, webhook_secret_kid) "
        "ON ledgerguard.tenants TO ledgerguard_app;"
    )


def downgrade() -> None:
    op.execute(
        "REVOKE UPDATE (webhook_url, webhook_secret_ciphertext, webhook_secret_kid) "
        "ON ledgerguard.tenants FROM ledgerguard_app;"
    )
    op.execute("DROP SEQUENCE IF EXISTS ledgerguard.webhook_key_usage_seq_k1;")
