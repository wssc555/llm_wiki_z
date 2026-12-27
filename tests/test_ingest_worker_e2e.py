"""Real Node/Python ingest smoke test; no browser, network model, or downloads.

Run after ``npm run build:worker`` with
``uv run pytest tests/test_ingest_worker_e2e.py -q``.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "isolated-worker-smoke-token"
SOURCE = "raw/sources/smoke.txt"
OUTPUT = "wiki/concepts/worker-smoke.md"
MARKER = "HEADLESS_WORKER_REAL_OUTPUT"
PAGE = f"---\ntitle: Worker Smoke\ntype: concept\n---\n# Worker Smoke\n\n{MARKER}\n"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _FakeLlm(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _LlmHandler)
        self.requests: list[dict] = []
        self.request_lock = threading.Lock()
        self.delay_s = 0.0
        self.emit_reviews = False

    def recorded(self) -> list[dict]:
        with self.request_lock:
            return list(self.requests)


class _LlmHandler(BaseHTTPRequestHandler):
    server: _FakeLlm

    def log_message(self, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.request_lock:
            self.server.requests.append(body)
        if self.server.delay_s:
            time.sleep(self.server.delay_s)
        messages = body.get("messages", [])
        prompt = "\n".join(str(message.get("content", "")) for message in messages)
        user = str(messages[-1].get("content", "")) if messages else ""
        if "Analyze this source document:" in user:
            content = "Create a concept page about the deterministic worker smoke source."
        elif "## Previously collected material" in user:
            content = f"---\ntitle: Worker Smoke\ntype: concept\n---\n# Worker Smoke\n\nEXISTING_SHARED_CONTENT\n\n{MARKER}\n"
        elif "---FILE:" in prompt or "FILE blocks" in prompt:
            content = f"---FILE: {OUTPUT}---\n{PAGE}\n---END FILE---"
            if self.server.emit_reviews:
                content += "\n---REVIEW: suggestion | Worker recovery follow-up---\nReview survives a worker restart.\nOPTIONS: Create Page | Skip\n---END REVIEW---"
        else:
            content = PAGE
        if "input" in body:
            inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
            data = json.dumps({"data": [{"index": index, "embedding": [1.0, 0.25, 0.5, 0.75]} for index in range(len(inputs))]}).encode()
            content_type = "application/json"
        elif body.get("stream"):
            chunks = [
                {"choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ]
            payload = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
            data = (payload + "data: [DONE]\n\n").encode()
            content_type = "text/event-stream"
        else:
            data = json.dumps({"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}).encode()
            content_type = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(data)


class _Backend:
    def __init__(self, url: str, process: subprocess.Popen, log: Path) -> None:
        self.url = url
        self.process = process
        self.log = log
        self.opener = build_opener(ProxyHandler({}))

    def request(self, path: str, body: dict | None = None, method: str | None = None) -> dict:
        request = Request(
            self.url + "/api/v1" + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"x-llm-wiki-token": TOKEN, "Content-Type": "application/json"},
            method=method,
        )
        with self.opener.open(request, timeout=10) as response:
            return json.load(response)

    def wait(self, predicate, description: str, timeout: float = 60):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                pytest.fail(f"Backend exited ({self.process.returncode})\n{self.log.read_text(encoding='utf-8', errors='replace')[-16000:]}")
            try:
                last = predicate()
                if last:
                    return last
            except (URLError, TimeoutError, ConnectionError) as error:
                last = repr(error)
            time.sleep(0.1)
        pytest.fail(f"Timed out waiting for {description}; last={last!r}\n{self.log.read_text(encoding='utf-8', errors='replace')[-20000:]}")

    def queue(self, project: str) -> dict:
        return self.request(f"/projects/{project}/ingest/queue")["queue"]

    def command(self, project: str, key: str, command: dict) -> dict:
        return self.request(f"/projects/{project}/ingest/commands", {"idempotencyKey": key, "command": command})

    def applied(self, project: str, command_id: str) -> dict | None:
        queue = self.queue(project)
        return queue if command_id in queue.get("appliedCommandIds", []) else None


@pytest.fixture
def worker_backend(tmp_path: Path):
    require_e2e = os.environ.get("REQUIRE_WORKER_E2E") == "1"
    if not (ROOT / "dist-worker/index.mjs").is_file():
        message = "Build the real Node worker first: npm run build:worker"
        if require_e2e:
            pytest.fail(f"worker e2e artifacts missing in CI: {message}")
        pytest.skip(message)
    if shutil.which("node") is None:
        message = "Real worker integration requires Node on PATH"
        if require_e2e:
            pytest.fail(f"worker e2e prerequisites missing in CI: {message}")
        pytest.skip(message)

    fake = _FakeLlm()
    fake_thread = threading.Thread(target=fake.serve_forever, daemon=True)
    fake_thread.start()
    data = tmp_path / "data"
    data.mkdir()
    roots = {name: tmp_path / name for name in ("paused", "running")}
    for root in roots.values():
        (root / "raw/sources").mkdir(parents=True)
        (root / "wiki/concepts").mkdir(parents=True)
        (root / SOURCE).write_text("A deterministic document about headless background workers.\n", encoding="utf-8")
    llm = {
        "provider": "custom", "apiKey": "local-test-only", "model": "worker-model-v1",
        "customEndpoint": f"http://127.0.0.1:{fake.server_port}/v1",
        "maxContextSize": 204800, "ollamaUrl": "http://127.0.0.1:1",
    }
    state = {
        "llmConfig": llm, "outputLanguage": "en",
        "projectRegistry": {name: {"id": name, "path": root.as_posix(), "name": name, "lastOpened": 0} for name, root in roots.items()},
        "apiConfig": {"enabled": True, "token": TOKEN},
        "embeddingConfig": {"enabled": False},
    }
    (data / "app-state.json").write_text(json.dumps(state), encoding="utf-8")
    port = _free_port()
    env = dict(os.environ)
    env.update({"LLM_WIKI_DATA_DIR": str(data), "LLM_WIKI_API_TOKEN": TOKEN, "LLM_WIKI_NO_BROWSER": "1", "PYTHONUNBUFFERED": "1", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"})
    for key in list(env):
        if key.upper().endswith("_PROXY") or key.startswith("LLM_WIKI_WORKER_"):
            env.pop(key)
    script = f"""
