"""HTTP web UI, schedule REST API, and transparent AstraMeter reverse proxy."""

from __future__ import annotations

import http.client
import json
import logging
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app.scheduler import SchedulerService

LOGGER = logging.getLogger("astrameter-schedule")

STATIC_DIR = Path(__file__).resolve().parent / "static"
SCHEDULE_HTML_PATH = STATIC_DIR / "schedule.html"

HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

TAB_INJECTION_SCRIPT = (
    '<style data-astrameter-schedule-style="1">'
    "@media (max-width:640px){"
    "nav.tabs{flex-wrap:wrap;overflow-x:visible;padding:0 6px;}"
    "nav.tabs .tab{padding:8px 10px;font-size:0.82rem;}"
    "}"
    "</style>"
    '<script data-astrameter-schedule-nav="1">'
    "(function(){"
    "function ensureTab(){"
    'var nav=document.querySelector("nav.tabs");'
    'if(!nav||nav.querySelector("[data-astrameter-schedule-tab]"))return;'
    'var a=document.createElement("a");'
    'a.className="tab";'
    'a.href="/schedule";'
    'a.setAttribute("data-astrameter-schedule-tab","1");'
    'a.style.textDecoration="none";'
    'a.style.display="inline-flex";'
    'a.style.alignItems="center";'
    'a.textContent="Schedule";'
    "nav.appendChild(a);"
    "}"
    'if(document.readyState==="loading"){'
    'document.addEventListener("DOMContentLoaded",ensureTab);'
    "}else{ensureTab();}"
    "var obs=new MutationObserver(ensureTab);"
    'var root=document.getElementById("app")||document.body||document.documentElement;'
    "if(root)obs.observe(root,{childList:true,subtree:true});"
    "})();"
    "</script>"
)


def inject_schedule_link(html_bytes: bytes) -> bytes:
    """Inject a native Schedule tab script before </body> on AstraMeter's dashboard."""
    text = html_bytes.decode("utf-8", errors="replace")
    if "data-astrameter-schedule-nav" in text:
        return html_bytes
    idx = text.lower().rfind("</body>")
    if idx != -1:
        patched = text[:idx] + TAB_INJECTION_SCRIPT + text[idx:]
    else:
        patched = text + TAB_INJECTION_SCRIPT
    return patched.encode("utf-8")


class ScheduleRequestHandler(BaseHTTPRequestHandler):
    """Serves /schedule + /api/schedule* and optionally proxies all other paths."""

    server_version = "AstraMeterSchedule/1.0"

    def __init__(
        self,
        *args: Any,
        scheduler: SchedulerService,
        upstream_url: str,
        proxy_enabled: bool = True,
        **kwargs: Any,
    ) -> None:
        self.scheduler = scheduler
        self.upstream_url = upstream_url.rstrip("/")
        self.proxy_enabled = proxy_enabled
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        LOGGER.debug("%s - %s", self.address_string(), format % args)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _serve_schedule_page(self) -> None:
        content = SCHEDULE_HTML_PATH.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def _proxy_request(self) -> None:
        if not self.proxy_enabled:
            self._send_json(404, {"error": "Proxy disabled"})
            return

        parsed = urlsplit(self.upstream_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)

        length = int(self.headers.get("Content-Length", "0") or "0")
        req_body = self.rfile.read(length) if length > 0 else None

        fwd_headers: dict[str, str] = {}
        for k, v in self.headers.items():
            lk = k.lower()
            if lk in HOP_BY_HOP_HEADERS or lk == "content-length":
                continue
            if lk == "accept-encoding" and self.path in ("/", "") and self.command == "GET":
                continue
            fwd_headers[k] = v

        if self.path in ("/", "") and self.command == "GET":
            fwd_headers["Accept-Encoding"] = "identity"

        conn_cls = (
            http.client.HTTPSConnection
            if parsed.scheme == "https"
            else http.client.HTTPConnection
        )
        conn = conn_cls(host, port, timeout=10.0)
        try:
            conn.request(self.command, self.path, body=req_body, headers=fwd_headers)
            resp = conn.getresponse()
            resp_body = resp.read()
            resp_headers = resp.getheaders()
        except Exception as exc:
            self._send_json(
                502,
                {"error": f"Upstream AstraMeter unreachable ({self.upstream_url}): {exc}"},
            )
            return
        finally:
            conn.close()

        content_type = ""
        for k, v in resp_headers:
            if k.lower() == "content-type":
                content_type = v.lower()
                break

        if (
            self.command == "GET"
            and self.path.split("?", 1)[0] == "/"
            and resp.status == 200
            and "text/html" in content_type
        ):
            resp_body = inject_schedule_link(resp_body)

        self.send_response(resp.status, resp.reason)
        for k, v in resp_headers:
            lk = k.lower()
            if lk in HOP_BY_HOP_HEADERS or lk == "content-length":
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(resp_body)))
        self.end_headers()
        if self.command != "HEAD" and resp_body:
            self.wfile.write(resp_body)

    def _route(self) -> None:
        route_path = self.path.split("?", 1)[0]

        if self.command in ("GET", "HEAD"):
            if route_path in ("/schedule", "/schedule/"):
                self._serve_schedule_page()
                return
            if route_path == "/api/schedule":
                self._send_json(200, self.scheduler.get_snapshot())
                return
            if route_path == "/api/schedule/health":
                self._send_json(200, {"status": "ok"})
                return

        if self.command in ("PUT", "POST") and route_path == "/api/schedule":
            try:
                body = self._read_json_body()
                updated = self.scheduler.update_config(body)
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True, "config": updated})
            return

        if self.command == "POST" and route_path == "/api/schedule/sync":
            result = self.scheduler.sync_now()
            self._send_json(200 if result.get("ok") else 502, result)
            return

        if self.command == "POST" and route_path == "/api/schedule/override":
            try:
                body = self._read_json_body()
                result = self.scheduler.manual_override(
                    body.get("action", ""), body.get("power_w", 0)
                )
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200 if result.get("ok") else 502, result)
            return

        self._proxy_request()

    def do_GET(self) -> None:
        self._route()

    def do_HEAD(self) -> None:
        self._route()

    def do_POST(self) -> None:
        self._route()

    def do_PUT(self) -> None:
        self._route()

    def do_DELETE(self) -> None:
        self._route()


def create_server(
    host: str,
    port: int,
    *,
    scheduler: SchedulerService,
    upstream_url: str,
    proxy_enabled: bool = True,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer instance."""
    handler_cls = partial(
        ScheduleRequestHandler,
        scheduler=scheduler,
        upstream_url=upstream_url,
        proxy_enabled=proxy_enabled,
    )
    server = ThreadingHTTPServer((host, port), handler_cls)
    server.daemon_threads = True
    return server
