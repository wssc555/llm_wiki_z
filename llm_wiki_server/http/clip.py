"""Browser-clip bridge — Python port of ``src-tauri/src/clip_server.rs``.

The Web Clipper extension talks to this separate HTTP server on port 19827:

* ``GET  /status``        → ``{"ok":true,"version":"0.1.0"}``
* ``GET  /project``       → the currently selected project path
* ``POST /project``       → select the project for subsequent clips
* ``GET  /projects``      → every project the bridge has seen
* ``POST /projects``      → replace the seen-project list
* ``GET  /clips/pending`` → clips written since the last poll (drains the list)
* ``POST /clip``          → write one clip into ``raw/sources/`` and queue it

Behaviour that must not drift:

* loopback callers are trusted (pre-LAN desktop/extension behaviour); any LAN
  caller must present the API token or a password-gate session token — exposing
  clip/project endpoints without authentication would leak project paths and
  permit writes;
* every JSON response is one compact line; paths are normalised to forward
  slashes on ingress so comparisons against frontend-normalised paths succeed
  on Windows;
* a port conflict is a warning, never fatal — the main API server on 19828
  must not be starved by a busy clip port (bind retry ×3, then give up).
"""

from __future__ import annotations

import json
import re
import socket
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .. import auth, config, projects
from ..http import security

PORT = 19827
MAX_BIND_RETRIES = 3
BIND_RETRY_DELAY_SECS = 2.0
ALLOW_HEADERS = "Content-Type, Authorization, X-LLM-Wiki-Token"
ALLOW_METHODS = "GET, POST, PATCH, DELETE, OPTIONS"

_state_lock = threading.Lock()
_current_project: str = ""
_all_projects: list[list[str]] = []  # [name, path] pairs, insertion-ordered
_pending_clips: list[dict[str, str]] = []  # {projectPath, filePath}

_server: ThreadingHTTPServer | None = None
_thread: threading.Thread | None = None
_start_attempted: bool = False
_last_bind_ok: bool = False


def current_project_path() -> str:
    with _state_lock:
        return _current_project


def seen_projects() -> list[tuple[str, str]]:
    with _state_lock:
        return [(name, path) for name, path in _all_projects]


def pending_clips() -> list[dict[str, str]]:
    with _state_lock:
        clips = list(_pending_clips)
        _pending_clips.clear()
        return clips


def start_clip_server(settings: config.Settings) -> bool:
    """Start the bridge in a daemon thread. ``False`` when the port is busy."""
    global _server, _thread, _start_attempted, _last_bind_ok
    _start_attempted = True

    class _Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in settings.host else socket.AF_INET
        daemon_threads = True
        allow_reuse_address = True

    handler = _make_handler(settings)
    last_error: Exception | None = None
    for attempt in range(1, MAX_BIND_RETRIES + 1):
        try:
            _server = _Server((settings.host, PORT), handler)
            break
        except OSError as err:
            last_error = err
            if attempt < MAX_BIND_RETRIES:
                threading.Event().wait(BIND_RETRY_DELAY_SECS)
    if _server is None:
        import logging

        logging.getLogger("llm_wiki_server").warning(
            "[Clip Server] Address %s:%s unavailable after %d attempts: %s",
            settings.host,
            PORT,
            MAX_BIND_RETRIES,
            last_error,
        )
        _last_bind_ok = False
        return False

    _thread = threading.Thread(target=_server.serve_forever, name="clip-server", daemon=True)
    _thread.start()
    _last_bind_ok = True
    import logging

    logging.getLogger("llm_wiki_server").info(
        "[Clip Server] Listening on http://%s:%s", settings.host, PORT
    )
    return True


def stop_clip_server() -> None:
    global _server, _thread, _start_attempted, _last_bind_ok
    server = _server
    _server, _thread, _start_attempted, _last_bind_ok = None, None, False, False
    if server is not None:
        server.shutdown()
        server.server_close()


def clip_server_status() -> str:
    """Report bridge state from the server process, not from a browser probe.

    A remote/HTTPS WebUI cannot reach port 19827 directly (port not published,
    mixed-content block, loopback bind), so the frontend must not infer the
    bridge's health from its own fetch. The server knows whether it owns the
    port and whether the serving thread is alive.
    """
    if not _start_attempted:
        return "error"
    if not _last_bind_ok:
        return "port_conflict"
    if _server is not None and _thread is not None and _thread.is_alive():
        return "running"
    return "error"