import asyncio
import json
import sys
import threading
from pathlib import Path
import uvicorn
from starlette.responses import JSONResponse
from llm_wiki_server.config import Settings
from llm_wiki_server.http.app import create_app

settings = Settings(host='127.0.0.1', port={port}, data_dir=Path({str(data)!r}), no_browser=True)
app = create_app(settings, enable_worker=True)
server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port={port}, log_level='info'))

# Simulate an acknowledgement lost before durable inbox compaction. The real
# worker must receive its already-applied enqueue again on its next poll.
lost_ack = Path({str(tmp_path / 'lost-ack.json')!r})
failure_plan = Path({str(tmp_path / 'failure-plan.json')!r})
failure_reached = Path({str(tmp_path / 'failure-reached')!r})
failure_release = Path({str(tmp_path / 'failure-release')!r})
@app.middleware('http')
async def lose_one_ack(request, call_next):
    if request.url.path.endswith('/projects/running/ingest/commands/ack') and not lost_ack.exists():
        lost_ack.write_text((await request.body()).decode(), encoding='utf-8')
        return JSONResponse({{'ok': True}})
    if failure_plan.exists() and not failure_reached.exists() and request.method == 'POST' and (
        request.url.path.endswith('/fs/text') or request.url.path.endswith('/vector/upsert-chunks')):
        mode = json.loads(failure_plan.read_text(encoding='utf-8'))['mode']
        target = request.query_params.get('path', '').replace('\\\\', '/')
        body = await request.body()
        is_output = target.endswith('/{OUTPUT}')
        is_checkpoint = '/ingest-generation/' in target
        marker = json.loads(body) if is_checkpoint else {{}}
        should_block = (is_output and mode in ('before-file', 'after-file')) or (
            mode == 'after-marker' and is_checkpoint and not marker.get('pendingWrite')
            and '{OUTPUT}' in marker.get('completedPaths', [])) or (
            mode == 'after-images' and '/wiki/sources/' in target and b'<!-- llm-wiki:embedded-images -->' in body) or (
            mode in ('before-review', 'after-review') and target.endswith('/.llm-wiki/review.json')) or (
            mode in ('before-vector', 'after-vector') and request.url.path.endswith('/vector/upsert-chunks'))
        if should_block:
            response = None if mode.startswith('before-') else await call_next(request)
            failure_reached.write_text(mode, encoding='utf-8')
            for _ in range(3000):
                if failure_release.exists():
                    break
                await asyncio.sleep(0.01)
            return response if response is not None else await call_next(request)
    return await call_next(request)

