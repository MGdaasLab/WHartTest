from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit


@dataclass
class AsgiResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")


class AsgiTestClient:
    """Zero-SSL in-memory ASGI 3.0 test client for FastAPI (supports lifespan & full HTTP stack)."""

    def __init__(self, app: Any):
        self.app = app
        self._loop: asyncio.AbstractEventLoop | None = None

    def __enter__(self) -> AsgiTestClient:
        self._loop = asyncio.new_event_loop()
        if hasattr(self.app, "state") and hasattr(self.app.state, "runtime"):
            self._loop.run_until_complete(self.app.state.runtime.start())
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._loop is not None:
            if hasattr(self.app, "state") and hasattr(self.app.state, "runtime"):
                self._loop.run_until_complete(self.app.state.runtime.stop())
            self._loop.close()
            self._loop = None

    async def _request_async(
        self,
        method: str,
        url: str,
        *,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> AsgiResponse:
        parts = urlsplit(url)
        path = unquote(parts.path or "/")
        qs = parts.query or ""
        if params:
            extra_qs = urlencode({k: v for k, v in params.items() if v is not None})
            qs = f"{qs}&{extra_qs}" if qs else extra_qs
        query_string = qs.encode("utf-8")

        raw_body = b""
        req_headers: dict[str, str] = {k.lower(): v for k, v in (headers or {}).items()}
        if json_body is not None:
            raw_body = json.dumps(json_body).encode("utf-8")
            req_headers.setdefault("content-type", "application/json")
            req_headers.setdefault("content-length", str(len(raw_body)))

        asgi_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in req_headers.items()]
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": query_string,
            "headers": asgi_headers,
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
        }

        request_sent = False
        status_code = 200
        resp_headers: dict[str, str] = {}
        body_chunks: list[bytes] = []

        async def receive() -> dict[str, Any]:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                for k_bytes, v_bytes in message.get("headers", []):
                    k_str = k_bytes.decode("latin-1")
                    v_str = v_bytes.decode("latin-1")
                    resp_headers[k_str] = v_str
                    resp_headers[k_str.lower()] = v_str
                    if k_str.lower() == "etag":
                        resp_headers["ETag"] = v_str
            elif message["type"] == "http.response.body":
                body_chunks.append(message.get("body", b""))

        await self.app(scope, receive, send)
        return AsgiResponse(
            status_code=status_code,
            headers=resp_headers,
            body=b"".join(body_chunks),
        )

    def request(
        self,
        method: str,
        url: str,
        *,
        json: Any = None,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> AsgiResponse:
        if self._loop is not None:
            return self._loop.run_until_complete(
                self._request_async(method, url, json_body=json, headers=headers, params=params)
            )
        return asyncio.run(self._request_async(method, url, json_body=json, headers=headers, params=params))

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> AsgiResponse:
        return self.request("GET", url, headers=headers, params=params)

    def post(
        self,
        url: str,
        *,
        json: Any = None,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> AsgiResponse:
        return self.request("POST", url, json=json, headers=headers, params=params)

    def put(
        self,
        url: str,
        *,
        json: Any = None,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> AsgiResponse:
        return self.request("PUT", url, json=json, headers=headers, params=params)

    def delete(
        self,
        url: str,
        *,
        json: Any = None,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> AsgiResponse:
        return self.request("DELETE", url, json=json, headers=headers, params=params)
