from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class AccountCreateRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    name: str = Field(min_length=2, max_length=100)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    normal_side: Literal["CREDIT", "DEBIT"]
    allow_overdraft: StrictBool = False


class AccountResponse(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    id: UUID
    tenant_id: UUID
    name: str
    currency: str
    normal_side: Literal["CREDIT", "DEBIT"]
    balance_minor: int
    held_minor: int
    available_minor: int
    allow_overdraft: bool
    created_at: datetime


class StatementEntryResponse(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    line_id: UUID
    entry_id: UUID
    posted_at: datetime
    reference_type: str
    reference_id: UUID
    currency: str
    debit_minor: int
    credit_minor: int


class AccountStatementResponse(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    account: AccountResponse
    entries: list[StatementEntryResponse]
    next_cursor: str | None
    computed_balance_minor: int
    reconciled: bool
