"""Add adjust_account_holds SECURITY DEFINER function, chain status grants, and unique ref index.

Revision ID: 006_payment_chain_holds
Revises: 005_harden_post_journal
Create Date: 2027-01-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "006_payment_chain_holds"
down_revision: str | None = "005_harden_post_journal"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Grant held_minor UPDATE strictly to ledgerguard_definer (never to ledgerguard_app).
    op.execute("GRANT UPDATE (held_minor) ON ledgerguard.accounts TO ledgerguard_definer;")

    # 2. Column-restricted operational status grants for ledgerguard_app.
    op.execute(
        "GRANT UPDATE (status, failure_reason) ON ledgerguard.payment_chains TO ledgerguard_app;"
    )
    op.execute("GRANT UPDATE (status) ON ledgerguard.payment_legs TO ledgerguard_app;")

    # 3. DB-level uniqueness backstop for capture & reversal journal entries per payment chain.
    op.create_index(
        "uq_journal_entries_payment_chain_ref",
        "journal_entries",
        ["tenant_id", "reference_type", "reference_id"],
        unique=True,
        schema="ledgerguard",
        postgresql_where=sa.text(
            "reference_type IN ('PAYMENT_CHAIN_CAPTURE', 'PAYMENT_CHAIN_REVERSAL')"
        ),
    )

    # 4. Create SECURITY DEFINER ledgerguard.adjust_account_holds owned by ledgerguard_definer.
    op.execute("SET LOCAL ROLE ledgerguard_definer;")
    op.execute(
        """
        CREATE FUNCTION ledgerguard.adjust_account_holds(
            p_tenant_id UUID,
            p_currency CHAR(3),
            p_adjustments JSONB
        )
        RETURNS TABLE (
            applied BOOLEAN,
            outcome_code TEXT,
            failed_account_id UUID
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, ledgerguard, pg_temp
        AS $$
        DECLARE
            v_item JSONB;
            v_key_count INT;
            v_allowed_key_count INT;
            v_account_id_text TEXT;
            v_delta_num NUMERIC;
            v_distinct_count INT := 0;
            v_locked_count INT := 0;
            v_agg RECORD;
            v_acc RECORD;
            v_new_held_num NUMERIC;
            v_insufficient_account_id UUID := NULL;
        BEGIN
            IF p_tenant_id IS NULL OR p_currency IS NULL OR p_adjustments IS NULL THEN
                RAISE EXCEPTION 'p_tenant_id, p_currency, and p_adjustments must not be NULL'
                    USING ERRCODE = '22023';
            END IF;

            IF p_currency !~ '^[A-Z]{3}$' THEN
                RAISE EXCEPTION 'p_currency must be a 3-letter uppercase ISO code'
                    USING ERRCODE = '22023';
            END IF;

            IF pg_catalog.jsonb_typeof(p_adjustments) <> 'array'
               OR pg_catalog.jsonb_array_length(p_adjustments) < 1 THEN
                RAISE EXCEPTION 'p_adjustments must be a non-empty JSON array'
                    USING ERRCODE = '22023';
            END IF;

            -- Stage 1: Strict per-item JSONB & BIGINT bounds validation (zero locks, zero writes).
            FOR v_item IN SELECT value FROM pg_catalog.jsonb_array_elements(p_adjustments)
            LOOP
                IF pg_catalog.jsonb_typeof(v_item) <> 'object' THEN
                    RAISE EXCEPTION 'Each hold adjustment must be a JSON object'
                        USING ERRCODE = '22023';
                END IF;

                SELECT
                    COUNT(*),
                    COUNT(*) FILTER (WHERE k IN ('account_id', 'delta_minor'))
                INTO v_key_count, v_allowed_key_count
                FROM pg_catalog.jsonb_object_keys(v_item) AS k;

                IF v_key_count <> 2 OR v_allowed_key_count <> 2 THEN
                    RAISE EXCEPTION
                        'Each hold adjustment must contain exactly account_id and delta_minor'
                        USING ERRCODE = '22023';
                END IF;

                IF pg_catalog.jsonb_typeof(v_item -> 'account_id') <> 'string' THEN
                    RAISE EXCEPTION 'account_id must be a JSON string UUID'
                        USING ERRCODE = '22023';
                END IF;

                v_account_id_text := v_item ->> 'account_id';
                IF v_account_id_text !~*
                   '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
                    RAISE EXCEPTION 'account_id must be a valid UUID string'
                        USING ERRCODE = '22023';
                END IF;

                IF pg_catalog.jsonb_typeof(v_item -> 'delta_minor') <> 'number' THEN
                    RAISE EXCEPTION 'delta_minor must be a JSON integer number'
                        USING ERRCODE = '22023';
                END IF;

                v_delta_num := (v_item ->> 'delta_minor')::NUMERIC;

                IF pg_catalog.trunc(v_delta_num) <> v_delta_num THEN
                    RAISE EXCEPTION 'delta_minor must be an integer (no fractional part)'
                        USING ERRCODE = '22023';
                END IF;

                IF v_delta_num = 0 THEN
                    RAISE EXCEPTION 'delta_minor must be non-zero'
                        USING ERRCODE = '22023';
                END IF;

                IF v_delta_num < -9223372036854775808::NUMERIC
                   OR v_delta_num > 9223372036854775807::NUMERIC THEN
                    RAISE EXCEPTION 'delta_minor exceeds PostgreSQL BIGINT range'
                        USING ERRCODE = '22003';
                END IF;
            END LOOP;

            -- Stage 2: Explicit NUMERIC per-account aggregation & signed 64-bit bounds check.
            FOR v_agg IN
                SELECT
                    (el ->> 'account_id')::UUID AS account_id,
                    SUM((el ->> 'delta_minor')::NUMERIC) AS total_delta_num
                FROM pg_catalog.jsonb_array_elements(p_adjustments) el
                GROUP BY 1
                ORDER BY 1 ASC
            LOOP
                v_distinct_count := v_distinct_count + 1;

                IF v_agg.total_delta_num = 0 THEN
                    RAISE EXCEPTION 'Aggregated hold delta for account % cannot be zero',
                        v_agg.account_id
                        USING ERRCODE = '22023';
                END IF;

                IF v_agg.total_delta_num < -9223372036854775808::NUMERIC
                   OR v_agg.total_delta_num > 9223372036854775807::NUMERIC THEN
                    RAISE EXCEPTION 'Aggregated hold delta for account % exceeds BIGINT range',
                        v_agg.account_id
                        USING ERRCODE = '22003';
                END IF;
            END LOOP;

            -- Stage 3 (Phase 1): Tenant-filtered ascending lock & full validation (zero writes).
            FOR v_acc IN
                SELECT
                    a.id,
                    a.currency,
                    a.balance_minor,
                    a.held_minor,
                    a.allow_overdraft,
                    agg.total_delta_num
                FROM ledgerguard.accounts a
                JOIN (
                    SELECT
                        (el ->> 'account_id')::UUID AS account_id,
                        SUM((el ->> 'delta_minor')::NUMERIC) AS total_delta_num
                    FROM pg_catalog.jsonb_array_elements(p_adjustments) el
                    GROUP BY 1
                ) agg ON agg.account_id = a.id
                WHERE a.tenant_id = p_tenant_id
                ORDER BY a.id ASC
                FOR UPDATE OF a
            LOOP
                v_locked_count := v_locked_count + 1;

                IF v_acc.currency <> p_currency THEN
                    RAISE EXCEPTION 'Account % currency (%) mismatches hold currency (%)',
                        v_acc.id, v_acc.currency, p_currency
                        USING ERRCODE = '22023';
                END IF;

                v_new_held_num := v_acc.held_minor::NUMERIC + v_acc.total_delta_num;

                IF v_new_held_num < 0 THEN
                    RAISE EXCEPTION 'Resulting held_minor cannot be negative on account %',
                        v_acc.id
                        USING ERRCODE = '22023';
                END IF;

                IF v_new_held_num > 9223372036854775807::NUMERIC THEN
                    RAISE EXCEPTION 'Resulting held_minor exceeds BIGINT range on account %',
                        v_acc.id
                        USING ERRCODE = '22003';
                END IF;

                IF v_insufficient_account_id IS NULL
                   AND v_acc.total_delta_num > 0
                   AND NOT v_acc.allow_overdraft
                   AND (
                       v_acc.balance_minor < 0
                       OR (v_acc.balance_minor::NUMERIC - v_new_held_num) < 0
                   ) THEN
                    v_insufficient_account_id := v_acc.id;
                END IF;
            END LOOP;

            IF v_locked_count <> v_distinct_count THEN
                RAISE EXCEPTION 'One or more referenced accounts do not exist'
                    USING ERRCODE = 'P0002';
            END IF;

            -- Expected business outcome: zero mutations, transaction stays healthy.
            IF v_insufficient_account_id IS NOT NULL THEN
                RETURN QUERY SELECT FALSE, 'INSUFFICIENT_FUNDS'::TEXT, v_insufficient_account_id;
                RETURN;
            END IF;

            -- Stage 4 (Phase 2): Apply all validated hold deltas atomically.
            UPDATE ledgerguard.accounts a
            SET held_minor = (a.held_minor::NUMERIC + agg.total_delta_num)::BIGINT
            FROM (
                SELECT
                    (el ->> 'account_id')::UUID AS account_id,
                    SUM((el ->> 'delta_minor')::NUMERIC) AS total_delta_num
                FROM pg_catalog.jsonb_array_elements(p_adjustments) el
                GROUP BY 1
            ) agg
            WHERE a.tenant_id = p_tenant_id
              AND a.id = agg.account_id;

            RETURN QUERY SELECT TRUE, 'APPLIED'::TEXT, NULL::UUID;
        END;
        $$;
        """
    )
    op.execute(
        "REVOKE ALL ON FUNCTION ledgerguard.adjust_account_holds(UUID, CHAR(3), JSONB) FROM PUBLIC;"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION ledgerguard.adjust_account_holds(UUID, CHAR(3), JSONB) "
        "TO ledgerguard_app;"
    )
    op.execute("RESET ROLE;")


def downgrade() -> None:
    op.execute("SET LOCAL ROLE ledgerguard_definer;")
    op.execute(
        "REVOKE ALL ON FUNCTION ledgerguard.adjust_account_holds(UUID, CHAR(3), JSONB) "
        "FROM ledgerguard_app;"
    )
    op.execute("DROP FUNCTION IF EXISTS ledgerguard.adjust_account_holds(UUID, CHAR(3), JSONB);")
    op.execute("RESET ROLE;")

    op.drop_index(
        "uq_journal_entries_payment_chain_ref",
        table_name="journal_entries",
        schema="ledgerguard",
    )

    op.execute("REVOKE UPDATE (status) ON ledgerguard.payment_legs FROM ledgerguard_app;")
    op.execute(
        "REVOKE UPDATE (status, failure_reason) ON ledgerguard.payment_chains FROM ledgerguard_app;"
    )
    op.execute("REVOKE UPDATE (held_minor) ON ledgerguard.accounts FROM ledgerguard_definer;")
