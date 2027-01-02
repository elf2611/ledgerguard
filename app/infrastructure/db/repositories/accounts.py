from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import Row, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.retry import extract_pg_sqlstate
from app.domain.entities import (
    Account,
    HoldAdjustment,
    HoldAdjustmentOutcome,
    HoldAdjustmentResult,
    NormalSide,
    StatementEntry,
)
from app.domain.exceptions import (
    DomainError,
    InvalidTransferAmountError,
    ResourceNotFoundError,
)
from app.domain.transfers import ordered_account_ids
from app.infrastructure.db.errors import raise_if_transient_concurrency_error


def _row_to_account(row: Row[Any]) -> Account:
    return Account(
        id=row.id,
        tenant_id=row.tenant_id,
        currency=row.currency,
        normal_side=cast(NormalSide, row.normal_side),
        name=row.name,
        balance_minor=int(row.balance_minor),
        held_minor=int(row.held_minor),
        allow_overdraft=bool(row.allow_overdraft),
        created_at=row.created_at,
    )


def _row_to_statement_entry(row: Row[Any]) -> StatementEntry:
    return StatementEntry(
        line_id=row.line_id,
        entry_id=row.entry_id,
        posted_at=row.posted_at,
        reference_type=row.reference_type,
        reference_id=row.reference_id,
        currency=row.currency,
        debit_minor=int(row.debit_minor),
        credit_minor=int(row.credit_minor),
    )


