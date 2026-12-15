"""Local, read-only HTTP server for ``crew dashboard`` (D31).

Standard library only. GET requests only; there is no endpoint that changes a
run, so approval gates stay in the terminal. Requests whose ``Host`` header is
not the address the server listens on are refused (DNS rebinding), and the page
is served with a strict Content-Security-Policy.
"""

from __future__ import annotations

import json
import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.resources import files
from typing import Any
from urllib.parse import parse_qs, urlsplit

from crew.config.loader import ProjectPaths
from crew.dashboard import snapshot
from crew.domain.errors import NotFoundError
from crew.persistence.store import Store

log = logging.getLogger(__name__)

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}


def _static(name: str) -> bytes:
    return files("crew.dashboard").joinpath("static", name).read_bytes()


class DashboardServer(HTTPServer):
    """One request at a time: the page polls a few small endpoints."""

    def __init__(self, host: str, port: int, store: Store, paths: ProjectPaths) -> None:
        self.store = store
        self.paths = paths
        super().__init__((host, port), DashboardHandler)

    @property
    def url(self) -> str:
        host, port = str(self.server_address[0]), self.server_address[1]
        shown = f"[{host}]" if ":" in host else host
        return f"http://{shown}:{port}/"

    def allowed_hosts(self) -> set[str]:
        host, port = str(self.server_address[0]), self.server_address[1]
        names = {host} | (LOCAL_HOSTS if host in LOCAL_HOSTS else set())
        allowed: set[str] = set()
        for name in names:
            shown = f"[{name}]" if ":" in name else name
            allowed |= {shown, f"{shown}:{port}"}
        return allowed


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer
    server_version = "crew-dashboard"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        log.debug("dashboard: " + format, *args)

    def do_GET(self) -> None:
        if self.headers.get("Host", "") not in self.server.allowed_hosts():
            self._send_json({"error": "unexpected Host header"}, HTTPStatus.FORBIDDEN)
            return
        url = urlsplit(self.path)
        try:
            if url.path in STATIC:
                name, content_type = STATIC[url.path]
                self._send(HTTPStatus.OK, _static(name), content_type)
            elif url.path == "/api/runs":
                self._send_json({"runs": snapshot.list_runs(self.server.store)})
            elif url.path.startswith("/api/runs/"):
                self._run_endpoint(url.path.removeprefix("/api/runs/"), parse_qs(url.query))
            else:
                self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        except NotFoundError as exc:
            self._send_json({"error": exc.message}, HTTPStatus.NOT_FOUND)
        except Exception:
            log.exception("dashboard request failed: %s", url.path)
            self._send_json({"error": "internal error"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _run_endpoint(self, rest: str, query: dict[str, list[str]]) -> None:
        run_id, _, sub = rest.partition("/")
        if not snapshot.RUN_ID_PATTERN.match(run_id):
            self._send_json({"error": "not a run id"}, HTTPStatus.BAD_REQUEST)
        elif sub == "":
            self._send_json(snapshot.run_detail(self.server.store, run_id))
        elif sub == "activity":
            try:
                offset = int(query.get("offset", ["0"])[0])
            except ValueError:
                offset = 0
            self._send_json(snapshot.activity(self.server.paths, run_id, offset))
        else:
            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def _send_json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)