def stop_on_input():
    sys.stdin.buffer.readline()
    server.should_exit = True

threading.Thread(target=stop_on_input, daemon=True).start()
server.run()
"""
    log = tmp_path / "backend.log"
    process = None
    try:
        with log.open("wb") as output:
            process = subprocess.Popen([sys.executable, "-c", script], cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT)
            backend = _Backend(f"http://127.0.0.1:{port}", process, log)
            backend.wait(lambda: backend.request("/health"), "Python HTTP readiness", timeout=30)
            backend.wait(lambda: backend.request("/projects/paused/ingest/status")["status"].get("workerOnline"), "real Node worker heartbeat", timeout=30)
            yield backend, fake, roots, llm
    finally:
        try:
            if process is not None and process.poll() is None:
                # A pipe works on Windows too, where terminate() skips app shutdown.
                with contextlib.suppress(BrokenPipeError, OSError):
                    process.stdin.write(b"stop\n")
                    process.stdin.flush()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=10)
                    else:
                        process.kill()
                    process.wait(timeout=5)
        finally:
            if process is not None and process.stdin is not None:
                process.stdin.close()
            fake.shutdown()
            fake.server_close()
            fake_thread.join(timeout=5)


def test_real_worker_ingests_without_browser_and_isolates_projects(worker_backend) -> None:
    backend, fake, roots, llm = worker_backend
    paused = backend.command("paused", "pause-a", {"type": "pause"})
    backend.wait(lambda: backend.applied("paused", paused["commandId"]), "pause acknowledgement")
    enqueue = {"type": "enqueue", "tasks": [{"kind": "ingest", "payload": {"sourcePath": SOURCE, "folderContext": "Smoke integration"}}]}
    a = backend.command("paused", "enqueue-a", enqueue)
    b = backend.command("running", "enqueue-b", enqueue)
    backend.wait(lambda: backend.applied("paused", a["commandId"]), "paused project enqueue acknowledgement")
    backend.wait(lambda: (roots["running"] / OUTPUT).is_file() and not backend.queue("running")["tasks"], "real headless ingest output and drained queue")
    lost_ack_path = roots["running"].parent / "lost-ack.json"
    backend.wait(lost_ack_path.is_file, "injected lost acknowledgement")
    lost_ack = json.loads(lost_ack_path.read_text(encoding="utf-8"))
    assert b["commandId"] in lost_ack["commandIds"]
    assert MARKER in (roots["running"] / OUTPUT).read_text(encoding="utf-8")
    queue_a = backend.queue("paused")
    assert queue_a["userPaused"] is True
    assert len(queue_a["tasks"]) == 1
    assert queue_a["tasks"][0]["status"] == "pending"
    assert not (roots["paused"] / OUTPUT).exists()
    assert fake.recorded() and {r["model"] for r in fake.recorded()} == {"worker-model-v1"}

    # Replay after completion must preserve the receipt and never enqueue again.
    before = backend.queue("running")
    request_count = len(fake.recorded())
    replay = backend.command("running", "enqueue-b", enqueue)
    assert replay["commandId"] == b["commandId"]
    barrier = backend.command("running", "replay-barrier", {"type": "setLimit", "n": 1})
    after = backend.wait(lambda: backend.applied("running", barrier["commandId"]), "post-replay command acknowledgement")
    assert not after["tasks"]
    assert after["appliedCommandIds"].count(b["commandId"]) == 1
    assert after["revision"] > before["revision"]
    assert len(fake.recorded()) == request_count
    backend.wait(lambda: (roots["running"] / ".llm-wiki/ingest-commands.jsonl").stat().st_size == 0, "inbox prefix acknowledgement")

    # The paused project's first task must see configuration saved after enqueue.
    changed = {**llm, "model": "worker-model-v2"}
    saved = backend.request("/state", {"llmConfig": changed}, "PUT")
    assert saved["ok"]
    revision = backend.request("/ingest/status")["status"]["configRevision"]
    reload_command = backend.command("paused", "reload-a", {"type": "reloadConfig", "configRevision": revision})
    backend.wait(lambda: backend.applied("paused", reload_command["commandId"]), "configuration reload acknowledgement")
    request_boundary = len(fake.recorded())
    resume = backend.command("paused", "resume-a", {"type": "resume"})
    backend.wait(lambda: backend.applied("paused", resume["commandId"]), "resume acknowledgement")
    backend.wait(
        lambda: (roots["paused"] / OUTPUT).is_file() and not backend.queue("paused")["tasks"],
        "resumed project real ingest output",
        timeout=120,
    )
    assert MARKER in (roots["paused"] / OUTPUT).read_text(encoding="utf-8")
    new_requests = fake.recorded()[request_boundary:]
    assert new_requests
    assert {request["model"] for request in new_requests} == {"worker-model-v2"}


def test_two_projects_process_three_sources_each_without_a_browser(worker_backend) -> None:
    backend, fake, roots, _ = worker_backend
    fake.delay_s = 0.2
    sources = ["raw/sources/one.txt", "raw/sources/two.txt", "raw/sources/three.txt"]
    for name, root in roots.items():
        for source in sources:
            (root / source).write_text(f"Document {source} in project {name}.\n", encoding="utf-8")
        backend.command(name, f"three-sources-{name}", {
            "type": "enqueue", "tasks": [{"kind": "ingest", "payload": {"sourcePath": source}} for source in sources],
        })
    backend.wait(
        lambda: all(any(task["status"] == "processing" for task in backend.queue(name)["tasks"]) for name in roots),
        "simultaneous project execution",
    )
    backend.wait(
        lambda: all((root / OUTPUT).is_file() and not backend.queue(name)["tasks"] for name, root in roots.items()),
        "both projects completing three sources",
    )
    for root in roots.values():
        summaries = list((root / "wiki/sources").glob("*.md"))
        assert len(summaries) == 3
        output = (root / OUTPUT).read_text(encoding="utf-8")
        assert output.count(MARKER) == 1
        for source in sources:
            assert Path(source).name in output


def test_worker_cancels_an_active_task_through_the_command_inbox(worker_backend) -> None:
    backend, fake, roots, _ = worker_backend
    fake.delay_s = 2
    backend.command("running", "active-cancel-enqueue", {"type": "enqueue", "tasks": [{"kind": "ingest", "payload": {"sourcePath": SOURCE}}]})
    backend.wait(lambda: fake.recorded(), "active model request")
    command = backend.command("running", "active-cancel", {"type": "cancelAll"})
    queue = backend.wait(lambda: backend.applied("running", command["commandId"]), "cancellation drain acknowledgement")
    assert all(task["status"] == "cancelled" for task in queue["tasks"])
    assert not (roots["running"] / OUTPUT).exists()


def test_worker_recovers_after_forced_termination(worker_backend) -> None:
    backend, fake, roots, _ = worker_backend
    fake.delay_s = 2.0
    command = backend.command(
        "running", "kill-recovery", {"type": "enqueue", "tasks": [{"kind": "ingest", "payload": {"sourcePath": SOURCE}}]}
    )
    backend.wait(lambda: fake.recorded(), "worker started the slow ingest")
    before = backend.request("/ingest/status")["status"]
    pid = before.get("pid")
    assert isinstance(pid, int) and pid > 0
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], check=True, capture_output=True)
    else:
        os.kill(pid, 9)
    fake.delay_s = 0.0
    backend.wait(
        lambda: backend.request("/ingest/status")["status"].get("generation", 0)
        > before.get("generation", 0),
        "worker restart after forced termination",
    )
    backend.wait(
        lambda: (roots["running"] / OUTPUT).is_file() and not backend.queue("running")["tasks"],
        "recovered ingest output and drained queue",
    )
    assert command["commandId"] in backend.queue("running").get("appliedCommandIds", [])


@pytest.mark.parametrize("stage", [
    "before-file", "after-file", "after-marker", "after-images",
    "before-review", "after-review", "before-vector", "after-vector",
])
def test_worker_recovers_each_file_commit_stage(worker_backend, stage: str) -> None:
    backend, fake, roots, _ = worker_backend
    workspace = roots["running"].parent
    fake.emit_reviews = True
    image = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000b49444154789c636000020000050001a5f645400000000049454e44ae426082")
    (roots["running"] / "raw/sources/diagram.png").write_bytes(image)
    (roots["running"] / SOURCE).write_text("A worker source with an image.\n\n![diagram](diagram.png)\n", encoding="utf-8")
    backend.request("/state", {"state": {"multimodalConfig": {"enabled": True, "useMainLlm": True}, "embeddingConfig": {
        "enabled": True, "mode": "cloud", "endpoint": f"http://127.0.0.1:{fake.server_port}/v1",
        "apiKey": "local-test-only", "model": "fake-embedding", "maxChunkChars": 1000,
    }}}, "PUT")
    (roots["running"] / OUTPUT).write_text(
        "---\ntitle: Worker Smoke\ntype: concept\nsources: [other.txt]\n---\n# Worker Smoke\n\nEXISTING_SHARED_CONTENT\n",
        encoding="utf-8",
    )
    (workspace / "failure-plan.json").write_text(json.dumps({"mode": stage}), encoding="utf-8")
    backend.command("running", f"commit-recovery-{stage}", {
        "type": "enqueue", "tasks": [{"kind": "ingest", "payload": {"sourcePath": SOURCE}}],
    })
    backend.wait(lambda: (workspace / "failure-reached").exists(), f"file commit stage {stage}")
    before = backend.request("/ingest/status")["status"]
    pid = before["pid"]
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], check=True, capture_output=True)
    else:
        os.kill(pid, 9)
    (workspace / "failure-release").touch()
    backend.wait(
        lambda: backend.request("/ingest/status")["status"]["generation"] > before["generation"],
        "worker restart during file commit",
    )
    backend.wait(
        lambda: (roots["running"] / OUTPUT).is_file() and not backend.queue("running")["tasks"],
        "recovered file commit and drained queue",
    )
    output = (roots["running"] / OUTPUT).read_text(encoding="utf-8")
    assert output.count(MARKER) == 1
    assert "smoke.txt" in output
    assert "other.txt" in output
    assert output.count("EXISTING_SHARED_CONTENT") == 1
    summaries = list((roots["running"] / "wiki/sources").glob("*.md"))
    assert len(summaries) == 1
    summary = summaries[0].read_text(encoding="utf-8")
    assert summary.count("<!-- llm-wiki:embedded-images -->") == 2
    media = [path for path in (roots["running"] / "wiki/media").rglob("*") if path.is_file()]
    assert len(media) == 1
    assert media[0].read_bytes() == image
    reviews = json.loads((roots["running"] / ".llm-wiki/review.json").read_text(encoding="utf-8"))
    assert len([item for item in reviews if item["title"] == "Worker recovery follow-up"]) == 1
    from llm_wiki_server.storage import lance

    rows = lance.read_all(lance.connect(roots["running"]).open_table(lance.TABLE_V2)).to_pylist()
    assert {row["page_id"] for row in rows} == {"concepts/worker-smoke", "sources/smoke"}
    assert len(rows) == len({row["chunk_id"] for row in rows})


def test_scheduled_import_runs_headless_for_multiple_projects(worker_backend) -> None:
    backend, fake, roots, _ = worker_backend
    valid_inbox = roots["running"].parent / "scheduled-running"
    valid_inbox.mkdir()
    (valid_inbox / "scheduled.txt").write_text("A scheduled headless source.\n", encoding="utf-8")
    missing_inbox = roots["paused"].parent / "scheduled-missing"
    config_url = "/projects/{}/scheduled-import/config"
    backend.request(
        config_url.format("paused"),
        {"enabled": True, "path": str(missing_inbox), "interval": 5, "lastScan": None},
        "PUT",
    )
    backend.request(
        config_url.format("running"),
        {"enabled": True, "path": str(valid_inbox), "interval": 5, "lastScan": None},
        "PUT",
    )
    destination = roots["running"] / "raw/sources/scheduled-import/scheduled.txt"
    backend.wait(lambda: destination.is_file(), "scheduled source copy")
    backend.wait(
        lambda: (roots["running"] / OUTPUT).is_file() and not backend.queue("running")["tasks"],
        "scheduled headless ingest",
    )
    paused_status = backend.request("/projects/paused/scheduled-import/status")["status"]
    assert paused_status["lastError"]

    request_count = len(fake.recorded())
    for project in ("paused", "running"):
        backend.request(
            config_url.format(project),
            {"lastScan": None},
            "PUT",
        )
    backend.wait(
        lambda: backend.request(config_url.format("running"))["config"].get("lastScan") is not None,
        "repeat scheduled scan",
    )
    assert len(fake.recorded()) == request_count
