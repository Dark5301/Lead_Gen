from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class MaxBodySizeMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        max_body_bytes: int,
    ) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_length = Headers(scope=scope).get("content-length")

        if (content_length is not None) and (int(content_length) > self.max_body_bytes):
            response = JSONResponse(
                status_code=413, content={"detail": "request too large"}
            )

            await response(scope, receive, send)

            return

        received = 0

        async def receive_with_limit() -> Message:
            nonlocal received
            message = await receive()

            if message["type"] == "http.request":
                received += len(message.get("body", b""))

                if received > self.max_body_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail="request too large",
                    )

            return message

        await self.app(scope, receive_with_limit, send)
