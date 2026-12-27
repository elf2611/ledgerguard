from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import get_rate_limited_api_key, get_uow
from app.application.accounts import CreateAccountUseCase, GetAccountStatementUseCase
from app.application.ports import UnitOfWorkPort
from app.domain.entities import Account, ApiKey
from app.schemas.account import (
    AccountCreateRequest,
    AccountResponse,
    AccountStatementResponse,
    StatementEntryResponse,
)

router = APIRouter(prefix="/v1/accounts", tags=["accounts"])


def _to_account_response(account: Account) -> AccountResponse:
    return AccountResponse(
        id=account.id,
        tenant_id=account.tenant_id,
        name=account.name,
        currency=account.currency,
        normal_side=account.normal_side,
        balance_minor=account.balance_minor,
        held_minor=account.held_minor,
        available_minor=account.available_minor,
        allow_overdraft=account.allow_overdraft,
        created_at=account.created_at,
    )


@router.post("", response_model=AccountResponse, status_code=status.HTTP_201_CREATED)
async def create_account(
    body: AccountCreateRequest,
    actor: Annotated[ApiKey, Depends(get_rate_limited_api_key)],
    uow: Annotated[UnitOfWorkPort, Depends(get_uow)],
) -> AccountResponse:
    """Create a tenant-scoped ledger account with zero opening balance."""
    account = await CreateAccountUseCase(uow).execute(
        actor=actor,
        name=body.name,
        currency=body.currency,
        normal_side=body.normal_side,
        allow_overdraft=body.allow_overdraft,
    )
    return _to_account_response(account)


@router.get("/{account_id}/statement", response_model=AccountStatementResponse)
async def get_account_statement(
    account_id: UUID,
    actor: Annotated[ApiKey, Depends(get_rate_limited_api_key)],
    uow: Annotated[UnitOfWorkPort, Depends(get_uow)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[str | None, Query()] = None,
) -> AccountStatementResponse:
    """Retrieve paginated posted statement lines and full-ledger balance reconciliation."""
    result = await GetAccountStatementUseCase(uow).execute(
        actor=actor,
        account_id=account_id,
        limit=limit,
        cursor=cursor,
    )
    return AccountStatementResponse(
        account=_to_account_response(result.account),
        entries=[
            StatementEntryResponse(
                line_id=entry.line_id,
                entry_id=entry.entry_id,
                posted_at=entry.posted_at,
                reference_type=entry.reference_type,
                reference_id=entry.reference_id,
                currency=entry.currency,
                debit_minor=entry.debit_minor,
                credit_minor=entry.credit_minor,
            )
            for entry in result.entries
        ],
        next_cursor=result.next_cursor,
        computed_balance_minor=result.computed_balance_minor,
        reconciled=result.reconciled,
    )
