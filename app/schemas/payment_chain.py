from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from app.domain.entities import (
    MAX_BIGINT_MINOR,
    PaymentChainStatus,
    PaymentLegOp,
)


class PaymentLegCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seq_no: StrictInt = Field(ge=1, le=2)
    op: Literal["DEBIT_HOLD"]
    source_account_id: UUID
    dest_account_id: UUID
    amount_minor: StrictInt = Field(gt=0, le=MAX_BIGINT_MINOR)


class PaymentChainCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    legs: list[PaymentLegCreateRequest] = Field(min_length=1, max_length=2)


class PaymentLegResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    seq_no: int
    op: PaymentLegOp
    leg_key: str
    source_account_id: UUID
    dest_account_id: UUID
    amount_minor: int
    status: PaymentChainStatus


class PaymentChainCreateResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    currency: str
    amount_minor: int
    status: PaymentChainStatus
    legs: list[PaymentLegResponse]


class PaymentChainAuthorizeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    status: Literal["AUTHORIZED", "FAILED"]
    failure_reason: str | None


class PaymentChainCaptureResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    status: Literal["CAPTURED"]
    journal_entry_id: UUID


class PaymentChainReverseResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    status: Literal["REVERSED"]
    reversal_entry_id: UUID | None
