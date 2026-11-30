import asyncio
import logging

from starlette.requests import Request
from starlette.responses import Response

from app.main import WebSocketLoggingMiddleware


def test_chat_request_log_omits_query_string(caplog):
    request = Request({"type": "http", "method": "GET", "scheme": "http", "path": "/api/v1/chat/ws", "query_string": b"token=synthetic-secret", "headers": []})

    async def next_request(_request):
        return Response()

    with caplog.at_level(logging.INFO, logger="websocket_middleware"):
        asyncio.run(WebSocketLoggingMiddleware(None).dispatch(request, next_request))

    assert "/api/v1/chat/ws" in caplog.text
    assert "synthetic-secret" not in caplog.text


def test_uvicorn_websocket_log_redacts_legacy_query_token(caplog):
    import app.main  # noqa: F401  installs the filter
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        logging.getLogger("uvicorn.error").info(
            '%s - "WebSocket %s" [accepted]', "127.0.0.1:1", "/api/v1/chat/ws/1?token=synthetic-secret&x=1")
    assert "synthetic-secret" not in caplog.text
    assert "/api/v1/chat/ws/1?token=[redacted]&x=1" in caplog.text