def _make_handler(settings: config.Settings) -> type[BaseHTTPRequestHandler]:
    class ClipHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass  # keep the service log quiet; uvicorn owns request logs

        # -- plumbing --------------------------------------------------------

        def _same_site_origin(self, origin: str) -> bool:
            """Reflect the WebUI origin when it shares this server's hostname.

            The clip bridge lives on a different port, so a remote browser's
            request is cross-origin even though it talks to the same machine.
            """
            from urllib.parse import urlparse

            try:
                hostname = urlparse(origin).hostname
            except ValueError:
                return False
            host = self.headers.get("Host", "")
            host_name = host.rsplit(":", 1)[0].strip("[]") if ":" in host else host.strip()
            return bool(hostname) and hostname == host_name

        def _cors(self) -> dict[str, str]:
            headers = {
                "Access-Control-Allow-Methods": ALLOW_METHODS,
                "Access-Control-Allow-Headers": ALLOW_HEADERS,
                "Content-Type": "application/json",
            }
            origin = self.headers.get("Origin")
            if origin and (
                security.is_allowed_browser_origin(origin) or self._same_site_origin(origin)
            ):
                headers["Access-Control-Allow-Origin"] = origin
                headers["Vary"] = "Origin"
                headers["Access-Control-Allow-Private-Network"] = "true"
            return headers

        def _send(self, status: int, body: str) -> None:
            data = body.encode("utf-8")
            headers = self._cors()
            headers["Content-Length"] = str(len(data))
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def _json(self, payload: dict[str, Any]) -> str:
            return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

        def _read_body(self) -> str:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0:
                return ""
            return self.rfile.read(length).decode("utf-8", errors="replace")

        def _loopback(self) -> bool:
            try:
                import ipaddress

                return ipaddress.ip_address(self.client_address[0]).is_loopback
            except ValueError:
                return False

        def _authorized(self) -> bool:
            if self._loopback():
                return True
            candidates: list[str] = []
            configured = config.api_token(settings)
            if configured:
                candidates.append(configured)
            # Per-run token is only a credential before the password gate exists.
            if settings.web_token and not config.auth_configured(settings):
                candidates.append(settings.web_token)

            presented: list[str] = []
            header_token = self.headers.get("X-LLM-Wiki-Token") or ""
            if header_token:
                presented.append(header_token)
            authorization = self.headers.get("Authorization") or ""
            if authorization.startswith("Bearer "):
                bearer = authorization[len("Bearer ") :]
                if bearer:
                    presented.append(bearer)
            if not presented:
                return False
            for token in presented:
                if any(
                    security.constant_time_eq(token, candidate) for candidate in candidates
                ):
                    return True
                # Password-gate session token (7-day signed HMAC).
                if auth.verify_session_for_settings(settings, token) is not None:
                    return True
            return False

        # -- dispatch --------------------------------------------------------

        def do_OPTIONS(self) -> None:  # noqa: N802
            headers = self._cors()
            headers["Access-Control-Max-Age"] = "600"
            headers["Content-Length"] = "0"
            self.send_response(204)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            if not self._authorized():
                self._send(401, self._json({"ok": False, "error": "Missing or invalid API token"}))
                return
            route = self.path.split("?", 1)[0]
            if route == "/status":
                self._send(200, self._json({"ok": True, "version": "0.1.0"}))
            elif route == "/project":
                self._send(200, self._json({"ok": True, "path": current_project_path()}))
            elif route == "/projects":
                current = current_project_path()
                items = [
                    {"name": name, "path": path, "current": path == current}
                    for name, path in seen_projects()
                ]
                self._send(200, self._json({"ok": True, "projects": items}))
            elif route == "/clips/pending":
                self._send(
                    200,
                    self._json({"ok": True, "clips": pending_clips()}),
                )
            else:
                self._send(404, self._json({"ok": False, "error": "Not found"}))

        def do_POST(self) -> None:  # noqa: N802
            if not self._authorized():
                self._send(401, self._json({"ok": False, "error": "Missing or invalid API token"}))
                return
            route = self.path.split("?", 1)[0]
            body = self._read_body()
            if route == "/project":
                result = handle_set_project(body)
                self._send(_ok_status(result, 400), result)
            elif route == "/projects":
                handle_set_projects(body)
                self._send(200, self._json({"ok": True}))
            elif route == "/clip":
                result = handle_clip(body)
                self._send(_ok_status(result, 500), result)
            else:
                self._send(404, self._json({"ok": False, "error": "Not found"}))

    return ClipHandler


