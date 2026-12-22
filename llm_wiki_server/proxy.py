"""Global outbound HTTP proxy plumbing — Python port of ``src-tauri/src/proxy.rs``.

At app launch we read the user-set proxy config out of the same
``app-state.json`` the frontend writes (``proxyConfig``), and translate it into
``HTTP_PROXY`` / ``HTTPS_PROXY`` / ``NO_PROXY`` environment variables. httpx
reads those vars on client construction (``trust_env=True`` is the default) and
routes every outbound request through the configured proxy — the same mechanism
Rust relied on with reqwest.

Reading the on-disk JSON directly keeps this module independent of any
settings-binding lifecycle: we only need a stable file path and ``json``.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_BYPASS_LIST = "localhost,127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,*.local"

_tls_lock = threading.Lock()
_tls_accept_invalid_certs = False


@dataclass(slots=True)
class ProxyConfig:
    """``proxyConfig`` in ``app-state.json`` (camelCase keys, per proxy.rs)."""

    enabled: bool = False
    url: str = ""
    bypass_local: bool = True
    accept_invalid_certs: bool = False

    @classmethod
    def from_value(cls, value: Any) -> ProxyConfig:
        data = value if isinstance(value, dict) else {}
        url = data.get("url")
        return cls(
            enabled=bool(data.get("enabled", False)),
            url=url if isinstance(url, str) else "",
            bypass_local=bool(data.get("bypassLocal", True)),
            accept_invalid_certs=bool(data.get("acceptInvalidCerts", False)),
        )


def read_proxy_config_from_store(store_path: Path | None) -> ProxyConfig | None:
    """Read ``proxyConfig`` out of ``app-state.json``; ``None`` when absent.

    A file that cannot be read or parsed behaves like "no proxy section" —
    the caller treats those identically to "no proxy".
    """
    if store_path is None:
        return None
    try:
        parsed = json.loads(store_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict) or "proxyConfig" not in parsed:
        return None
    return ProxyConfig.from_value(parsed["proxyConfig"])


def _set_env(name: str, value: str | None) -> None:
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


def clear_proxy_env() -> None:
    """Remove all three proxy env vars (see proxy.rs ``clear_proxy_env``)."""
    _set_env("HTTP_PROXY", None)
    _set_env("HTTPS_PROXY", None)
    _set_env("NO_PROXY", None)


def apply_proxy_env(config: ProxyConfig) -> str:
    """Apply a proxy config by setting the env vars httpx reads.

    Only ``http://`` and ``https://`` URLs are accepted; anything else
    (SOCKS5, malformed, missing scheme) is treated as "disabled" so the user
    doesn't silently trip over a half-working proxy. Every disabled path MUST
    clear all three env vars — toggling the proxy off must take effect for the
    next client construction, matching the Rust regression tests.
    """
    global _tls_accept_invalid_certs
    url = config.url.strip()
    supported_url = _supported_url(url)
    proxy_active = config.enabled and supported_url

    with _tls_lock:
        _tls_accept_invalid_certs = proxy_active and config.accept_invalid_certs

    if not proxy_active:
        clear_proxy_env()
        if not config.enabled:
            return "disabled"
        if not url:
            return "disabled (empty url)"
        if not supported_url:
            # Mask before logging — an invalid URL might still contain a
            # password the user mis-typed.
            return f"disabled (invalid or unsupported proxy url: {redact_url(url)})"
        return "disabled"

    _set_env("HTTP_PROXY", url)
    _set_env("HTTPS_PROXY", url)
    if config.bypass_local:
        _set_env("NO_PROXY", DEFAULT_BYPASS_LIST)
    else:
        # Bypass off — clear NO_PROXY so a previously-set value doesn't leak.
        _set_env("NO_PROXY", None)
    return (
        f"enabled ({redact_url(url)}, bypass_local={config.bypass_local}, "
        f"accept_invalid_certs={config.accept_invalid_certs})"
    )


def apply_startup_proxy(settings: Any) -> str | None:
    """Startup hook: read ``proxyConfig`` from ``app-state.json`` and apply it.

    Returns the log summary, or ``None`` when no proxy section exists.
    """
    config = read_proxy_config_from_store(settings.app_state_path())
    if config is None:
        return None
    return apply_proxy_env(config)


def tls_verify() -> bool:
    """``verify=`` argument for ``httpx.AsyncClient``.

    Mirrors Rust ``configure_http_client``: invalid certificates are accepted
    only while an active proxy requested it.
    """
    with _tls_lock:
        return not _tls_accept_invalid_certs


def _supported_url(url: str) -> bool:
    if not url:
        return False
    lowered = url.lower()
    if not (lowered.startswith("http://") or lowered.startswith("https://")):
        return False
    rest = url[len("https://" if lowered.startswith("https://") else "http://") :]
    host = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    # Strip optional userinfo so ``http://user:pass@host:port`` counts as valid.
    if "@" in host:
        host = host.rsplit("@", 1)[-1]
    return bool(host)


def redact_url(url: str) -> str:
    """Strip embedded basic-auth credentials before logging.

    ``http://user:pass@host:port`` → ``http://***@host:port``. A ``@`` after
    the first ``/`` is part of the path and must not be matched.
    """
    scheme_end = url.find("://")
    if scheme_end < 0:
        return url
    scheme_end += 3
    after_scheme = url[scheme_end:]
    path_start = after_scheme.find("/")
    if path_start < 0:
        path_start = len(after_scheme)
    userinfo_end = after_scheme[:path_start].find("@")
    if userinfo_end < 0:
        return url
    return url[:scheme_end] + "***" + after_scheme[userinfo_end:]
