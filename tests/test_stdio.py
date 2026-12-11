"""End to end over stdio: `python -m morrow_mcp` in fake mode, on a temp data root."""
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import morrow_mcp
from mcp.types import LATEST_PROTOCOL_VERSION

URL = "https://www.instahyre.com/job-123456-backend-engineer-at-acme-bangalore/"
REAL_USER = morrow_mcp.MORROW_ROOT / "user"


# Change in normal use (Chrome profiles, logs, the ledger), whether or not a test runs.
BUSY = ("browser", "logs", "db")


def snapshot(folder):
    """Every path under the folder with its mtime and size (folders too, so a new file shows), except
    the top-level folders in BUSY."""
    seen = {}
    if not folder.exists():
        return seen
    for dirpath, dirnames, filenames in os.walk(folder):
        if dirpath == str(folder):
            dirnames[:] = [name for name in dirnames if name not in BUSY]
        for name in [""] + dirnames + filenames:
            path = os.path.join(dirpath, name) if name else dirpath
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            seen[os.path.relpath(path, folder)] = (info.st_mtime_ns, info.st_size)
    return seen


class Client:
    def __init__(self, proc):
        self.proc = proc
        self.lines = []
        self._lines = queue.Queue()
        self._next = 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for raw in self.proc.stdout:
            self._lines.put(raw)
        self._lines.put(None)

    def send(self, method, params=None, notify=False):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not notify:
            self._next += 1
            message["id"] = self._next
        self.proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        self.proc.stdin.flush()
        return message.get("id")

    def reply(self, id_, timeout=5.0):
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise AssertionError("no reply to %s; got %r" % (id_, self.lines))
            try:
                raw = self._lines.get(timeout=left)
            except queue.Empty:
                continue
            if raw is None:
                raise AssertionError("server closed stdout; got %r" % self.lines)
            self.lines.append(raw)
            message = json.loads(raw)  # every line must be JSON-RPC
            assert message.get("jsonrpc") == "2.0", raw
            if message.get("id") == id_:
                assert "error" not in message, message
                return message["result"]

    def drain(self):
        """Check whatever the server wrote after the last awaited reply (call once it has exited)."""
        while True:
            try:
                raw = self._lines.get_nowait()
            except queue.Empty:
                return
            if raw is None:
                return
            self.lines.append(raw)
            assert json.loads(raw).get("jsonrpc") == "2.0", raw

    def call(self, name, **arguments):
        result = self.reply(self.send("tools/call", {"name": name, "arguments": arguments}))
        assert result.get("isError") is not True, result
        return result["structuredContent"]


def test_stdio_round_trip_keeps_stdout_clean(tmp_path):
    data = tmp_path / "data"
    env = {key: value for key, value in os.environ.items() if key != "MORROW_USER_DIR"}
    env.update({"MORROW_MCP_FAKE": "1", "MORROW_MCP_FAKE_ROOT": str(data), "LLM_BACKEND": "none"})
    before = snapshot(REAL_USER)
    stderr = open(tmp_path / "stderr.txt", "wb")
    started = time.monotonic()
    proc = subprocess.Popen([sys.executable, "-m", "morrow_mcp"], cwd=tmp_path, env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr)
    client = None
    try:
        client = Client(proc)
        init = client.reply(client.send("initialize", {
            "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"}}))
        assert time.monotonic() - started < 3
        assert init["serverInfo"]["name"] == "morrow"
        assert "apply_batch" in init["instructions"]
        client.send("notifications/initialized", notify=True)

        tools = client.reply(client.send("tools/list"))["tools"]
        assert len(tools) == 10

        job = client.call("apply", url=URL)["job_id"]
        end = time.monotonic() + 10
        while True:
            status = client.call("job_status", job_id=job)
            if status["state"] == "done" or time.monotonic() > end:
                break
            time.sleep(0.05)
        assert status["state"] == "done"
        assert status["result"]["status"] == "preview_ok"

        assert client.call("session_status")["lanes"]["instahyre"] == {"busy": False}
        assert client.call("pending_questions")["questions"] == []
        saved = client.call("answer_question", question="Are you willing to relocate?", answer="Yes")
        assert saved == {"saved": True, "jobs_now_ready": 0, "previous_answer": None}
        assert client.call("applied_history") == {"applications": []}
    finally:
        proc.kill()
        proc.wait(5)
        if client is not None:
            client.reader.join(5)
        proc.stdin.close()
        proc.stdout.close()
        stderr.close()
    client.drain()

    noise = (tmp_path / "stderr.txt").read_text(encoding="utf-8", errors="replace")
    # the fake really made noise (print, a raw fd-1 write and a child's stdout), and it all went to stderr
    assert "noise from print" in noise and "noise from fd 1" in noise and "child-noise" in noise
    assert not any(b"noise" in line for line in client.lines)
    assert (data / "user" / "logs" / "morrow-mcp.log").is_file()
    assert "A: Yes" in (data / "user" / "inputs" / "answers.txt").read_text(encoding="utf-8")
    assert snapshot(REAL_USER) == before


