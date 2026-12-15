from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .collectors import collect
from .config import load_config
from .dashboard import HTML
from .events import apply_event
from .focus import current_focus
from .push import push_glance
from .settings_api import apply_public_settings, connect_integration, public_settings
from .state import update_state
from .usage import build_usage_summary


def build_status() -> dict[str, Any]:
    cfg = load_config()
    rings = collect(cfg)

    def _merge(state: dict[str, Any]) -> dict[str, Any]:
        state["rings"] = rings
        return {
            "version": 1,
            "updatedAt": state.get("updatedAt"),
            "rings": rings,
            "focus": current_focus(state, cfg),
        }

    return update_state(_merge)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None:
        pass

    def _send_json(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        # The dashboard is same-origin; local summaries must not be readable
        # by arbitrary websites or retained in browser/proxy caches.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, html: str) -> None:
        data = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self._send_html(HTML)
        elif path == "/status":
            self._send_json(200, build_status())
        elif path == "/config":
            self._send_json(200, public_settings(load_config()))
        elif path == "/usage":
            self._send_json(200, build_usage_summary())
        elif path == "/integrations":
            self._send_json(200, {"integrations": public_settings(load_config()).get("integrations", [])})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode() or "{}")
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid json"})
            return

        if path == "/event":
            cfg = load_config()
            try:
                update_state(lambda state: apply_event(state, payload, cfg))
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True})
        elif path == "/mock":
            def _apply_mock(state: dict[str, Any]) -> None:
                state["rings"] = payload.get("rings", [])
            update_state(_apply_mock)
            self._send_json(200, {"ok": True})
        elif path == "/glance":
            cfg = load_config()
            status = build_status()
            ok = push_glance(cfg, status["rings"])
            self._send_json(200 if ok else 202, {"pushed": ok})
        elif path == "/config":
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                self._send_json(403, {"error": "config changes are local-only"})
                return
            cfg = load_config()
            try:
                apply_public_settings(cfg, payload)
            except (ValueError, TypeError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True, "config": public_settings(load_config())})
        elif path == "/auth/connect":
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                self._send_json(403, {"error": "authentication actions are local-only"})
                return
            integration_id = payload.get("integrationId")
            if not isinstance(integration_id, str) or not connect_integration(integration_id):
                self._send_json(404, {"error": "unknown integration"})
                return
            self._send_json(200, {"ok": True})
        else:
            self._send_json(404, {"error": "not found"})


def _local_ip() -> str:
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def serve(port: int, host: str = "127.0.0.1") -> None:
    ThreadingHTTPServer.allow_reuse_address = True
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"rinq serving on http://{host}:{port}")
    if host in ("0.0.0.0", ""):
        print(f"open on this network: http://{_local_ip()}:{port}  (iPhone/iPad)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
