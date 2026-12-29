from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator

from app.domain.entities import MAX_BIGINT_MINOR
from app.domain.transfers import MAX_EXTERNAL_REFERENCE_LENGTH


class TransferCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_account_id: UUID
    to_account_id: UUID
    amount_minor: StrictInt = Field(gt=0, le=MAX_BIGINT_MINOR)
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    reference: StrictStr

    @field_validator("reference")
    @classmethod
    def normalize_and_validate_reference(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("reference must not be empty or whitespace")
        if len(normalized) > MAX_EXTERNAL_REFERENCE_LENGTH:
            raise ValueError(
                f"reference must not exceed {MAX_EXTERNAL_REFERENCE_LENGTH} characters"
            )
        return normalized


class TransferResponse(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    journal_entry_id: UUID
    status: Literal["POSTED"]