class SqlAlchemyAccountRepository:
    """PostgreSQL repository for tenant-scoped accounts and posted statements."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        account_id: UUID,
        tenant_id: UUID,
        name: str,
        currency: str,
        normal_side: NormalSide,
        allow_overdraft: bool,
    ) -> Account:
        # Column-restricted INSERT: never sets balance_minor or held_minor directly.
        row = (
            await self._session.execute(
                text(
                    "INSERT INTO ledgerguard.accounts "
                    "(id, tenant_id, currency, normal_side, name, allow_overdraft) "
                    "VALUES (:id, :tid, :currency, :normal_side, :name, :allow_overdraft) "
                    "RETURNING id, tenant_id, currency, normal_side, name, "
                    "balance_minor, held_minor, allow_overdraft, created_at"
                ),
                {
                    "id": account_id,
                    "tid": tenant_id,
                    "currency": currency,
                    "normal_side": normal_side,
                    "name": name,
                    "allow_overdraft": allow_overdraft,
                },
            )
        ).one()
        return _row_to_account(row)

    async def get_by_id(self, *, tenant_id: UUID, account_id: UUID) -> Account | None:
        row = (
            await self._session.execute(
                text(
                    "SELECT id, tenant_id, currency, normal_side, name, "
                    "balance_minor, held_minor, allow_overdraft, created_at "
                    "FROM ledgerguard.accounts "
                    "WHERE tenant_id = :tid AND id = :aid"
                ),
                {"tid": tenant_id, "aid": account_id},
            )
        ).one_or_none()
        if row is None:
            return None
        return _row_to_account(row)

    async def lock_accounts_by_ids(
        self,
        *,
        tenant_id: UUID,
        account_ids: Sequence[UUID],
    ) -> list[Account]:
        """Lock tenant-scoped accounts in ascending UUID order via SECURITY DEFINER helper."""
        sorted_ids = ordered_account_ids(account_ids)
        if not sorted_ids:
            return []

        stmt = text(
            "SELECT id, tenant_id, currency, normal_side, name, "
            "balance_minor, held_minor, allow_overdraft, created_at "
            "FROM ledgerguard.lock_accounts_for_transfer(:tid, :ids)"
        ).bindparams(bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=True))))

        try:
            rows = (
                await self._session.execute(
                    stmt,
                    {"tid": tenant_id, "ids": sorted_ids},
                )
            ).fetchall()
        except DBAPIError as exc:
            raise_if_transient_concurrency_error(exc)
            raise

        return [_row_to_account(row) for row in rows]

    async def adjust_holds(
        self,
        *,
        tenant_id: UUID,
        currency: str,
        adjustments: Sequence[HoldAdjustment],
    ) -> HoldAdjustmentResult:
        """Atomically reserve or release account holds via SECURITY DEFINER function."""
        adjustments_json = json.dumps(
            [
                {
                    "account_id": str(adj.account_id),
                    "delta_minor": adj.delta_minor,
                }
                for adj in adjustments
            ],
            separators=(",", ":"),
        )
        try:
            row = (
                await self._session.execute(
                    text(
                        "SELECT applied, outcome_code, failed_account_id "
                        "FROM ledgerguard.adjust_account_holds("
                        ":tid, :currency, CAST(:adjustments AS JSONB)"
                        ")"
                    ),
                    {
                        "tid": tenant_id,
                        "currency": currency,
                        "adjustments": adjustments_json,
                    },
                )
            ).one()
        except DBAPIError as exc:
            raise_if_transient_concurrency_error(exc)
            sqlstate = extract_pg_sqlstate(exc)
            if sqlstate == "P0002":
                raise ResourceNotFoundError("Referenced account not found") from exc
            if sqlstate == "22003":
                raise InvalidTransferAmountError(
                    "Hold adjustment or resulting held_minor exceeds PostgreSQL BIGINT range"
                ) from exc
            if sqlstate == "22023":
                raise DomainError("Invalid account hold adjustment parameters") from exc
            raise

        return HoldAdjustmentResult(
            applied=bool(row.applied),
            outcome_code=cast(HoldAdjustmentOutcome, row.outcome_code),
            failed_account_id=row.failed_account_id,
        )

    async def list_posted_statement_lines(
        self,
        *,
        tenant_id: UUID,
        account_id: UUID,
        limit: int,
        cursor_posted_at: datetime | None,
        cursor_line_id: UUID | None,
    ) -> list[StatementEntry]:
        if cursor_posted_at is None or cursor_line_id is None:
            rows = (
                await self._session.execute(
                    text(
                        "SELECT jl.id AS line_id, jl.entry_id, je.posted_at, "
                        "je.reference_type, je.reference_id, jl.currency, "
                        "jl.debit_minor, jl.credit_minor "
                        "FROM ledgerguard.journal_lines jl "
                        "JOIN ledgerguard.journal_entries je "
                        "  ON je.tenant_id = jl.tenant_id AND je.id = jl.entry_id "
                        "WHERE jl.tenant_id = :tid "
                        "  AND jl.account_id = :aid "
                        "  AND je.posted_at IS NOT NULL "
                        "ORDER BY je.posted_at DESC, jl.id DESC "
                        "LIMIT :limit"
                    ),
                    {"tid": tenant_id, "aid": account_id, "limit": limit},
                )
            ).fetchall()
        else:
            rows = (
                await self._session.execute(
                    text(
                        "SELECT jl.id AS line_id, jl.entry_id, je.posted_at, "
                        "je.reference_type, je.reference_id, jl.currency, "
                        "jl.debit_minor, jl.credit_minor "
                        "FROM ledgerguard.journal_lines jl "
                        "JOIN ledgerguard.journal_entries je "
                        "  ON je.tenant_id = jl.tenant_id AND je.id = jl.entry_id "
                        "WHERE jl.tenant_id = :tid "
                        "  AND jl.account_id = :aid "
                        "  AND je.posted_at IS NOT NULL "
                        "  AND (je.posted_at, jl.id) < (:cursor_posted_at, :cursor_line_id) "
                        "ORDER BY je.posted_at DESC, jl.id DESC "
                        "LIMIT :limit"
                    ),
                    {
                        "tid": tenant_id,
                        "aid": account_id,
                        "cursor_posted_at": cursor_posted_at,
                        "cursor_line_id": cursor_line_id,
                        "limit": limit,
                    },
                )
            ).fetchall()
        return [_row_to_statement_entry(row) for row in rows]

    async def compute_posted_totals(
        self,
        *,
        tenant_id: UUID,
        account_id: UUID,
    ) -> tuple[int, int]:
        row = (
            await self._session.execute(
                text(
                    "SELECT COALESCE(SUM(jl.credit_minor), 0) AS total_credits, "
                    "       COALESCE(SUM(jl.debit_minor), 0) AS total_debits "
                    "FROM ledgerguard.journal_lines jl "
                    "JOIN ledgerguard.journal_entries je "
                    "  ON je.tenant_id = jl.tenant_id AND je.id = jl.entry_id "
                    "WHERE jl.tenant_id = :tid "
                    "  AND jl.account_id = :aid "
                    "  AND je.posted_at IS NOT NULL"
                ),
                {"tid": tenant_id, "aid": account_id},
            )
        ).one()
        return int(row.total_credits), int(row.total_debits)
