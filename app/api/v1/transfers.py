from __future__ import annotations

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Header, status

from app.api.dependencies import (
    get_metrics,
    get_rate_limited_api_key,
    get_retry_config,
    get_uow_factory,
)
from app.application.ports import UnitOfWorkPort
from app.application.retry import RetryConfig
from app.application.transfers import MAX_IDEMPOTENCY_KEY_LENGTH, CreateTransferUseCase
from app.core.metrics import OperationalMetrics
from app.domain.entities import ApiKey
from app.domain.exceptions import MissingIdempotencyKeyError
from app.schemas.transfer import TransferCreateRequest, TransferResponse

router = APIRouter(prefix="/v1/transfers", tags=["transfers"])


@router.post("", response_model=TransferResponse, status_code=status.HTTP_201_CREATED)
async def create_transfer(
    body: TransferCreateRequest,
    actor: Annotated[ApiKey, Depends(get_rate_limited_api_key)],
    uow_factory: Annotated[Callable[[], UnitOfWorkPort], Depends(get_uow_factory)],
    retry_config: Annotated[RetryConfig, Depends(get_retry_config)],
    metrics: Annotated[OperationalMetrics | None, Depends(get_metrics)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> TransferResponse:
    """Execute an idempotent, atomic direct transfer between two tenant accounts."""
    clean_key = idempotency_key.strip() if idempotency_key is not None else ""
    if not clean_key or len(clean_key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        raise MissingIdempotencyKeyError(
            f"Idempotency-Key header is required (1..{MAX_IDEMPOTENCY_KEY_LENGTH} chars)"
        )

    def _on_retry(_attempt: int, _sqlstate: str) -> None:
        if metrics is not None:
            metrics.record_db_retry()

    result = await CreateTransferUseCase(
        uow_factory=uow_factory,
        retry_config=retry_config,
        on_retry=_on_retry,
    ).execute(
        actor=actor,
        idempotency_key=clean_key,
        from_account_id=body.from_account_id,
        to_account_id=body.to_account_id,
        amount_minor=body.amount_minor,
        currency=body.currency,
        reference=body.reference,
    )

    if not result.replayed and metrics is not None:
        metrics.record_transfer()

    return TransferResponse(
        journal_entry_id=result.journal_entry_id,
        status=result.status,
    )
