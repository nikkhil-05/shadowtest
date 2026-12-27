"""
proxy.py — the recording reverse proxy (port 8000 by default).

Clients talk to the proxy as if it were the real service.  For every request
the proxy:
  1. forwards it unchanged (method, path, query, headers, body) to the target
     service (v1);
  2. sends the real response straight back to the client;
  3. AFTER the response is sent, saves the request and response to SQLite in a
     background task, so recording never slows the client down.

Start it through the CLI:
    python -m shadowtest.cli record --target http://localhost:8001 --session demo
"""
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.background import BackgroundTask

from . import storage

# Hop-by-hop headers belong to one TCP connection and must not be forwarded.
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
              "te", "trailers", "transfer-encoding", "upgrade"}
# Request headers we don't forward: httpx sets host/length itself, and
# we ask for an uncompressed body so we can store readable text.
SKIP_REQUEST_HEADERS = HOP_BY_HOP | {"host", "content-length", "accept-encoding"}
# Response headers we drop: Starlette recomputes the length, and httpx has
# already decompressed the body.
SKIP_RESPONSE_HEADERS = HOP_BY_HOP | {"content-length", "content-encoding"}
# Secrets that must never be written to disk.
SENSITIVE_HEADERS = {"authorization", "cookie", "set-cookie", "proxy-authorization"}

ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]


def create_app(target: str, session: str) -> FastAPI:
    """Build a proxy app that forwards to `target` and records into `session`."""
    target = target.rstrip("/")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # One shared client means connection pooling (keep-alive) to the target.
        app.state.client = httpx.AsyncClient(timeout=30.0, follow_redirects=False)
        yield
        await app.state.client.aclose()

    app = FastAPI(title="ShadowTest recording proxy", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/__shadowtest__/status")
    async def status():
        """Internal health check for the proxy itself. Not forwarded or recorded."""
        return {"proxy": "ok", "target": target, "session": session}

    @app.api_route("/{full_path:path}", methods=ALL_METHODS)
    async def proxy(full_path: str, request: Request):
        body = await request.body()
        query = request.url.query
        url = f"{target}{request.url.path}" + (f"?{query}" if query else "")
        fwd_headers = {k: v for k, v in request.headers.items()
                       if k.lower() not in SKIP_REQUEST_HEADERS}

        start = time.perf_counter()
        try:
            upstream = await request.app.state.client.request(
                request.method, url, headers=fwd_headers, content=body)
        except httpx.RequestError as exc:
            return JSONResponse(status_code=502,
                                content={"error": f"ShadowTest proxy: upstream unreachable ({exc})"})
        latency_ms = (time.perf_counter() - start) * 1000

        resp_headers = {k: v for k, v in upstream.headers.items()
                        if k.lower() not in SKIP_RESPONSE_HEADERS}

        # Remove secrets before anything is stored.
        safe_req_headers = {k: v for k, v in fwd_headers.items()
                            if k.lower() not in SENSITIVE_HEADERS}
        safe_resp_headers = {k: v for k, v in resp_headers.items()
                             if k.lower() not in SENSITIVE_HEADERS}

        # Starlette runs the BackgroundTask only after the response has been
        # sent. The sync DB write runs in a thread pool, off the event loop.
        record = BackgroundTask(
            storage.save_recording,
            session, request.method, request.url.path, query,
            safe_req_headers, body.decode("utf-8", errors="replace"),
            upstream.status_code, safe_resp_headers,
            upstream.content.decode("utf-8", errors="replace"), latency_ms,
        )
        return Response(content=upstream.content, status_code=upstream.status_code,
                        headers=resp_headers, background=record)

    return app
