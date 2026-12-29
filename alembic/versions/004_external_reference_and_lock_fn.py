"""Add journal_entries.external_reference, update post_journal, and add lock_accounts_for_transfer.

Revision ID: 004_ext_ref_and_lock_fn
Revises: 003_webhook_key_usage_seq
Create Date: 2026-12-29
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "004_ext_ref_and_lock_fn"
down_revision: str | None = "003_webhook_key_usage_seq"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Add nullable external_reference column to journal_entries.
    op.add_column(
        "journal_entries",
        sa.Column("external_reference", sa.Text(), nullable=True),
        schema="ledgerguard",
    )

    # 2. Keep draft-to-posted immutability trigger aligned with external_reference.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION ledgerguard.fn_journal_entries_immutability()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        SET search_path = pg_catalog, ledgerguard, pg_temp
        AS $$
        DECLARE
            v_line_count BIGINT;
            v_debit_sum BIGINT;
            v_credit_sum BIGINT;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                IF OLD.posted_at IS NOT NULL THEN
                    RAISE EXCEPTION 'Posted journal entries cannot be deleted'
                        USING ERRCODE = '42501';
                END IF;
                RETURN OLD;
            END IF;

            IF OLD.posted_at IS NOT NULL THEN
                RAISE EXCEPTION 'Posted journal entries are immutable'
                    USING ERRCODE = '42501';
            END IF;

            IF NEW.posted_at IS NULL THEN
                RETURN NEW;
            END IF;

            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
               OR NEW.currency IS DISTINCT FROM OLD.currency
               OR NEW.reference_type IS DISTINCT FROM OLD.reference_type
               OR NEW.reference_id IS DISTINCT FROM OLD.reference_id
               OR NEW.external_reference IS DISTINCT FROM OLD.external_reference
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'Only posted_at may change during draft-to-posted sealing'
                    USING ERRCODE = '42501';
            END IF;

            SELECT
                COUNT(*),
                COALESCE(SUM(jl.debit_minor), 0),
                COALESCE(SUM(jl.credit_minor), 0)
            INTO v_line_count, v_debit_sum, v_credit_sum
            FROM ledgerguard.journal_lines jl
            WHERE jl.entry_id = NEW.id;

            IF v_line_count < 2 THEN
                RAISE EXCEPTION 'Journal entry must have at least 2 lines before posting'
                    USING ERRCODE = '22023';
            END IF;

            IF v_debit_sum <> v_credit_sum OR v_debit_sum <= 0 THEN
                RAISE EXCEPTION 'Journal entry debits (%) must equal credits (%) before posting',
                    v_debit_sum, v_credit_sum
                    USING ERRCODE = '22023';
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )

    # 3. SECURITY DEFINER replacement + narrowly scoped account-locking helper.
    op.execute("SET LOCAL ROLE ledgerguard_definer;")

    # Atomically drop old 7-argument overload so no stale/ambiguous overload remains.
    op.execute(
        "REVOKE ALL ON FUNCTION ledgerguard.post_journal("
        "UUID, CHAR(3), TEXT, UUID, JSONB, TEXT, JSONB) FROM ledgerguard_app;"
    )
    op.execute(
        "DROP FUNCTION ledgerguard.post_journal(UUID, CHAR(3), TEXT, UUID, JSONB, TEXT, JSONB);"
    )

    op.execute(
        """
        CREATE FUNCTION ledgerguard.post_journal(
            p_tenant_id UUID,
            p_currency CHAR(3),
            p_reference_type TEXT,
            p_reference_id UUID,
            p_lines JSONB,
            p_outbox_event_type TEXT DEFAULT NULL,
            p_outbox_payload JSONB DEFAULT NULL,
            p_external_reference TEXT DEFAULT NULL
        )
        RETURNS UUID
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, ledgerguard, pg_temp
        AS $$
        DECLARE
            v_entry_id UUID := pg_catalog.gen_random_uuid();
            v_line JSONB;
            v_account_id UUID;
            v_debit_text TEXT;
            v_credit_text TEXT;
            v_debit BIGINT;
            v_credit BIGINT;
            v_total_debit BIGINT := 0;
            v_total_credit BIGINT := 0;
            v_distinct_count INT := 0;
            v_locked_count INT := 0;
            v_acc RECORD;
            v_delta BIGINT;
            v_new_balance BIGINT;
            v_ext_ref TEXT := NULL;
        BEGIN
            IF p_tenant_id IS NULL OR p_currency IS NULL OR p_reference_type IS NULL
               OR p_reference_id IS NULL OR p_lines IS NULL THEN
                RAISE EXCEPTION 'Required posting parameters must not be NULL'
                    USING ERRCODE = '22023';
            END IF;

            IF p_external_reference IS NOT NULL THEN
                v_ext_ref := pg_catalog.btrim(p_external_reference);
                IF v_ext_ref = '' OR pg_catalog.char_length(v_ext_ref) > 255 THEN
                    RAISE EXCEPTION 'p_external_reference must be 1..255 non-whitespace chars'
                        USING ERRCODE = '22023';
                END IF;
            END IF;

            IF pg_catalog.jsonb_typeof(p_lines) <> 'array'
               OR pg_catalog.jsonb_array_length(p_lines) < 2 THEN
                RAISE EXCEPTION 'p_lines must be a JSON array with at least 2 lines'
                    USING ERRCODE = '22023';
            END IF;

            IF (p_outbox_event_type IS NULL) <> (p_outbox_payload IS NULL) THEN
                RAISE EXCEPTION 'p_outbox_event_type and p_outbox_payload must both be set or NULL'
                    USING ERRCODE = '22023';
            END IF;

            FOR v_line IN SELECT value FROM pg_catalog.jsonb_array_elements(p_lines)
            LOOP
                IF pg_catalog.jsonb_typeof(v_line) <> 'object' THEN
                    RAISE EXCEPTION 'Each journal line must be a JSON object'
                        USING ERRCODE = '22023';
                END IF;

                v_account_id := (v_line ->> 'account_id')::UUID;
                v_debit_text := v_line ->> 'debit_minor';
                v_credit_text := v_line ->> 'credit_minor';

                IF v_account_id IS NULL
                   OR v_debit_text IS NULL OR v_debit_text !~ '^[0-9]+$'
                   OR v_credit_text IS NULL OR v_credit_text !~ '^[0-9]+$' THEN
                    RAISE EXCEPTION 'Line amounts must be non-negative integers (no floats)'
                        USING ERRCODE = '22023';
                END IF;

                v_debit := v_debit_text::BIGINT;
                v_credit := v_credit_text::BIGINT;

                IF NOT ((v_debit > 0 AND v_credit = 0) OR (v_credit > 0 AND v_debit = 0)) THEN
                    RAISE EXCEPTION 'Each line must have strictly one positive amount'
                        USING ERRCODE = '22023';
                END IF;

                v_total_debit := v_total_debit + v_debit;
                v_total_credit := v_total_credit + v_credit;
            END LOOP;

            IF v_total_debit <> v_total_credit OR v_total_debit <= 0 THEN
                RAISE EXCEPTION 'Unbalanced journal entry: debits (%) <> credits (%)',
                    v_total_debit, v_total_credit
                    USING ERRCODE = '22023';
            END IF;

            SELECT COUNT(DISTINCT (el ->> 'account_id')::UUID)
            INTO v_distinct_count
            FROM pg_catalog.jsonb_array_elements(p_lines) el;

            FOR v_acc IN
                SELECT
                    a.id,
                    a.tenant_id,
                    a.currency,
                    a.normal_side,
                    a.balance_minor,
                    a.held_minor,
                    a.allow_overdraft,
                    agg.sum_debit,
                    agg.sum_credit
                FROM ledgerguard.accounts a
                JOIN (
                    SELECT
                        (el ->> 'account_id')::UUID AS account_id,
                        COALESCE(SUM((el ->> 'debit_minor')::BIGINT), 0)::BIGINT AS sum_debit,
                        COALESCE(SUM((el ->> 'credit_minor')::BIGINT), 0)::BIGINT AS sum_credit
                    FROM pg_catalog.jsonb_array_elements(p_lines) el
                    GROUP BY 1
                ) agg ON agg.account_id = a.id
                ORDER BY a.id
                FOR UPDATE OF a
            LOOP
                v_locked_count := v_locked_count + 1;

                IF v_acc.tenant_id <> p_tenant_id THEN
                    RAISE EXCEPTION 'Account % does not belong to tenant %', v_acc.id, p_tenant_id
                        USING ERRCODE = '42501';
                END IF;

                IF v_acc.currency <> p_currency THEN
                    RAISE EXCEPTION 'Account % currency (%) mismatches journal currency (%)',
                        v_acc.id, v_acc.currency, p_currency
                        USING ERRCODE = '22023';
                END IF;

                IF v_acc.normal_side = 'CREDIT' THEN
                    v_delta := v_acc.sum_credit - v_acc.sum_debit;
                ELSE
                    v_delta := v_acc.sum_debit - v_acc.sum_credit;
                END IF;

                v_new_balance := v_acc.balance_minor + v_delta;

                IF NOT v_acc.allow_overdraft
                   AND (v_new_balance < 0 OR (v_new_balance - v_acc.held_minor) < 0) THEN
                    RAISE EXCEPTION 'Insufficient available funds on account %', v_acc.id
                        USING ERRCODE = 'P0001';
                END IF;

                UPDATE ledgerguard.accounts
                SET balance_minor = v_new_balance
                WHERE id = v_acc.id AND tenant_id = p_tenant_id;
            END LOOP;

            IF v_locked_count <> v_distinct_count THEN
                RAISE EXCEPTION 'One or more referenced accounts do not exist'
                    USING ERRCODE = 'P0002';
            END IF;

            INSERT INTO ledgerguard.journal_entries
                (id, tenant_id, currency, reference_type, reference_id,
                 external_reference, posted_at)
            VALUES
                (v_entry_id, p_tenant_id, p_currency, p_reference_type, p_reference_id,
                 v_ext_ref, NULL);

            INSERT INTO ledgerguard.journal_lines
                (id, tenant_id, entry_id, account_id, currency, debit_minor, credit_minor)
            SELECT
                pg_catalog.gen_random_uuid(),
                p_tenant_id,
                v_entry_id,
                (el ->> 'account_id')::UUID,
                p_currency,
                (el ->> 'debit_minor')::BIGINT,
                (el ->> 'credit_minor')::BIGINT
            FROM pg_catalog.jsonb_array_elements(p_lines) el;

            UPDATE ledgerguard.journal_entries
            SET posted_at = pg_catalog.now()
            WHERE id = v_entry_id AND tenant_id = p_tenant_id;

            IF p_outbox_event_type IS NOT NULL THEN
                INSERT INTO ledgerguard.outbox_events
                    (id, tenant_id, event_type, payload, status)
                VALUES
                    (pg_catalog.gen_random_uuid(), p_tenant_id, p_outbox_event_type,
                     p_outbox_payload, 'PENDING');
            END IF;

            RETURN v_entry_id;
        END;
        $$;
        """
    )
    op.execute(
        "REVOKE ALL ON FUNCTION ledgerguard.post_journal("
        "UUID, CHAR(3), TEXT, UUID, JSONB, TEXT, JSONB, TEXT) FROM PUBLIC;"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION ledgerguard.post_journal("
        "UUID, CHAR(3), TEXT, UUID, JSONB, TEXT, JSONB, TEXT) TO ledgerguard_app;"
    )

    op.execute(
        """
        CREATE FUNCTION ledgerguard.lock_accounts_for_transfer(
            p_tenant_id UUID,
            p_account_ids UUID[]
        )
        RETURNS TABLE (
            id UUID,
            tenant_id UUID,
            currency VARCHAR(3),
            normal_side TEXT,
            name TEXT,
            balance_minor BIGINT,
            held_minor BIGINT,
            allow_overdraft BOOLEAN,
            created_at TIMESTAMPTZ
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, ledgerguard, pg_temp
        AS $$
        BEGIN
            IF p_tenant_id IS NULL OR p_account_ids IS NULL THEN
                RAISE EXCEPTION 'p_tenant_id and p_account_ids must not be NULL'
                    USING ERRCODE = '22023';
            END IF;

            RETURN QUERY
            SELECT
                a.id,
                a.tenant_id,
                a.currency,
                a.normal_side,
                a.name,
                a.balance_minor,
                a.held_minor,
                a.allow_overdraft,
                a.created_at
            FROM ledgerguard.accounts a
            WHERE a.tenant_id = p_tenant_id
              AND a.id = ANY(p_account_ids)
            ORDER BY a.id ASC
            FOR UPDATE OF a;
        END;
        $$;
        """
    )
    op.execute(
        "REVOKE ALL ON FUNCTION ledgerguard.lock_accounts_for_transfer(UUID, UUID[]) FROM PUBLIC;"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION ledgerguard.lock_accounts_for_transfer(UUID, UUID[]) "
        "TO ledgerguard_app;"
    )
    op.execute("RESET ROLE;")


def downgrade() -> None:
    op.execute("SET LOCAL ROLE ledgerguard_definer;")
    op.execute(
        "REVOKE ALL ON FUNCTION ledgerguard.lock_accounts_for_transfer(UUID, UUID[]) "
        "FROM ledgerguard_app;"
    )
    op.execute("DROP FUNCTION IF EXISTS ledgerguard.lock_accounts_for_transfer(UUID, UUID[]);")

    op.execute(
        "REVOKE ALL ON FUNCTION ledgerguard.post_journal("
        "UUID, CHAR(3), TEXT, UUID, JSONB, TEXT, JSONB, TEXT) FROM ledgerguard_app;"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS ledgerguard.post_journal("
        "UUID, CHAR(3), TEXT, UUID, JSONB, TEXT, JSONB, TEXT);"
    )

    op.execute(
        """
        CREATE FUNCTION ledgerguard.post_journal(
            p_tenant_id UUID,
            p_currency CHAR(3),
            p_reference_type TEXT,
            p_reference_id UUID,
            p_lines JSONB,
            p_outbox_event_type TEXT DEFAULT NULL,
            p_outbox_payload JSONB DEFAULT NULL
        )
        RETURNS UUID
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, ledgerguard, pg_temp
        AS $$
        DECLARE
            v_entry_id UUID := pg_catalog.gen_random_uuid();
            v_line JSONB;
            v_account_id UUID;
            v_debit_text TEXT;
            v_credit_text TEXT;
            v_debit BIGINT;
            v_credit BIGINT;
            v_total_debit BIGINT := 0;
            v_total_credit BIGINT := 0;
            v_distinct_count INT := 0;
            v_locked_count INT := 0;
            v_acc RECORD;
            v_delta BIGINT;
            v_new_balance BIGINT;
        BEGIN
            IF p_tenant_id IS NULL OR p_currency IS NULL OR p_reference_type IS NULL
               OR p_reference_id IS NULL OR p_lines IS NULL THEN
                RAISE EXCEPTION 'Required posting parameters must not be NULL'
                    USING ERRCODE = '22023';
            END IF;

            IF pg_catalog.jsonb_typeof(p_lines) <> 'array'
               OR pg_catalog.jsonb_array_length(p_lines) < 2 THEN
                RAISE EXCEPTION 'p_lines must be a JSON array with at least 2 lines'
                    USING ERRCODE = '22023';
            END IF;

            IF (p_outbox_event_type IS NULL) <> (p_outbox_payload IS NULL) THEN
                RAISE EXCEPTION 'p_outbox_event_type and p_outbox_payload must both be set or NULL'
                    USING ERRCODE = '22023';
            END IF;

            FOR v_line IN SELECT value FROM pg_catalog.jsonb_array_elements(p_lines)
            LOOP
                IF pg_catalog.jsonb_typeof(v_line) <> 'object' THEN
                    RAISE EXCEPTION 'Each journal line must be a JSON object'
                        USING ERRCODE = '22023';
                END IF;

                v_account_id := (v_line ->> 'account_id')::UUID;
                v_debit_text := v_line ->> 'debit_minor';
                v_credit_text := v_line ->> 'credit_minor';

                IF v_account_id IS NULL
                   OR v_debit_text IS NULL OR v_debit_text !~ '^[0-9]+$'
                   OR v_credit_text IS NULL OR v_credit_text !~ '^[0-9]+$' THEN
                    RAISE EXCEPTION 'Line amounts must be non-negative integers (no floats)'
                        USING ERRCODE = '22023';
                END IF;

                v_debit := v_debit_text::BIGINT;
                v_credit := v_credit_text::BIGINT;

                IF NOT ((v_debit > 0 AND v_credit = 0) OR (v_credit > 0 AND v_debit = 0)) THEN
                    RAISE EXCEPTION 'Each line must have strictly one positive amount'
                        USING ERRCODE = '22023';
                END IF;

                v_total_debit := v_total_debit + v_debit;
                v_total_credit := v_total_credit + v_credit;
            END LOOP;

            IF v_total_debit <> v_total_credit OR v_total_debit <= 0 THEN
                RAISE EXCEPTION 'Unbalanced journal entry: debits (%) <> credits (%)',
                    v_total_debit, v_total_credit
                    USING ERRCODE = '22023';
            END IF;

            SELECT COUNT(DISTINCT (el ->> 'account_id')::UUID)
            INTO v_distinct_count
            FROM pg_catalog.jsonb_array_elements(p_lines) el;

            FOR v_acc IN
                SELECT
                    a.id,
                    a.tenant_id,
                    a.currency,
                    a.normal_side,
                    a.balance_minor,
                    a.held_minor,
                    a.allow_overdraft,
                    agg.sum_debit,
                    agg.sum_credit
                FROM ledgerguard.accounts a
                JOIN (
                    SELECT
                        (el ->> 'account_id')::UUID AS account_id,
                        COALESCE(SUM((el ->> 'debit_minor')::BIGINT), 0)::BIGINT AS sum_debit,
                        COALESCE(SUM((el ->> 'credit_minor')::BIGINT), 0)::BIGINT AS sum_credit
                    FROM pg_catalog.jsonb_array_elements(p_lines) el
                    GROUP BY 1
                ) agg ON agg.account_id = a.id
                ORDER BY a.id
                FOR UPDATE OF a
            LOOP
                v_locked_count := v_locked_count + 1;

                IF v_acc.tenant_id <> p_tenant_id THEN
                    RAISE EXCEPTION 'Account % does not belong to tenant %', v_acc.id, p_tenant_id
                        USING ERRCODE = '42501';
                END IF;

                IF v_acc.currency <> p_currency THEN
                    RAISE EXCEPTION 'Account % currency (%) mismatches journal currency (%)',
                        v_acc.id, v_acc.currency, p_currency
                        USING ERRCODE = '22023';
                END IF;

                IF v_acc.normal_side = 'CREDIT' THEN
                    v_delta := v_acc.sum_credit - v_acc.sum_debit;
                ELSE
                    v_delta := v_acc.sum_debit - v_acc.sum_credit;
                END IF;

                v_new_balance := v_acc.balance_minor + v_delta;

                IF NOT v_acc.allow_overdraft
                   AND (v_new_balance < 0 OR (v_new_balance - v_acc.held_minor) < 0) THEN
                    RAISE EXCEPTION 'Insufficient available funds on account %', v_acc.id
                        USING ERRCODE = 'P0001';
                END IF;

                UPDATE ledgerguard.accounts
                SET balance_minor = v_new_balance
                WHERE id = v_acc.id AND tenant_id = p_tenant_id;
            END LOOP;

            IF v_locked_count <> v_distinct_count THEN
                RAISE EXCEPTION 'One or more referenced accounts do not exist'
                    USING ERRCODE = 'P0002';
            END IF;

            INSERT INTO ledgerguard.journal_entries
                (id, tenant_id, currency, reference_type, reference_id, posted_at)
            VALUES
                (v_entry_id, p_tenant_id, p_currency, p_reference_type, p_reference_id, NULL);

            INSERT INTO ledgerguard.journal_lines
                (id, tenant_id, entry_id, account_id, currency, debit_minor, credit_minor)
            SELECT
                pg_catalog.gen_random_uuid(),
                p_tenant_id,
                v_entry_id,
                (el ->> 'account_id')::UUID,
                p_currency,
                (el ->> 'debit_minor')::BIGINT,
                (el ->> 'credit_minor')::BIGINT
            FROM pg_catalog.jsonb_array_elements(p_lines) el;

            UPDATE ledgerguard.journal_entries
            SET posted_at = pg_catalog.now()
            WHERE id = v_entry_id AND tenant_id = p_tenant_id;

            IF p_outbox_event_type IS NOT NULL THEN
                INSERT INTO ledgerguard.outbox_events
                    (id, tenant_id, event_type, payload, status)
                VALUES
                    (pg_catalog.gen_random_uuid(), p_tenant_id, p_outbox_event_type,
                     p_outbox_payload, 'PENDING');
            END IF;

            RETURN v_entry_id;
        END;
        $$;
        """
    )
    op.execute(
        "REVOKE ALL ON FUNCTION ledgerguard.post_journal("
        "UUID, CHAR(3), TEXT, UUID, JSONB, TEXT, JSONB) FROM PUBLIC;"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION ledgerguard.post_journal("
        "UUID, CHAR(3), TEXT, UUID, JSONB, TEXT, JSONB) TO ledgerguard_app;"
    )
    op.execute("RESET ROLE;")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION ledgerguard.fn_journal_entries_immutability()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        SET search_path = pg_catalog, ledgerguard, pg_temp
        AS $$
        DECLARE
            v_line_count BIGINT;
            v_debit_sum BIGINT;
            v_credit_sum BIGINT;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                IF OLD.posted_at IS NOT NULL THEN
                    RAISE EXCEPTION 'Posted journal entries cannot be deleted'
                        USING ERRCODE = '42501';
                END IF;
                RETURN OLD;
            END IF;

            IF OLD.posted_at IS NOT NULL THEN
                RAISE EXCEPTION 'Posted journal entries are immutable'
                    USING ERRCODE = '42501';
            END IF;

            IF NEW.posted_at IS NULL THEN
                RETURN NEW;
            END IF;

            IF NEW.id IS DISTINCT FROM OLD.id
               OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
               OR NEW.currency IS DISTINCT FROM OLD.currency
               OR NEW.reference_type IS DISTINCT FROM OLD.reference_type
               OR NEW.reference_id IS DISTINCT FROM OLD.reference_id
               OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                RAISE EXCEPTION 'Only posted_at may change during draft-to-posted sealing'
                    USING ERRCODE = '42501';
            END IF;

            SELECT
                COUNT(*),
                COALESCE(SUM(jl.debit_minor), 0),
                COALESCE(SUM(jl.credit_minor), 0)
            INTO v_line_count, v_debit_sum, v_credit_sum
            FROM ledgerguard.journal_lines jl
            WHERE jl.entry_id = NEW.id;

            IF v_line_count < 2 THEN
                RAISE EXCEPTION 'Journal entry must have at least 2 lines before posting'
                    USING ERRCODE = '22023';
            END IF;

            IF v_debit_sum <> v_credit_sum OR v_debit_sum <= 0 THEN
                RAISE EXCEPTION 'Journal entry debits (%) must equal credits (%) before posting',
                    v_debit_sum, v_credit_sum
                    USING ERRCODE = '22023';
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )

    op.drop_column("journal_entries", "external_reference", schema="ledgerguard")
