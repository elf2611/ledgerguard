from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ApiKeyCreateRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    action: Literal["create"]
    scope: Literal["read_write", "admin"]
    name: str | None = Field(default=None, min_length=1, max_length=64)


class ApiKeyRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["revoke"]
    key_id: UUID


ApiKeyActionRequest = Annotated[
    ApiKeyCreateRequest | ApiKeyRevokeRequest,
    Field(discriminator="action"),
]


class ApiKeyCreateResponse(BaseModel):
    model_config = ConfigDict(strict=True)

    id: UUID
    tenant_id: UUID
    key_prefix: str
    scope: Literal["read_write", "admin"]
    api_key: str
    created_at: datetime


class ApiKeyRevokeResponse(BaseModel):
    model_config = ConfigDict(strict=True)

    id: UUID
    tenant_id: UUID
    key_prefix: str
    scope: Literal["read_write", "admin"]
    revoked_at: datetime | None
