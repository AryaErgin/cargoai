import asyncio
import json
import logging
import re

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from api.request_logging import RequestLoggingMiddleware


@pytest.mark.parametrize("url,expected_route,expected_status", [
    ("/quote/secret-id?email=private@example.com", "/quote/{key}", 201),
    ("/unknown-private-text", "<unmatched>", 404),
    ("/failure", "/failure", 500),
])
def test_logs_only_bounded_request_metadata(url, expected_route, expected_status, caplog):
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    @app.post("/quote/{key}")
    async def quote(key: str):
        return JSONResponse({"response": "secret quote"}, status_code=201)

    @app.post("/failure")
    async def fail():
        raise RuntimeError("private failure")

    async def call():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                     base_url="http://local.test") as client:
            return await client.post(url, content="private uploaded document",
                                     headers={"Authorization":"Bearer private-token", "X-Request-ID":"untrusted-id"})

    with caplog.at_level(logging.INFO, logger="uvicorn.error.cargoai.requests"):
        response = asyncio.run(call())
    assert response.status_code == expected_status
    rows = [json.loads(r.getMessage()) for r in caplog.records if r.name == "uvicorn.error.cargoai.requests"]
    event, = rows
    assert set(event) == {"request_id", "route", "status", "duration_ms"}
    assert (event["route"], event["status"]) == (expected_route, expected_status)
    assert re.fullmatch("[a-f0-9]{32}", event["request_id"])
    assert type(event["duration_ms"]) is int and event["duration_ms"] >= 0
    if expected_status != 500:
        assert response.headers["X-Request-ID"] == event["request_id"]
    assert all(s not in str(event) for s in ("private", "secret", "untrusted"))
