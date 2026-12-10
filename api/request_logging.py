"""Bounded HTTP completion events for the operator's process logger."""
import json
import logging
from time import monotonic
from uuid import uuid4

logger = logging.getLogger("uvicorn.error.cargoai.requests")


class RequestLoggingMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = monotonic()
        request_id = uuid4().hex
        status = 500

        async def response(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, response)
        finally:
            route = getattr(scope.get("route"), "path", None) or "<unmatched>"
            logger.info(json.dumps({"request_id": request_id, "route": route[:160], "status": status,
                                    "duration_ms": round((monotonic() - started) * 1000)}, separators=(",", ":")))
