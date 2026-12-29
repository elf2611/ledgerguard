"""Harden post_journal pre-lock tenant filtering (F-01) and outbox entry ID (F-02).

Revision ID: 005_harden_post_journal
Revises: 004_ext_ref_and_lock_fn
Create Date: 2026-12-29
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "005_harden_post_journal"
down_revision: str | None = "004_ext_ref_and_lock_fn"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL ROLE ledgerguard_definer;")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION ledgerguard.post_journal(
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
            v_authoritative_outbox_payload JSONB;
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

            IF p_outbox_payload IS NOT NULL
               AND pg_catalog.jsonb_typeof(p_outbox_payload) <> 'object' THEN
                RAISE EXCEPTION 'p_outbox_payload must be a JSON object'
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

            -- F-01: Filter by p_tenant_id BEFORE locking so foreign-tenant rows are never locked
            -- and foreign/nonexistent accounts both return identical P0002 (no existence oracle).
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
                WHERE a.tenant_id = p_tenant_id
                ORDER BY a.id
                FOR UPDATE OF a
            LOOP
                v_locked_count := v_locked_count + 1;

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
                -- F-02: Server-generated journal_entry_id authoritatively overrides caller JSON.
                v_authoritative_outbox_payload :=
                    p_outbox_payload
                    || pg_catalog.jsonb_build_object('journal_entry_id', v_entry_id::TEXT);

                INSERT INTO ledgerguard.outbox_events
                    (id, tenant_id, event_type, payload, status)
                VALUES
                    (pg_catalog.gen_random_uuid(), p_tenant_id, p_outbox_event_type,
                     v_authoritative_outbox_payload, 'PENDING');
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
    op.execute("RESET ROLE;")


def downgrade() -> None:
    op.execute("SET LOCAL ROLE ledgerguard_definer;")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION ledgerguard.post_journal(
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
    op.execute("RESET ROLE;")
