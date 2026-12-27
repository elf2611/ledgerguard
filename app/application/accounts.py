from __future__ import annotations

import base64
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.application.ports import UnitOfWorkPort
from app.domain.entities import (
    Account,
    ApiKey,
    NormalSide,
    StatementEntry,
    compute_normal_balance,
)
from app.domain.exceptions import (
    AuthorizationError,
    InvalidPaginationCursorError,
    ResourceNotFoundError,
)


@dataclass(frozen=True, slots=True)
class AccountStatementResult:
    account: Account
    entries: list[StatementEntry]
    next_cursor: str | None
    computed_balance_minor: int
    reconciled: bool


def encode_statement_cursor(*, posted_at: datetime, line_id: UUID) -> str:
    payload = json.dumps(
        {"p": posted_at.isoformat(), "id": str(line_id)},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


def decode_statement_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or "p" not in data or "id" not in data:
            raise ValueError("Missing cursor keys")
        posted_at = datetime.fromisoformat(str(data["p"]))
        if posted_at.tzinfo is None or posted_at.utcoffset() is None:
            raise ValueError("Cursor timestamp must be timezone-aware")
        line_id = UUID(str(data["id"]))
        return posted_at, line_id
    except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidPaginationCursorError("Malformed statement pagination cursor") from exc


class CreateAccountUseCase:
    """Create a tenant-scoped ledger account with zero opening balance."""

    def __init__(self, uow: UnitOfWorkPort) -> None:
        self._uow = uow

    async def execute(
        self,
        *,
        actor: ApiKey,
        name: str,
        currency: str,
        normal_side: NormalSide,
        allow_overdraft: bool,
    ) -> Account:
        if actor.scope not in ("read_write", "admin"):
            raise AuthorizationError("Insufficient scope to create accounts")

        async with self._uow:
            account = await self._uow.accounts.create(
                account_id=uuid.uuid4(),
                tenant_id=actor.tenant_id,
                name=name,
                currency=currency,
                normal_side=normal_side,
                allow_overdraft=allow_overdraft,
            )
            await self._uow.commit()
            return account


class GetAccountStatementUseCase:
    """Retrieve a tenant-scoped paginated account statement with full-ledger reconciliation."""

    def __init__(self, uow: UnitOfWorkPort) -> None:
        self._uow = uow

    async def execute(
        self,
        *,
        actor: ApiKey,
        account_id: UUID,
        limit: int = 50,
        cursor: str | None = None,
    ) -> AccountStatementResult:
        if actor.scope not in ("read_write", "admin"):
            raise AuthorizationError("Insufficient scope to read account statements")

        cursor_posted_at: datetime | None = None
        cursor_line_id: UUID | None = None
        if cursor is not None:
            cursor_posted_at, cursor_line_id = decode_statement_cursor(cursor)

        async with self._uow:
            await self._uow.begin_repeatable_read_readonly()
            account = await self._uow.accounts.get_by_id(
                tenant_id=actor.tenant_id,
                account_id=account_id,
            )
            if account is None:
                raise ResourceNotFoundError("Account not found")

            rows = await self._uow.accounts.list_posted_statement_lines(
                tenant_id=actor.tenant_id,
                account_id=account_id,
                limit=limit + 1,
                cursor_posted_at=cursor_posted_at,
                cursor_line_id=cursor_line_id,
            )

            next_cursor: str | None = None
            if len(rows) > limit:
                rows = rows[:limit]
                last = rows[-1]
                next_cursor = encode_statement_cursor(
                    posted_at=last.posted_at,
                    line_id=last.line_id,
                )

            total_credits, total_debits = await self._uow.accounts.compute_posted_totals(
                tenant_id=actor.tenant_id,
                account_id=account_id,
            )

        computed_balance = compute_normal_balance(
            normal_side=account.normal_side,
            total_credits=total_credits,
            total_debits=total_debits,
        )
        return AccountStatementResult(
            account=account,
            entries=rows,
            next_cursor=next_cursor,
            computed_balance_minor=computed_balance,
            reconciled=(computed_balance == account.balance_minor),
        )
