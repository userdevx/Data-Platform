"""HTTP server: REST API under /api, static frontend for everything else."""

from __future__ import annotations

import json
import mimetypes
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend import auth  # noqa: E402
from backend.api import router  # noqa: E402
from persistence import store  # noqa: E402

FRONTEND = ROOT / "frontend"
MAX_BODY = 11 * 1024 * 1024


class Request:
    def __init__(self, handler: "Handler", query: dict[str, str]) -> None:
        self.handler = handler
        self.query = query
        self.user_id: str | None = None
        self.token: str | None = None
        self._body: bytes | None = None

    def body(self) -> bytes:
        if self._body is None:
            length = int(self.handler.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ValueError("Request body is too large.")
            self._body = self.handler.rfile.read(length) if length else b""
        return self._body

    def json(self) -> dict:
        try:
            value = json.loads(self.body() or b"{}")
        except ValueError as error:
            raise ValueError("Body must be JSON.") from error
        if not isinstance(value, dict):
            raise ValueError("Body must be a JSON object.")
        return value


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        if os.environ.get("APP_LOG"):
            super().log_message(format, *args)

    def _send(self, status: int, payload, content_type: str = "application/json") -> None:
        if isinstance(payload, tuple):
            payload, content_type = payload
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _api(self, method: str) -> None:
        parts = urlsplit(self.path)
        found = router.match(method, parts.path)
        if found is None:
            return self._send(404, {"error": "Not found"})
        handler, params, needs_auth = found
        query = {key: values[-1] for key, values in parse_qs(parts.query).items()}
        request = Request(self, query)
        if needs_auth:
            header = self.headers.get("Authorization", "")
            request.token = header[7:].strip() if header.startswith("Bearer ") else None
            request.user_id = auth.user_for_token(request.token)
            if request.user_id is None:
                return self._send(401, {"error": "Sign in required."})
        try:
            status, payload = handler(request, **params)
        except PermissionError as error:
            status, payload = 401, {"error": str(error)}
        except ValueError as error:
            status, payload = 400, {"error": str(error)}
        self._send(status, payload)

    def _static(self) -> None:
        relative = urlsplit(self.path).path.lstrip("/") or "index.html"
        target = (FRONTEND / relative).resolve()
        if not target.is_relative_to(FRONTEND) or not target.is_file():
            target = FRONTEND / "index.html"
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix == ".js":
            content_type = "text/javascript"
        self._send(200, target.read_bytes(), content_type)

    def do_GET(self):
        self._api("GET") if self.path.startswith("/api/") else self._static()

    def do_POST(self):
        self._api("POST")

    def do_PUT(self):
        self._api("PUT")

    def do_DELETE(self):
        self._api("DELETE")


def main() -> None:
    store.backend()  # create or open the Data Engine store before serving
    host = os.environ.get("APP_HOST", "127.0.0.1")
    port = int(os.environ.get("APP_PORT", "8000"))
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"SERVING http://{host}:{server.server_address[1]}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
