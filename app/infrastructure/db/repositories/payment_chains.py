from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast
from uuid import UUID

from sqlalchemy import Row, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.entities import (
    PaymentChain,
    PaymentChainStatus,
    PaymentLeg,
    PaymentLegOp,
)
from app.domain.exceptions import ResourceNotFoundError
from app.infrastructure.db.errors import raise_if_transient_concurrency_error


def _row_to_leg(row: Row[Any]) -> PaymentLeg:
    return PaymentLeg(
        id=row.id,
        tenant_id=row.tenant_id,
        chain_id=row.chain_id,
        currency=row.currency,
        seq_no=int(row.seq_no),
        op=cast(PaymentLegOp, row.op),
        leg_key=row.leg_key,
        source_account_id=row.source_account_id,
        dest_account_id=row.dest_account_id,
        amount_minor=int(row.amount_minor),
        status=cast(PaymentChainStatus, row.status),
    )


def _row_to_chain(row: Row[Any], legs: Sequence[PaymentLeg]) -> PaymentChain:
    return PaymentChain(
        id=row.id,
        tenant_id=row.tenant_id,
        currency=row.currency,
        amount_minor=int(row.amount_minor),
        status=cast(PaymentChainStatus, row.status),
        failure_reason=row.failure_reason,
        created_at=row.created_at,
        legs=tuple(legs),
    )