def test_snapshot_skips_busy_folders_but_sees_inputs_resume_and_mcp(tmp_path):
    for part in ("browser/lanes/x", "logs", "db", "inputs", "resume", "mcp"):
        (tmp_path / part).mkdir(parents=True)
        (tmp_path / part / "f").write_text("1")
    seen = snapshot(tmp_path)
    assert not any(key.split(os.sep)[0] in BUSY for key in seen)
    for part in ("inputs", "resume", "mcp"):
        assert os.path.join(part, "f") in seen
    before = snapshot(tmp_path)
    (tmp_path / "mcp" / "parked.json").write_text("{}")
    (tmp_path / "db" / "naukri_bot.db").write_text("x")
    after = snapshot(tmp_path)
    assert set(after) - set(before) == {os.path.join("mcp", "parked.json")}


def _started(tmp_path):
    data = tmp_path / "data"
    env = {key: value for key, value in os.environ.items() if key != "MORROW_USER_DIR"}
    env.update({"MORROW_MCP_FAKE": "1", "MORROW_MCP_FAKE_ROOT": str(data), "LLM_BACKEND": "none"})
    stderr = open(tmp_path / "stderr.txt", "wb")
    proc = subprocess.Popen([sys.executable, "-m", "morrow_mcp"], cwd=tmp_path, env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr)
    client = Client(proc)
    client.reply(client.send("initialize", {"protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
                                            "clientInfo": {"name": "test", "version": "0"}}))
    return proc, client, stderr, data


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_a_signal_runs_the_cleanup(tmp_path, sig):
    proc, client, stderr, _ = _started(tmp_path)
    try:
        proc.send_signal(sig)
        proc.wait(10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)
        client.reader.join(5)
        proc.stdin.close()
        proc.stdout.close()
        stderr.close()
    text = (tmp_path / "stderr.txt").read_text(encoding="utf-8", errors="replace")
    assert "fake runtime closed" in text, text  # runtime.close() ran: Chrome and chromedriver would quit
    assert proc.returncode == 128 + sig
    assert "Traceback" not in text and "unhandled" not in text, text


def test_log_file_rotates_and_is_owner_only(tmp_path):
    import logging
    import logging.handlers
    from morrow_mcp import __main__ as entry
    top = logging.getLogger()
    handlers, level = list(top.handlers), top.level
    cwd = os.getcwd()
    saved_user_dir = os.environ.get("MORROW_USER_DIR")
    try:
        entry.prepare(tmp_path / "root")
        added = [h for h in top.handlers if h not in handlers]
        files = [h for h in added if isinstance(h, logging.FileHandler)]
        assert len(files) == 1 and isinstance(files[0], logging.handlers.RotatingFileHandler)
        handler = files[0]
        assert (handler.maxBytes, handler.backupCount) == (5 * 1024 * 1024, 3)
        log = tmp_path / "root" / "user" / "logs" / "morrow-mcp.log"
        assert Path(handler.baseFilename) == log
        assert log.stat().st_mode & 0o777 == 0o600
        handler.doRollover()
        assert log.stat().st_mode & 0o777 == 0o600
        assert (log.parent / "morrow-mcp.log.1").stat().st_mode & 0o777 == 0o600
        assert logging.getLogger("mcp").level == logging.WARNING
        assert logging.getLogger("common.answers").getEffectiveLevel() == logging.INFO
        assert logging.getLogger("sites_bot.external").getEffectiveLevel() == logging.INFO
    finally:
        for handler in [h for h in top.handlers if h not in handlers]:
            top.removeHandler(handler)
            handler.close()
        top.setLevel(level)
        logging.getLogger("mcp").setLevel(logging.NOTSET)
        os.chdir(cwd)
        if saved_user_dir is None:
            os.environ.pop("MORROW_USER_DIR", None)
        else:
            os.environ["MORROW_USER_DIR"] = saved_user_dir


def test_fake_module_refuses_without_the_flag(monkeypatch):
    sys.modules.pop("morrow_mcp.fake", None)
    for value in (None, "", "0", "true", "1 ", "yes"):
        if value is None:
            monkeypatch.delenv("MORROW_MCP_FAKE", raising=False)
        else:
            monkeypatch.setenv("MORROW_MCP_FAKE", value)
        with pytest.raises(ImportError):
            import morrow_mcp.fake  # noqa: F401
        sys.modules.pop("morrow_mcp.fake", None)


@pytest.mark.parametrize("value, fake", [("1", True), ("true", False), ("1 ", False), ("", False), (None, False)])
def test_fake_mode_only_for_exactly_1(monkeypatch, value, fake):
    from morrow_mcp import __main__ as entry
    if value is None:
        monkeypatch.delenv("MORROW_MCP_FAKE", raising=False)
    else:
        monkeypatch.setenv("MORROW_MCP_FAKE", value)
    assert entry.fake_mode() is fake


def test_real_data_root_is_morrow_root(monkeypatch):
    from morrow_mcp import __main__ as entry
    monkeypatch.delenv("MORROW_MCP_FAKE", raising=False)
    monkeypatch.setenv("MORROW_MCP_FAKE_ROOT", "/tmp/ignored")
    assert entry.data_root() == morrow_mcp.MORROW_ROOT.resolve()
