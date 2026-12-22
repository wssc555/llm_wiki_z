"""Entry point for ``llm-wiki-server`` (Python).

Mirrors ``src-tauri/src/headless.rs`` (+ ``server_bind.rs`` + ``proxy.rs``):

* ``--host/--port/--static-dir/--data-dir/--no-browser`` flags, with the same
  environment fallbacks the Rust server honours — ``LLM_WIKI_BIND_HOST``
  (``LLM_WIKI_HOST`` accepted as an alias), ``LLM_WIKI_NO_BROWSER`` (truthy:
  1/true/yes/on), ``LLM_WIKI_STATIC_DIR``, ``LLM_WIKI_DATA_DIR``;
* bind-host policy from ``server_bind.rs``: flag/env (sanitized) wins, then
  ``apiConfig.allowLanAccess`` in ``app-state.json`` binds ``0.0.0.0``, else
  loopback only; a wildcard bind still opens the browser on ``127.0.0.1``;
* the user's ``proxyConfig`` is translated into ``HTTP_PROXY``/``HTTPS_PROXY``
  /``NO_PROXY`` before any HTTP client is constructed (httpx ``trust_env``);
* the browser-clip bridge starts on port 19827 (``clip_server.rs`` parity);
* bind-with-retry before anything is announced, so a busy port fails loudly
  instead of leaving a browser tab pointing at the old process;
* the default browser opens once the socket is bound (skipped for a LAN bind
  and for ``--no-browser``);
* Ctrl+C is a graceful shutdown: SSE streams close first, then uvicorn drains
  in-flight requests;
* on Windows the console is switched to UTF-8 so CJK log lines do not mojibake.

Run with ``uv run llm-wiki-server`` or ``uv run python -m llm_wiki_server``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import errno
import logging
import os
import socket
import sys
import time
import webbrowser
from pathlib import Path

from . import config
from . import proxy as proxy_module

BIND_RETRY_DELAY_SECS = 2.0
MAX_BIND_RETRIES = 3

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"

DEFAULT_BIND_HOST = "127.0.0.1"
PUBLIC_BIND_HOST = "0.0.0.0"


def _configure_console() -> None:
    """UTF-8 console on Windows, closest equivalent of the Rust console shim."""
    if os.name != "nt":
        return
    with contextlib.suppress(Exception):
        import ctypes

        ctypes.windll.kernel32.SetConsoleOutputCP(65001)  # type: ignore[attr-defined]
        ctypes.windll.kernel32.SetConsoleCP(65001)  # type: ignore[attr-defined]
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]


def env_truthy(value: str | None) -> bool:
    """``LLM_WIKI_NO_BROWSER`` semantics from ``headless.rs::is_truthy``."""
    return value is not None and value.strip().lower() in ("1", "true", "yes", "on")


def sanitize_bind_host(value: str | None) -> str | None:
    """Mirror ``server_bind.rs::sanitize_bind_host`` — no injection through env."""
    if value is None:
        return None
    host = value.strip()
    if not host:
        return None
    valid = all(
        ch.isascii() and (ch.isalnum() or ch in ".-_:[]") for ch in host
    )
    return host if valid else None


def resolve_bind_host(explicit: str | None, settings: config.Settings) -> str:
    """``server_bind.rs::configured_bind_host``: flag → env → store → loopback.

    The ``--host`` flag sets the same effective slot as ``LLM_WIKI_BIND_HOST``
    (Rust's headless main copies the flag into that env var). An invalid or
    empty value falls through to the store, exactly like the Rust ordering.
    """
    candidate = sanitize_bind_host(explicit) or sanitize_bind_host(
        os.environ.get("LLM_WIKI_BIND_HOST") or os.environ.get("LLM_WIKI_HOST")
    )
    if candidate:
        return candidate
    state = config.load_app_state(settings)
    api_config = state.get("apiConfig") if isinstance(state, dict) else None
    if isinstance(api_config, dict) and api_config.get("allowLanAccess") is True:
        return PUBLIC_BIND_HOST
    return DEFAULT_BIND_HOST


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="llm-wiki-server",
        description="LLM Wiki headless service: serves the WebUI and the HTTP/SSE API.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("LLM_WIKI_BIND_HOST") or os.environ.get("LLM_WIKI_HOST"),
        help="bind address (default: 127.0.0.1; LLM_WIKI_BIND_HOST env honoured)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("LLM_WIKI_PORT", config.DEFAULT_PORT)),
    )
    parser.add_argument("--static-dir", default=None, help="built WebUI bundle (dist/)")
    parser.add_argument("--data-dir", default=None, help="app data dir (app-state.json)")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser")
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LLM_WIKI_LOG_LEVEL", "info"),
        choices=["critical", "error", "warning", "info", "debug", "trace"],
    )
    return parser.parse_args(argv)


def bind_socket(host: str, port: int) -> tuple[socket.socket, str]:
    """Bind with retries; raises ``OSError`` when the port stays taken."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    last_error: OSError | None = None
    for attempt in range(MAX_BIND_RETRIES):
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            sock.listen(128)
            sock.set_inheritable(True)
            return sock, "running"
        except OSError as err:
            sock.close()
            last_error = err
            if err.errno not in (errno.EADDRINUSE, errno.EACCES):
                raise
            if attempt + 1 < MAX_BIND_RETRIES:
                time.sleep(BIND_RETRY_DELAY_SECS)
    raise last_error or OSError("bind failed")


def build_settings(args: argparse.Namespace, bind_host: str) -> config.Settings:
    data_dir = Path(args.data_dir) if args.data_dir else config.default_app_data_dir()
    static_dir = config.resolve_static_dir(args.static_dir)
    return config.Settings(
        host=bind_host,
        port=args.port,
        static_dir=static_dir,
        data_dir=data_dir,
        no_browser=args.no_browser or env_truthy(os.environ.get("LLM_WIKI_NO_BROWSER")),
    )


def browse_url(host: str, port: int) -> str:
    """Wildcard binds are not browsable; report loopback (``server_bind.rs``)."""
    display = "127.0.0.1" if host in ("0.0.0.0", "::", "[::]") else host
    if ":" in display and not display.startswith("["):
        display = f"[{display}]"
    return f"http://{display}:{port}/"


def main(argv: list[str] | None = None) -> int:
    _configure_console()
    args = parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), format=LOG_FORMAT)
    log = logging.getLogger("llm_wiki_server")

    # Settings are needed before the bind-host policy can consult the store;
    # build a preliminary copy, resolve the bind host, then pin it.
    preliminary = build_settings(args, DEFAULT_BIND_HOST)
    bind_host = resolve_bind_host(args.host, preliminary)
    settings = build_settings(args, bind_host)

    if settings.data_dir is not None:
        try:
            settings.data_dir.mkdir(parents=True, exist_ok=True)
        except OSError as err:
            log.warning("cannot create data dir %s: %s", settings.data_dir, err)

    # Proxy settings live in app-state.json next to the desktop shell's file.
    # Must run before any outbound HTTP client is constructed.
    proxy_summary = proxy_module.apply_startup_proxy(settings)
    if proxy_summary:
        log.info("[proxy] %s", proxy_summary)

    try:
        sock, status = bind_socket(settings.host, settings.port)
    except OSError as err:
        url = browse_url(settings.host, settings.port)
        print(
            f"llm-wiki-server: cannot bind {settings.host}:{settings.port} — {err}",
            file=sys.stderr,
        )
        print(
            f"Another instance may already be running at {url}. Close it and retry.",
            file=sys.stderr,
        )
        return 2

    from .events import EventBus
    from .http import clip, create_app

    bus = EventBus()
    app = create_app(settings, bus, enable_worker=True)
    shutdown_event = asyncio.Event()
    app.state.shutdown_event = shutdown_event

    @app.on_event("startup")
    async def _bind_loop() -> None:
        import asyncio

        bus.bind_loop(asyncio.get_running_loop())

    # Browser-clip bridge: independent of the API server, non-fatal on port
    # conflict (clip_server.rs warns and continues).
    clip.start_clip_server(settings)

    url = browse_url(settings.host, settings.port)
    log.info("LLM Wiki %s listening on %s (status=%s)", _version(), url, status)
    if settings.static_dir is None:
        log.warning(
            "WebUI bundle not found; set LLM_WIKI_STATIC_DIR or run `npm run build`"
        )
    else:
        log.info("serving WebUI from %s", settings.static_dir)
    if config.api_token(settings) is None and settings.web_token:
        log.info("no API token configured; the WebUI uses the per-run token")

    if not settings.no_browser:
        try:
            webbrowser.open(url)
        except Exception as err:  # noqa: BLE001 - a missing browser is not fatal
            log.warning("could not open a browser: %s", err)

    import uvicorn

    class _ShutdownAwareServer(uvicorn.Server):
        """Signal app-level SSE streams before uvicorn starts its drain wait."""

        def __init__(
            self, config: uvicorn.Config, stop_event: asyncio.Event
        ) -> None:
            super().__init__(config)
            self._stop_event = stop_event

        async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
            self._stop_event.set()
            await super().shutdown(sockets)

    server = _ShutdownAwareServer(
        uvicorn.Config(
            app,
            host=settings.host,
            port=settings.port,
            log_level=args.log_level,
            access_log=False,
            lifespan="on",
            timeout_graceful_shutdown=5,
        ),
        shutdown_event,
    )
    try:
        server.run(sockets=[sock])
    except KeyboardInterrupt:
        log.info("shutting down")
    finally:
        shutdown_event.set()
        bus.close()
        with contextlib.suppress(OSError):
            sock.close()
        clip.stop_clip_server()
    return 0


def _version() -> str:
    from . import __version__

    return __version__


if __name__ == "__main__":
    raise SystemExit(main())
