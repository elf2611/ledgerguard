from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from app.api.dependencies import get_rate_limited_api_key, get_uow
from app.application.api_keys import CreateApiKeyUseCase, RevokeApiKeyUseCase
from app.application.ports import UnitOfWorkPort
from app.domain.entities import ApiKey
from app.schemas.api_key import (
    ApiKeyActionRequest,
    ApiKeyCreateRequest,
    ApiKeyCreateResponse,
    ApiKeyRevokeResponse,
)

router = APIRouter(prefix="/v1/api-keys", tags=["api-keys"])


@router.post(
    "",
    response_model=ApiKeyCreateResponse | ApiKeyRevokeResponse,
)
async def manage_api_keys(
    body: ApiKeyActionRequest,
    response: Response,
    actor: Annotated[ApiKey, Depends(get_rate_limited_api_key)],
    uow: Annotated[UnitOfWorkPort, Depends(get_uow)],
) -> ApiKeyCreateResponse | ApiKeyRevokeResponse:
    """Create or revoke a scoped API key for the authenticated tenant."""
    if isinstance(body, ApiKeyCreateRequest):
        result = await CreateApiKeyUseCase(uow).execute(actor=actor, scope=body.scope)
        response.status_code = status.HTTP_201_CREATED
        return ApiKeyCreateResponse(
            id=result.api_key.id,
            tenant_id=result.api_key.tenant_id,
            key_prefix=result.api_key.key_prefix,
            scope=result.api_key.scope,
            api_key=result.raw_key,
            created_at=result.api_key.created_at,
        )

    revoked = await RevokeApiKeyUseCase(uow).execute(actor=actor, target_key_id=body.key_id)
    response.status_code = status.HTTP_200_OK
    return ApiKeyRevokeResponse(
        id=revoked.id,
        tenant_id=revoked.tenant_id,
        key_prefix=revoked.key_prefix,
        scope=revoked.scope,
        revoked_at=revoked.revoked_at,
    )
