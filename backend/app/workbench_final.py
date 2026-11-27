"""Local Final offline entry point: separate working stores and a hard no-live boundary."""

import json
from pathlib import Path

from app.core.config import Settings
from app.main import create_app
from fastapi.responses import JSONResponse

ROOT = Path(__file__).resolve().parents[2]


def forbidden_provider(**kwargs):
    raise RuntimeError("Final offline provider construction is disabled")


app = create_app(
    Settings(
        _env_file=None,
        document_storage_root=ROOT / "data/final-validation/documents",
        intelligence_storage_root=ROOT / "data/final-validation/intelligence",
    ),
    ai_client_factory=forbidden_provider,
)


class NoLive:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        guarded = (
            scope["type"] == "http"
            and scope["method"] == "POST"
            and scope["path"]
            in {
                "/api/v1/analyses",
                "/api/v1/investigations",
                "/api/v1/evidence-verifications",
                "/api/v1/executions",
            }
        )
        if not guarded:
            return await self.app(scope, receive, send)
        messages, chunks, size = [], [], 0
        while True:
            message = await receive()
            messages.append(message)
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > 1_000_000:
                return await JSONResponse(
                    status_code=413,
                    content={"code": "request_too_large", "message": "Request exceeds limit."},
                )(scope, receive, send)
            chunks.append(chunk)
            if not message.get("more_body"):
                break
        try:
            body = json.loads(b"".join(chunks))
        except (ValueError, UnicodeError):
            body = {}
        if isinstance(body, dict) and (body.get("mode") == "live" or body.get("authorize_live")):
            return await JSONResponse(
                status_code=403,
                content={
                    "code": "stage13a_live_disabled",
                    "message": "Live inference is disabled in Final offline.",
                },
            )(scope, receive, send)

        async def replay():
            return messages.pop(0) if messages else await receive()

        return await self.app(scope, replay, send)


app.add_middleware(NoLive)
