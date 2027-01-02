from __future__ import annotations

from collections.abc import Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, status
from fastapi.responses import JSONResponse

from app.api.dependencies import (
    get_metrics,
    get_rate_limited_api_key,
    get_retry_config,
    get_uow_factory,
)
from app.application.payment_chains import (
    AuthorizePaymentChainUseCase,
    CapturePaymentChainUseCase,
    CreatePaymentChainUseCase,
    ReversePaymentChainUseCase,
)
from app.application.ports import UnitOfWorkPort
from app.application.retry import RetryConfig
from app.application.transfers import MAX_IDEMPOTENCY_KEY_LENGTH
from app.core.metrics import OperationalMetrics
from app.domain.entities import ApiKey, PaymentLegInput
from app.domain.exceptions import InvalidPaymentChainError, MissingIdempotencyKeyError
from app.schemas.payment_chain import (
    PaymentChainAuthorizeResponse,
    PaymentChainCaptureResponse,
    PaymentChainCreateRequest,
    PaymentChainCreateResponse,
    PaymentChainReverseResponse,
    PaymentLegResponse,
)

router = APIRouter(prefix="/v1/payment-chains", tags=["payment-chains"])


def _require_idempotency_key(idempotency_key: str | None) -> str:
    clean_key = idempotency_key.strip() if idempotency_key is not None else ""
    if not clean_key or len(clean_key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        raise MissingIdempotencyKeyError(
            f"Idempotency-Key header is required (1..{MAX_IDEMPOTENCY_KEY_LENGTH} chars)"
        )
    return clean_key


async def _reject_non_empty_body(request: Request) -> None:
    raw_body = await request.body()
    if raw_body:
        raise InvalidPaymentChainError("Transition endpoints do not accept a request body")


@router.post("", response_model=PaymentChainCreateResponse, status_code=status.HTTP_201_CREATED)
async def create_payment_chain(
    body: PaymentChainCreateRequest,
    actor: Annotated[ApiKey, Depends(get_rate_limited_api_key)],
    uow_factory: Annotated[Callable[[], UnitOfWorkPort], Depends(get_uow_factory)],
    retry_config: Annotated[RetryConfig, Depends(get_retry_config)],
    metrics: Annotated[OperationalMetrics | None, Depends(get_metrics)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> PaymentChainCreateResponse:
    """Create a 1-to-2-leg payment chain in PENDING state."""
    clean_key = _require_idempotency_key(idempotency_key)

    def _on_retry(_attempt: int, _sqlstate: str) -> None:
        if metrics is not None:
            metrics.record_db_retry()

    result = await CreatePaymentChainUseCase(
        uow_factory=uow_factory,
        retry_config=retry_config,
        on_retry=_on_retry,
    ).execute(
        actor=actor,
        idempotency_key=clean_key,
        currency=body.currency,
        legs=[
            PaymentLegInput(
                seq_no=leg.seq_no,
                op=leg.op,
                source_account_id=leg.source_account_id,
                dest_account_id=leg.dest_account_id,
                amount_minor=leg.amount_minor,
            )
            for leg in body.legs
        ],
    )

    if not result.replayed and metrics is not None:
        metrics.record_payment_chain_created()

    return PaymentChainCreateResponse(
        id=result.chain_id,
        currency=result.currency,
        amount_minor=result.amount_minor,
        status=result.status,
        legs=[PaymentLegResponse.model_validate(leg) for leg in result.legs],
    )


@router.post(
    "/{chain_id}/authorize",
    response_model=PaymentChainAuthorizeResponse,
    status_code=status.HTTP_200_OK,
)
async def authorize_payment_chain(
    chain_id: UUID,
    request: Request,
    actor: Annotated[ApiKey, Depends(get_rate_limited_api_key)],
    uow_factory: Annotated[Callable[[], UnitOfWorkPort], Depends(get_uow_factory)],
    retry_config: Annotated[RetryConfig, Depends(get_retry_config)],
    metrics: Annotated[OperationalMetrics | None, Depends(get_metrics)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> PaymentChainAuthorizeResponse:
    """Place atomic balance holds (PENDING -> AUTHORIZED) or commit FAILED cleanly."""
    await _reject_non_empty_body(request)
    clean_key = _require_idempotency_key(idempotency_key)

    def _on_retry(_attempt: int, _sqlstate: str) -> None:
        if metrics is not None:
            metrics.record_db_retry()

    result = await AuthorizePaymentChainUseCase(
        uow_factory=uow_factory,
        retry_config=retry_config,
        on_retry=_on_retry,
    ).execute(
        actor=actor,
        idempotency_key=clean_key,
        chain_id=chain_id,
    )

    if not result.replayed and metrics is not None:
        if result.status == "AUTHORIZED":
            metrics.record_payment_chain_authorized()
        elif result.status == "FAILED":
            metrics.record_payment_chain_failed()

    return PaymentChainAuthorizeResponse(
        id=result.chain_id,
        status=result.status,
        failure_reason=result.failure_reason,
    )


@router.post(
    "/{chain_id}/capture",
    response_model=PaymentChainCaptureResponse,
    status_code=status.HTTP_200_OK,
)
async def capture_payment_chain(
    chain_id: UUID,
    request: Request,
    actor: Annotated[ApiKey, Depends(get_rate_limited_api_key)],
    uow_factory: Annotated[Callable[[], UnitOfWorkPort], Depends(get_uow_factory)],
    retry_config: Annotated[RetryConfig, Depends(get_retry_config)],
    metrics: Annotated[OperationalMetrics | None, Depends(get_metrics)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> PaymentChainCaptureResponse:
    """Release holds and post authoritative capture journal + outbox (AUTHORIZED -> CAPTURED)."""
    await _reject_non_empty_body(request)
    clean_key = _require_idempotency_key(idempotency_key)

    def _on_retry(_attempt: int, _sqlstate: str) -> None:
        if metrics is not None:
            metrics.record_db_retry()

    result = await CapturePaymentChainUseCase(
        uow_factory=uow_factory,
        retry_config=retry_config,
        on_retry=_on_retry,
    ).execute(
        actor=actor,
        idempotency_key=clean_key,
        chain_id=chain_id,
    )

    if not result.replayed and metrics is not None:
        metrics.record_payment_chain_captured()

    return PaymentChainCaptureResponse(
        id=result.chain_id,
        status=result.status,
        journal_entry_id=result.journal_entry_id,
    )


@router.post(
    "/{chain_id}/reverse",
    response_model=PaymentChainReverseResponse,
    status_code=status.HTTP_200_OK,
)
async def reverse_payment_chain(
    chain_id: UUID,
    request: Request,
    actor: Annotated[ApiKey, Depends(get_rate_limited_api_key)],
    uow_factory: Annotated[Callable[[], UnitOfWorkPort], Depends(get_uow_factory)],
    retry_config: Annotated[RetryConfig, Depends(get_retry_config)],
    metrics: Annotated[OperationalMetrics | None, Depends(get_metrics)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> PaymentChainReverseResponse | JSONResponse:
    """Release hold (AUTHORIZED -> REVERSED) or post compensating reversal (CAPTURED)."""
    await _reject_non_empty_body(request)
    clean_key = _require_idempotency_key(idempotency_key)

    def _on_retry(_attempt: int, _sqlstate: str) -> None:
        if metrics is not None:
            metrics.record_db_retry()

    result = await ReversePaymentChainUseCase(
        uow_factory=uow_factory,
        retry_config=retry_config,
        on_retry=_on_retry,
    ).execute(
        actor=actor,
        idempotency_key=clean_key,
        chain_id=chain_id,
    )

    if result.http_status == 422:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=result.error_body,
        )

    if not result.replayed and metrics is not None:
        metrics.record_payment_chain_reversed()

    return PaymentChainReverseResponse(
        id=result.chain_id,
        status="REVERSED",
        reversal_entry_id=result.reversal_entry_id,
    )