class SqlAlchemyPaymentChainRepository:
    """Tenant-scoped PostgreSQL repository for payment_chains and payment_legs."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_chain(
        self,
        *,
        chain_id: UUID,
        tenant_id: UUID,
        currency: str,
        amount_minor: int,
        legs: Sequence[PaymentLeg],
    ) -> PaymentChain:
        """Insert a PENDING payment chain and its 1..2 PENDING legs in the active transaction."""
        try:
            chain_row = (
                await self._session.execute(
                    text(
                        "INSERT INTO ledgerguard.payment_chains "
                        "(id, tenant_id, currency, amount_minor) "
                        "VALUES (:id, :tid, :currency, :amount_minor) "
                        "RETURNING id, tenant_id, currency, amount_minor, "
                        "status, failure_reason, created_at"
                    ),
                    {
                        "id": chain_id,
                        "tid": tenant_id,
                        "currency": currency,
                        "amount_minor": amount_minor,
                    },
                )
            ).one()

            persisted_legs: list[PaymentLeg] = []
            for leg in sorted(legs, key=lambda item: item.seq_no):
                leg_row = (
                    await self._session.execute(
                        text(
                            "INSERT INTO ledgerguard.payment_legs "
                            "(id, tenant_id, chain_id, currency, seq_no, op, leg_key, "
                            "source_account_id, dest_account_id, amount_minor) "
                            "VALUES (:id, :tid, :cid, :currency, :seq_no, :op, :leg_key, "
                            ":src, :dst, :amount_minor) "
                            "RETURNING id, tenant_id, chain_id, currency, seq_no, op, leg_key, "
                            "source_account_id, dest_account_id, amount_minor, status"
                        ),
                        {
                            "id": leg.id,
                            "tid": tenant_id,
                            "cid": chain_id,
                            "currency": currency,
                            "seq_no": leg.seq_no,
                            "op": leg.op,
                            "leg_key": leg.leg_key,
                            "src": leg.source_account_id,
                            "dst": leg.dest_account_id,
                            "amount_minor": leg.amount_minor,
                        },
                    )
                ).one()
                persisted_legs.append(_row_to_leg(leg_row))
        except DBAPIError as exc:
            raise_if_transient_concurrency_error(exc)
            raise

        return _row_to_chain(chain_row, persisted_legs)

    async def get_by_id_for_update(
        self,
        *,
        tenant_id: UUID,
        chain_id: UUID,
    ) -> PaymentChain | None:
        """Lock a tenant-scoped payment chain FOR UPDATE and load its legs ordered by seq_no."""
        try:
            chain_row = (
                await self._session.execute(
                    text(
                        "SELECT id, tenant_id, currency, amount_minor, "
                        "status, failure_reason, created_at "
                        "FROM ledgerguard.payment_chains "
                        "WHERE tenant_id = :tid AND id = :cid "
                        "FOR UPDATE"
                    ),
                    {"tid": tenant_id, "cid": chain_id},
                )
            ).one_or_none()
            if chain_row is None:
                return None

            leg_rows = (
                await self._session.execute(
                    text(
                        "SELECT id, tenant_id, chain_id, currency, seq_no, op, leg_key, "
                        "source_account_id, dest_account_id, amount_minor, status "
                        "FROM ledgerguard.payment_legs "
                        "WHERE tenant_id = :tid AND chain_id = :cid "
                        "ORDER BY seq_no ASC"
                    ),
                    {"tid": tenant_id, "cid": chain_id},
                )
            ).fetchall()
        except DBAPIError as exc:
            raise_if_transient_concurrency_error(exc)
            raise

        return _row_to_chain(chain_row, [_row_to_leg(row) for row in leg_rows])

    async def update_status(
        self,
        *,
        tenant_id: UUID,
        chain_id: UUID,
        status: PaymentChainStatus,
        failure_reason: str | None = None,
    ) -> PaymentChain:
        """Atomically update payment_chains and all its payment_legs to the target status.

        Raises ResourceNotFoundError if the chain does not exist for tenant_id.
        Explicitly clears failure_reason to NULL for all non-FAILED statuses.
        Verifies expected leg count (1..2) before mutating; if the subsequent leg
        UPDATE row count mismatches, rolls back the active session before raising
        RuntimeError so a chain-only partial update can never be committed even if
        a caller catches the error.
        """
        effective_failure_reason: str | None = failure_reason if status == "FAILED" else None
        if status == "FAILED" and (
            effective_failure_reason is None or not effective_failure_reason.strip()
        ):
            raise ValueError("failure_reason must be non-empty when transitioning to FAILED")

        try:
            existing_chain = (
                await self._session.execute(
                    text(
                        "SELECT id "
                        "FROM ledgerguard.payment_chains "
                        "WHERE tenant_id = :tid AND id = :cid "
                        "FOR UPDATE"
                    ),
                    {"tid": tenant_id, "cid": chain_id},
                )
            ).one_or_none()
            if existing_chain is None:
                raise ResourceNotFoundError("Payment chain not found")

            expected_leg_count: int = int(
                (
                    await self._session.execute(
                        text(
                            "SELECT COUNT(*) "
                            "FROM ledgerguard.payment_legs "
                            "WHERE tenant_id = :tid AND chain_id = :cid"
                        ),
                        {"tid": tenant_id, "cid": chain_id},
                    )
                ).scalar_one()
            )
            if expected_leg_count < 1 or expected_leg_count > 2:
                await self._session.rollback()
                raise RuntimeError(
                    f"Payment chain {chain_id} has invalid leg count ({expected_leg_count})"
                )

            chain_row = (
                await self._session.execute(
                    text(
                        "UPDATE ledgerguard.payment_chains "
                        "SET status = :status, failure_reason = :failure_reason "
                        "WHERE tenant_id = :tid AND id = :cid "
                        "RETURNING id, tenant_id, currency, amount_minor, "
                        "status, failure_reason, created_at"
                    ),
                    {
                        "tid": tenant_id,
                        "cid": chain_id,
                        "status": status,
                        "failure_reason": effective_failure_reason,
                    },
                )
            ).one()

            leg_rows = (
                await self._session.execute(
                    text(
                        "UPDATE ledgerguard.payment_legs "
                        "SET status = :status "
                        "WHERE tenant_id = :tid AND chain_id = :cid "
                        "RETURNING id, tenant_id, chain_id, currency, seq_no, op, leg_key, "
                        "source_account_id, dest_account_id, amount_minor, status"
                    ),
                    {"tid": tenant_id, "cid": chain_id, "status": status},
                )
            ).fetchall()
        except DBAPIError as exc:
            raise_if_transient_concurrency_error(exc)
            raise

        if len(leg_rows) != expected_leg_count:
            await self._session.rollback()
            raise RuntimeError(
                f"Expected to update {expected_leg_count} payment legs for chain {chain_id}, "
                f"but updated {len(leg_rows)}"
            )

        sorted_legs = sorted((_row_to_leg(row) for row in leg_rows), key=lambda item: item.seq_no)
        return _row_to_chain(chain_row, sorted_legs)

    async def get_capture_journal_entry_id(
        self,
        *,
        tenant_id: UUID,
        chain_id: UUID,
    ) -> UUID | None:
        """Return the posted PAYMENT_CHAIN_CAPTURE journal_entry_id for (tenant_id, chain_id)."""
        try:
            entry_id = (
                await self._session.execute(
                    text(
                        "SELECT id "
                        "FROM ledgerguard.journal_entries "
                        "WHERE tenant_id = :tid "
                        "  AND reference_type = 'PAYMENT_CHAIN_CAPTURE' "
                        "  AND reference_id = :cid "
                        "  AND posted_at IS NOT NULL"
                    ),
                    {"tid": tenant_id, "cid": chain_id},
                )
            ).scalar_one_or_none()
        except DBAPIError as exc:
            raise_if_transient_concurrency_error(exc)
            raise

        return entry_id
