from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.retry import extract_pg_sqlstate
from app.domain.entities import JournalLineSpec
from app.domain.exceptions import (
    AuthorizationError,
    DomainError,
    InsufficientFundsError,
    InvalidTransferAmountError,
    ResourceNotFoundError,
)
from app.infrastructure.db.errors import raise_if_transient_concurrency_error


class SqlAlchemyLedgerRepository:
    """PostgreSQL repository invoking SECURITY DEFINER ledgerguard.post_journal(...)."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def post_journal(
        self,
        *,
        tenant_id: UUID,
        currency: str,
        reference_type: str,
        reference_id: UUID,
        lines: Sequence[JournalLineSpec],
        external_reference: str | None = None,
        outbox_event_type: str | None = None,
        outbox_payload: dict[str, Any] | None = None,
    ) -> UUID:
        """Atomically post a balanced journal entry and optional outbox event via post_journal()."""
        lines_json = json.dumps(
            [
                {
                    "account_id": str(line.account_id),
                    "debit_minor": line.debit_minor,
                    "credit_minor": line.credit_minor,
                }
                for line in lines
            ],
            separators=(",", ":"),
        )
        outbox_payload_json = (
            json.dumps(outbox_payload, separators=(",", ":"))
            if outbox_payload is not None
            else None
        )

        try:
            entry_id: UUID = (
                await self._session.execute(
                    text(
                        "SELECT ledgerguard.post_journal("
                        ":tid, :currency, :ref_type, :ref_id, "
                        "CAST(:lines AS JSONB), :outbox_type, "
                        "CAST(:outbox_payload AS JSONB), :ext_ref"
                        ")"
                    ),
                    {
                        "tid": tenant_id,
                        "currency": currency,
                        "ref_type": reference_type,
                        "ref_id": reference_id,
                        "lines": lines_json,
                        "outbox_type": outbox_event_type,
                        "outbox_payload": outbox_payload_json,
                        "ext_ref": external_reference,
                    },
                )
            ).scalar_one()
        except DBAPIError as exc:
            raise_if_transient_concurrency_error(exc)
            sqlstate = extract_pg_sqlstate(exc)
            if sqlstate == "P0001":
                raise InsufficientFundsError("Available balance is insufficient") from exc
            if sqlstate == "P0002":
                raise ResourceNotFoundError("Referenced account not found") from exc
            if sqlstate == "42501":
                raise AuthorizationError("Account does not belong to authenticated tenant") from exc
            if sqlstate == "22003":
                raise InvalidTransferAmountError(
                    "Transfer amount or resulting balance exceeds PostgreSQL BIGINT range"
                ) from exc
            if sqlstate == "22023":
                raise DomainError("Invalid journal posting parameters") from exc
            raise

        return entry_id
