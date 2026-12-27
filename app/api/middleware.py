from __future__ import annotations

import json
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.metrics import OperationalMetrics

MAX_REQUEST_BODY_BYTES = 1_048_576

_PAYLOAD_TOO_LARGE_BODY = json.dumps(
    {
        "error": {
            "code": "PAYLOAD_TOO_LARGE",
            "message": f"Request body exceeds {MAX_REQUEST_BODY_BYTES} bytes",
        }
    }
).encode("utf-8")


class _PayloadTooLargeError(Exception):
    """Internal signal raised when streamed request body exceeds max_bytes."""


async def _send_413(send: Send) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(_PAYLOAD_TOO_LARGE_BODY)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": _PAYLOAD_TOO_LARGE_BODY, "more_body": False})


class OperationalMiddleware:
    """Pure ASGI middleware for exact 1 MiB body-size enforcement and aggregate metrics."""

    def __init__(self, app: ASGIApp, *, max_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        app_obj: Any = scope.get("app")
        metrics: OperationalMetrics | None = (
            getattr(app_obj.state, "metrics", None) if app_obj is not None else None
        )

        # Fast-reject declared Content-Length > max_bytes before reading body.
        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                try:
                    if int(value.decode("ascii")) > self.max_bytes:
                        if metrics is not None:
                            metrics.record_status(413)
                        await _send_413(send)
                        return
                except ValueError:
                    pass

        received_bytes = 0
        response_started = False

        async def bounded_receive() -> Message:
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                body: bytes = message.get("body", b"")
                received_bytes += len(body)
                if received_bytes > self.max_bytes:
                    raise _PayloadTooLargeError()
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                if metrics is not None:
                    metrics.record_status(int(message["status"]))
            await send(message)

        try:
            await self.app(scope, bounded_receive, tracked_send)
        except _PayloadTooLargeError:
            if not response_started:
                if metrics is not None:
                    metrics.record_status(413)
                await _send_413(send)