def _ok_status(result: str, failure_status: int) -> int:
    """HTTP status for a handler that returned a JSON envelope string.

    Parse the envelope instead of substring-matching ``"ok":true`` —
    ``json.dumps`` renders ``"ok": true`` with a space, so the old check
    classified every success as a failure (POST /project always answered 400).
    """
    try:
        return 200 if json.loads(result).get("ok") is True else failure_status
    except (json.JSONDecodeError, AttributeError):
        return failure_status


# ── handlers (mirror clip_server.rs) ─────────────────────────────────────


def handle_set_project(body: str) -> str:
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as err:
        return json.dumps({"ok": False, "error": f"Invalid JSON: {err}"})
    if not isinstance(parsed, dict) or not isinstance(parsed.get("path"), str):
        return json.dumps({"ok": False, "error": "path field is required"})
    # Normalize to forward slashes so downstream comparisons against
    # frontend-normalized paths succeed. The clip bridge owns the "current"
    # project marker (api_server.rs::load_projects reads clip's current), so
    # feed it into the shared registry the /api/v1/projects list merges.
    path = parsed["path"].replace("\\", "/")
    with _state_lock:
        global _current_project
        _current_project = path
    projects.set_current_project(path)
    return json.dumps({"ok": True})


def handle_set_projects(body: str) -> None:
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return
    if not isinstance(parsed, dict):
        return
    items = parsed.get("projects")
    if not isinstance(items, list):
        return
    with _state_lock:
        global _all_projects
        _all_projects = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_name, raw_path = item.get("name"), item.get("path")
            name = raw_name if isinstance(raw_name, str) else ""
            path = raw_path if isinstance(raw_path, str) else ""
            if path:
                _all_projects.append([name, path])
    for name, path in seen_projects():
        projects.register_clip_project(name, path)


def _clip_slug(title: str) -> str:
    # Keep alphanumeric (Unicode-aware, like Rust char::is_alphanumeric),
    # space and '-'; everything else becomes a separator space.
    cleaned = "".join(c if (c.isalnum() or c in (" ", "-")) else " " for c in title)
    slug = "-".join(cleaned.split()).lower()
    return slug[:50]


_CLIP_ESCAPE = re.compile(r'"')


def handle_clip(body: str) -> str:
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as err:
        return json.dumps({"ok": False, "error": f"Invalid JSON: {err}"})
    if not isinstance(parsed, dict):
        parsed = {}

    raw_title, raw_url, raw_content = parsed.get("title"), parsed.get("url"), parsed.get("content")
    title = raw_title if isinstance(raw_title, str) else "Untitled"
    url = raw_url if isinstance(raw_url, str) else ""
    content = raw_content if isinstance(raw_content, str) else ""

    project_path_from_body = parsed.get("projectPath")
    project_path = (
        project_path_from_body
        if isinstance(project_path_from_body, str) and project_path_from_body
        else current_project_path()
    ).replace("\\", "/")

    if not project_path:
        return json.dumps(
            {
                "ok": False,
                "error": "projectPath is required (set via POST /project or include in request body)",
            }
        )
    if not content:
        return json.dumps({"ok": False, "error": "content is required"})

    now = datetime.now()
    date = now.strftime("%Y-%m-%d")
    date_compact = now.strftime("%Y%m%d")

    base_name = f"{_clip_slug(title)}-{date_compact}"
    dir_path = Path(project_path) / "raw" / "sources"
    try:
        dir_path.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        return json.dumps({"ok": False, "error": f"Failed to create directory: {err}"})

    file_path = dir_path / f"{base_name}.md"
    counter = 2
    while file_path.exists():
        file_path = dir_path / f"{base_name}-{counter}.md"
        counter += 1

    # Same frontmatter template as clip_server.rs (quotes escaped).
    title_escaped = _CLIP_ESCAPE.sub(r'\\"', title)
    url_escaped = _CLIP_ESCAPE.sub(r'\\"', url)
    markdown = (
        f'---\ntype: clip\ntitle: "{title_escaped}"\nurl: "{url_escaped}"\n'
        f"clipped: {date}\norigin: web-clip\nsources: []\ntags: [web-clip]\n---\n\n"
        f"# {title}\n\nSource: {url}\n\n{content}\n"
    )
    try:
        file_path.write_text(markdown, encoding="utf-8")
    except OSError as err:
        return json.dumps({"ok": False, "error": f"Failed to write file: {err}"})

    full = str(file_path).replace("\\", "/")
    base = project_path.rstrip("/") + "/"
    relative_path = full[len(base):] if full.startswith(base) else full

    with _state_lock:
        _pending_clips.append({"projectPath": project_path, "filePath": full})

    return json.dumps({"ok": True, "path": relative_path})
