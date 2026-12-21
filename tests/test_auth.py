"""Login gate tests: scrypt hashing, session tokens, lockout, endpoints.

Covers the test plan in ``docs/plans/2026-12-21-login-gate-design.md`` §8:
hash determinism, signed session tokens (tamper/expiry), the 3-strike lockout
state machine, the four ``/api/v1/auth/*`` endpoints, and the two anti-bypass
regressions (bootstrap ``web_token`` and ``allowUnauthenticated``).
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from llm_wiki_server import auth, config
from llm_wiki_server.events import EventBus
from llm_wiki_server.http import create_app

PASSWORD = "s3cret-pass"
LOCAL = ("127.0.0.1", 50000)
REMOTE = ("192.168.1.50", 50000)


def _app(
    tmp_path: Path,
    *,
    state: dict | None = None,
    static_dir: Path | None = None,
):
    config.invalidate_app_state_cache()
    config.invalidate_auth_cache()
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    if state is not None:
        (data_dir / "app-state.json").write_text(json.dumps(state), encoding="utf-8")
        config.invalidate_app_state_cache()
    settings = config.Settings(
        data_dir=data_dir, static_dir=static_dir, web_token="web-tok"
    )
    return create_app(settings, EventBus()), settings


def _client(app, peer: tuple[str, int] = LOCAL) -> TestClient:
    return TestClient(app, client=peer)


def _setup(client: TestClient, password: str = PASSWORD):
    return client.post("/api/v1/auth/setup", json={"password": password})


def _bootstrap_from_html(html: str) -> dict:
    marker = "window.__LLM_WIKI_BOOTSTRAP__="
    start = html.index(marker) + len(marker)
    end = html.index(";</script>", start)
    return json.loads(html[start:end])


# ── scrypt hashing ────────────────────────────────────────────────────────


def test_hash_password_same_salt_is_deterministic_and_salt_changes_digest() -> None:
    salt = b"\x01" * 16
    salt_hex_1, hash_hex_1 = auth.hash_password(PASSWORD, salt)
    salt_hex_2, hash_hex_2 = auth.hash_password(PASSWORD, salt)
    assert (salt_hex_1, hash_hex_1) == (salt_hex_2, hash_hex_2)
    assert salt_hex_1 == salt.hex()
    assert len(bytes.fromhex(hash_hex_1)) == auth.SCRYPT_DKLEN

    _, other_hash = auth.hash_password(PASSWORD, b"\x02" * 16)
    assert other_hash != hash_hex_1

    salt_a, hash_a = auth.hash_password(PASSWORD)
    salt_b, hash_b = auth.hash_password(PASSWORD)
    assert salt_a != salt_b
    assert hash_a != hash_b


def test_verify_password_accepts_match_and_rejects_mismatch() -> None:
    salt_hex, hash_hex = auth.hash_password(PASSWORD, b"\x04" * 16)
    assert auth.verify_password(PASSWORD, salt_hex, hash_hex) is True
    assert auth.verify_password(PASSWORD + "x", salt_hex, hash_hex) is False
    assert auth.verify_password(PASSWORD, "not-hex", hash_hex) is False
    assert auth.verify_password(PASSWORD, salt_hex, "not-hex") is False
    # A digest shorter than dklen is rejected instead of compared partially.
    assert auth.verify_password(PASSWORD, salt_hex, hash_hex[:16]) is False


def test_create_auth_state_fields_and_no_plaintext() -> None:
    state = auth.create_auth_state(PASSWORD)
    assert state["version"] == 1
    assert len(bytes.fromhex(state["salt"])) == 16
    assert len(bytes.fromhex(state["hash"])) == auth.SCRYPT_DKLEN
    assert len(bytes.fromhex(state["sessionKey"])) == 32
    assert isinstance(state["createdAt"], str) and state["createdAt"]
    assert PASSWORD not in json.dumps(state)


# ── stateless session tokens ──────────────────────────────────────────────


def test_session_token_roundtrip_and_ttl() -> None:
    state = auth.create_auth_state(PASSWORD)
    token, expires_at = auth.create_session_token(state["sessionKey"], now=1000)
    assert expires_at == 1000 + auth.SESSION_TTL_SECONDS
    payload = auth.verify_session_token(token, state["sessionKey"], now=1000)
    assert payload is not None
    assert payload["v"] == 1
    assert payload["exp"] == expires_at
    assert len(payload["nonce"]) == 32
    # Still valid one second before expiry, rejected at/after expiry.
    assert auth.verify_session_token(token, state["sessionKey"], now=expires_at - 1)
    assert auth.verify_session_token(token, state["sessionKey"], now=expires_at) is None
    assert auth.verify_session_token(token, state["sessionKey"], now=expires_at + 1) is None


def test_session_token_rejects_tampering_and_wrong_key() -> None:
    state = auth.create_auth_state(PASSWORD)
    key = state["sessionKey"]
    token, _ = auth.create_session_token(key, now=1000)
    payload_b64, sig_b64 = token.split(".")

    def flip(text: str) -> str:
        return ("A" if text[0] != "A" else "B") + text[1:]

    assert auth.verify_session_token(f"{flip(payload_b64)}.{sig_b64}", key, now=1000) is None
    assert auth.verify_session_token(f"{payload_b64}.{flip(sig_b64)}", key, now=1000) is None
    other_key = auth.create_auth_state(PASSWORD)["sessionKey"]
    assert auth.verify_session_token(token, other_key, now=1000) is None
    for bad in ("", "abc", "a.b.c", "%%%%.%%%%", f"{payload_b64}."):
        assert auth.verify_session_token(bad, key, now=1000) is None


# ── lockout state machine ─────────────────────────────────────────────────


def test_lockout_three_failures_lock_then_expire_and_recount() -> None:
    clock = [1000.0]
    lockout = auth.LoginLockout(clock=lambda: clock[0])
    ip = "10.0.0.1"

    assert lockout.retry_after(ip) == 0
    assert lockout.record_failure(ip) == (2, 0)
    assert lockout.record_failure(ip) == (1, 0)
    assert lockout.record_failure(ip) == (0, 60)
    assert lockout.retry_after(ip) == 60
    assert lockout.status(ip) == (True, 60)

    clock[0] += 10.5
    assert lockout.retry_after(ip) == 50  # ceil(49.5)

    clock[0] += 50.0  # lock expired
    assert lockout.retry_after(ip) == 0
    assert lockout.status(ip) == (False, 0)

    # Counting restarts from zero after expiry.
    assert lockout.record_failure(ip) == (2, 0)
    assert lockout.record_failure(ip) == (1, 0)
    assert lockout.record_failure(ip) == (0, 60)


def test_lockout_success_clears_bucket_and_buckets_are_per_ip() -> None:
    clock = [2000.0]
    lockout = auth.LoginLockout(clock=lambda: clock[0])
    assert lockout.record_failure("a") == (2, 0)
    assert lockout.record_failure("a") == (1, 0)
    assert lockout.record_success("a") is True
    assert lockout.record_failure("a") == (2, 0)

    # Another IP has its own counter.
    assert lockout.record_failure("b") == (2, 0)
    assert lockout.record_failure("b") == (1, 0)
    assert lockout.record_failure("b") == (0, 60)
    assert lockout.retry_after("a") == 0
    assert lockout.retry_after("b") == 60
    # record_success refuses to bypass an active lock.
    assert lockout.record_success("b") is False
    assert lockout.retry_after("b") == 60


# ── endpoints ─────────────────────────────────────────────────────────────


def test_status_is_public_and_unconfigured_shape(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    client = _client(app)
    response = client.get("/api/v1/auth/status")
    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "configured": False,
        "authenticated": False,
        "locked": False,
        "retryAfter": 0,
    }


def test_setup_login_and_token_authorization_flow(tmp_path: Path) -> None:
    app, settings = _app(tmp_path)
    client = _client(app)

    # Login before setup is a conflict, not a crash.
    assert client.post("/api/v1/auth/login", json={"password": PASSWORD}).status_code == 409
    # Empty / too-short passwords are validation errors.
    assert _setup(client, "").status_code == 400
    assert _setup(client, "12345").status_code == 400

    created = _setup(client)
    assert created.status_code == 200
    setup_body = created.json()
    session_token = setup_body["token"]
    assert setup_body["ok"] is True
    assert isinstance(session_token, str) and session_token
    assert setup_body["expiresAt"] > 0

    # Second setup is rejected even though the first already configured.
    assert _setup(client, "another-pass").status_code == 409

    # auth.json shape and permissions.
    auth_path = tmp_path / "data" / "auth.json"
    raw = auth_path.read_text(encoding="utf-8")
    stored = json.loads(raw)
    assert stored["version"] == 1
    assert len(bytes.fromhex(stored["salt"])) == 16
    assert len(bytes.fromhex(stored["hash"])) == 32
    assert len(bytes.fromhex(stored["sessionKey"])) == 32
    assert PASSWORD not in raw
    if os.name != "nt":
        assert stat.S_IMODE(auth_path.stat().st_mode) == 0o600

    # Status reports configured + authenticated with the session token.
    status = client.get(
        "/api/v1/auth/status", headers={"x-llm-wiki-token": session_token}
    ).json()
    assert status["configured"] is True
    assert status["authenticated"] is True
    assert status["locked"] is False
    assert "hash" not in status and "sessionKey" not in status

    # Normal API: no token -> 401; session token -> 200 via all three forms.
    assert client.get("/api/v1/state").status_code == 401
    assert client.get("/api/v1/state", headers={"x-llm-wiki-token": session_token}).status_code == 200
    assert client.get(
        "/api/v1/state", headers={"Authorization": f"Bearer {session_token}"}
    ).status_code == 200
    assert client.get("/api/v1/state", params={"token": session_token}).status_code == 200

    # Anti-bypass regression: the per-run bootstrap token is no longer accepted.
    assert client.get(
        "/api/v1/state", headers={"x-llm-wiki-token": settings.web_token}
    ).status_code == 401

    # Login with the right password issues another working token.
    login = client.post("/api/v1/auth/login", json={"password": PASSWORD})
    assert login.status_code == 200
    login_token = login.json()["token"]
    assert client.get("/api/v1/state", headers={"x-llm-wiki-token": login_token}).status_code == 200

    # Logout endpoint is public and a no-op.
    logout = client.post("/api/v1/auth/logout")
    assert logout.status_code == 200 and logout.json()["ok"] is True


def test_login_lockout_http_flow_with_fake_clock(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    clock = [1000.0]
    app.state.auth_lockout = auth.LoginLockout(clock=lambda: clock[0])
    client = _client(app)
    assert _setup(client).status_code == 200

    for expected_remaining in (2, 1):
        response = client.post("/api/v1/auth/login", json={"password": "wrong-pass"})
        assert response.status_code == 401
        body = response.json()
        assert body["ok"] is False
        assert body["remaining"] == expected_remaining

    locked = client.post("/api/v1/auth/login", json={"password": "wrong-pass"})
    assert locked.status_code == 429
    assert locked.json()["retryAfter"] == 60

    # Correct password is still rejected while locked (no bypass).
    still_locked = client.post("/api/v1/auth/login", json={"password": PASSWORD})
    assert still_locked.status_code == 429
    assert still_locked.json()["retryAfter"] == 60

    status = client.get("/api/v1/auth/status").json()
    assert status["locked"] is True and status["retryAfter"] == 60

    clock[0] += 10.0
    assert client.get("/api/v1/auth/status").json()["retryAfter"] == 50

    clock[0] += 50.0
    unlocked_status = client.get("/api/v1/auth/status").json()
    assert unlocked_status["locked"] is False
    assert unlocked_status["retryAfter"] == 0

    # After expiry the counter restarts: one failure leaves 2 attempts.
    after = client.post("/api/v1/auth/login", json={"password": "wrong-pass"})
    assert after.status_code == 401 and after.json()["remaining"] == 2
    ok = client.post("/api/v1/auth/login", json={"password": PASSWORD})
    assert ok.status_code == 200


def test_setup_is_allowed_from_remote(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    remote = _client(app, REMOTE)
    response = _setup(remote)
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert (tmp_path / "data" / "auth.json").exists()
    # First-run only: a second setup cannot overwrite the existing password.
    again = _setup(remote)
    assert again.status_code == 409
    assert remote.get("/api/v1/auth/status").status_code == 200


def test_setup_without_data_dir_returns_400() -> None:
    config.invalidate_auth_cache()
    config.invalidate_app_state_cache()
    settings = config.Settings(data_dir=None, web_token="web-tok")
    app = create_app(settings, EventBus())
    client = _client(app)
    response = _setup(client)
    assert response.status_code == 400
    assert "auth.json" in response.json()["error"]


def test_allow_unauthenticated_does_not_bypass_configured_gate(tmp_path: Path) -> None:
    app, settings = _app(tmp_path, state={"apiConfig": {"allowUnauthenticated": True}})
    client = _client(app)
    # Prior behaviour: reads open while no password exists.
    assert client.get("/api/v1/state").status_code == 200
    assert config.api_auth_required(settings) is False
    assert _setup(client).status_code == 200
    # Password configured -> read endpoints require a token again.
    assert config.api_auth_required(settings) is True
    assert client.get("/api/v1/state").status_code == 401


def test_configured_api_token_stays_valid_after_setup(tmp_path: Path) -> None:
    app, _ = _app(tmp_path, state={"apiConfig": {"token": "api-token-123"}})
    client = _client(app)
    assert _setup(client).status_code == 200
    assert client.get(
        "/api/v1/state", headers={"x-llm-wiki-token": "api-token-123"}
    ).status_code == 200
    assert client.get("/api/v1/state", headers={"x-llm-wiki-token": "web-tok"}).status_code == 401


def test_corrupted_auth_json_is_treated_as_unconfigured(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    auth_path = tmp_path / "data" / "auth.json"
    auth_path.write_text("{not-json", encoding="utf-8")
    config.invalidate_auth_cache()
    client = _client(app)
    assert client.get("/api/v1/auth/status").json()["configured"] is False
    # Setup overwrites the corrupt file.
    assert _setup(client).status_code == 200
    assert json.loads(auth_path.read_text(encoding="utf-8"))["version"] == 1


# ── bootstrap payload ─────────────────────────────────────────────────────


def test_bootstrap_payload_hides_token_once_password_is_configured(
    tmp_path: Path,
) -> None:
    static_dir = tmp_path / "dist"
    static_dir.mkdir()
    (static_dir / "index.html").write_text(
        "<html><head><title>LLM Wiki</title></head><body><div id='root'></div></body></html>",
        encoding="utf-8",
    )
    app, settings = _app(tmp_path, static_dir=static_dir)
    client = _client(app)

    before = _bootstrap_from_html(client.get("/").text)
    assert before["authRequired"] is False
    assert before["token"] == settings.web_token

    assert _setup(client).status_code == 200
    after = _bootstrap_from_html(client.get("/").text)
    assert after["authRequired"] is True
    assert after["token"] == ""

    # Remote peers receive the same payload, but never the per-run token once
    # a password exists — they must authenticate with the session token.
    remote = _client(app, REMOTE)
    remote_bootstrap = _bootstrap_from_html(remote.get("/").text)
    assert remote_bootstrap["authRequired"] is True
    assert remote_bootstrap["token"] == ""
