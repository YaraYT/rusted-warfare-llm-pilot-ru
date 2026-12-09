from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlparse


class DebugPanel:
    def __init__(
        self,
        summary: Callable[[], dict[str, Any]],
        host: str = "127.0.0.1",
        port: int = 8322,
        *,
        events: Callable[[int], list[dict[str, Any]]] | None = None,
        event_stats: Callable[[], dict[str, Any]] | None = None,
        control: Callable[[str, Mapping[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("debug API may only bind to loopback")
        self.summary = summary
        self.events = events
        self.event_stats = event_stats
        self.control = control
        self.host = host
        self.port = port
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        if self.server is not None:
            return
        summary = self.summary
        events = self.events
        event_stats = self.event_stats
        control = self.control

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path == "/api/summary":
                    self._send(200, summary())
                    return
                if parsed.path == "/api/events":
                    limit_text = parse_qs(parsed.query).get("limit", ["100"])[0]
                    try:
                        limit = int(limit_text)
                    except (TypeError, ValueError):
                        self._send(400, {"error": "limit должен быть целым числом"})
                        return
                    if not 1 <= limit <= 300:
                        self._send(400, {"error": "limit должен быть от 1 до 300"})
                        return
                    self._send(200, {
                        "events": events(limit) if events is not None else [],
                        "stats": event_stats() if event_stats is not None else {},
                    })
                    return
                if parsed.path == "/":
                    body = (
                        "<!doctype html><meta charset='utf-8'><title>Отладка RTS</title>"
                        "<main><h1>Отладка RTS</h1><p>Только для внутренней проверки. Локальный диагностический API.</p>"
                        "<pre id='state'>Загрузка…</pre><script>async function refresh(){"
                        "const r=await fetch('/api/summary');document.getElementById('state').textContent="
                        "JSON.stringify(await r.json(),null,2)}refresh();setInterval(refresh,2000)</script></main>"
                    ).encode("utf-8")
                    self._send_bytes(200, body, "text/html; charset=utf-8")
                    return
                self._send(404, {"error": "Not found"})

            def do_POST(self) -> None:
                host_header = self.headers.get("Host", "")
                host = (urlparse("//" + host_header).hostname or "").lower()
                if host not in {"127.0.0.1", "localhost", "::1"}:
                    self._send(403, {"error": "Доступ разрешён только с этого компьютера"})
                    return
                origin = self.headers.get("Origin")
                if origin:
                    parsed_origin = urlparse(origin)
                    if parsed_origin.scheme != "http" or parsed_origin.netloc.lower() != host_header.lower():
                        self._send(403, {"error": "Межсайтовый запрос отклонён"})
                        return
                if self.headers.get_content_type() != "application/json":
                    self._send(415, {"error": "Требуется Content-Type: application/json"})
                    return
                parsed = urlparse(self.path)
                controls = {
                    "/api/control/map-image": "map-image",
                    "/api/control/ai-enabled": "ai-enabled",
                    "/api/control/ai-restart": "ai-restart",
                    "/api/control/model-rotation": "model-rotation",
                }
                operation = controls.get(parsed.path)
                if operation is None or control is None:
                    self._send(404, {"error": "Unknown control operation"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 1 <= length <= 32768:
                        raise ValueError("Некорректный размер запроса")
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("Ожидался JSON-объект")
                    result = control(operation, payload)
                except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
                    self._send(400, {"error": str(exc)})
                    return
                except Exception:
                    self._send(500, {"error": "Не удалось применить динамическую настройку"})
                    return
                self._send(200, result)

            def _send(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send_bytes(status, body, "application/json; charset=utf-8")

            def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer((self.host, self.port), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name="rts-debug-panel")
        self.thread.start()

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self.thread is not None:
            self.thread.join(timeout=2)
            self.thread = None
