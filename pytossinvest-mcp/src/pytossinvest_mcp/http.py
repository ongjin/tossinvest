from __future__ import annotations

import hmac

from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import valid_bearer


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Reject any request without a valid `Authorization: Bearer <token>` header.

    Constant-time comparison (hmac.compare_digest) avoids leaking the token via
    response timing. This is the entire endpoint-auth surface for http mode.
    """

    def __init__(self, app, *, token: str) -> None:
        if not valid_bearer(token):
            raise ValueError("a non-empty ASCII bearer token without spaces is required")
        super().__init__(app)
        self._token = token.encode("utf-8")

    async def dispatch(self, request: Request, call_next):
        headers = request.headers.getlist("authorization")
        scheme, _, presented = headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
        # compare bytes: compare_digest raises TypeError on non-ASCII str (a 500, not a 401)
        if scheme.lower() != "bearer" or not hmac.compare_digest(presented.encode("utf-8"), self._token):
            return JSONResponse({"error": "unauthorized"}, status_code=401,
                                headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)


def build_http_app(mcp, *, auth_token: str, **transport) -> Starlette:
    """Wrap the Streamable-HTTP ASGI app (mounted at /mcp) with bearer auth.

    `transport` carries the options SDK v2 moved from the server constructor onto
    streamable_http_app() (stateless_http, transport_security) — see server.transport_kwargs.
    """
    app = mcp.streamable_http_app(**transport)
    app.add_middleware(BearerAuthMiddleware, token=auth_token)
    return app


def serve_http(app, *, host: str, port: int) -> None:  # pragma: no cover - thin uvicorn wrapper
    """Run the ASGI app with uvicorn. uvicorn is an optional ([http]) dependency,
    imported here so stdio installs and the test suite never need it."""
    import uvicorn

    uvicorn.run(app, host=host, port=port)
