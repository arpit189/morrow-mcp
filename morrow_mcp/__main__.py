"""`python -m morrow_mcp`: the morrow MCP server on stdio.

Order matters:
1. Take fds 0 and 1 for JSON-RPC alone, before anything can print: the transport gets private
   duplicates of them; fd 1 becomes stderr and fd 0 /dev/null, so Morrow's prints and every child
   process (chromedriver, the claude/codex CLI) write to stderr and cannot read the client's messages.
2. Point Morrow at <root>/user and work from <root>, before any Morrow import (common.paths fixes its
   folders at import), so Morrow never makes a stray ./user elsewhere.
3. Build the server. Nothing loads Morrow or Chrome until a tool needs it.

<root> is MORROW_ROOT (default ~/tools/morrow), which is also where Morrow's code is imported from.
Tests only: MORROW_MCP_FAKE=1 swaps in morrow_mcp.fake.FakeRuntime and keeps all data under
MORROW_MCP_FAKE_ROOT (a new temp folder if unset), while Morrow's code still comes from MORROW_ROOT.
"""
import logging
import logging.handlers
import os
import signal
import sys
import tempfile
from io import TextIOWrapper
from pathlib import Path

import morrow_mcp

logger = logging.getLogger("morrow_mcp")
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """A rotating log that is chmod 600 from its first byte: it holds Morrow's INFO lines."""

    def _open(self):
        stream = super()._open()
        os.chmod(self.baseFilename, 0o600)
        return stream


def fake_mode() -> bool:
    return os.environ.get("MORROW_MCP_FAKE") == "1"


def data_root() -> Path:
    if fake_mode():
        folder = os.environ.get("MORROW_MCP_FAKE_ROOT") or tempfile.mkdtemp(prefix="morrow-mcp-fake-")
        return Path(folder).expanduser().resolve()
    return morrow_mcp.MORROW_ROOT.resolve()


def isolate_stdio() -> tuple:
    """Private duplicates of fds 0 and 1 for the transport; fd 1 -> stderr, fd 0 -> /dev/null."""
    sys.stdout.flush()
    rpc_in, rpc_out = os.dup(0), os.dup(1)  # dup() makes them non-inheritable: children never get them
    os.dup2(2, 1)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    sys.stdout = sys.stderr
    return rpc_in, rpc_out


def prepare(root: Path) -> None:
    os.environ["MORROW_USER_DIR"] = str(root / "user")
    root.mkdir(parents=True, exist_ok=True)
    os.chdir(root)
    logs = root / "user" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handlers = [logging.StreamHandler(sys.stderr),
                _PrivateRotatingFileHandler(logs / "morrow-mcp.log", maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS,
                                            encoding="utf-8")]
    top = logging.getLogger()
    top.setLevel(logging.INFO)  # Morrow's loggers stay at INFO: the file is owner-only
    for handler in handlers:
        handler.setFormatter(formatter)
        top.addHandler(handler)
    logging.getLogger("mcp").setLevel(logging.WARNING)  # the SDK logs every request at INFO


_stopping = False


def _exit_on_signal(signum, frame) -> None:
    global _stopping
    _stopping = True
    raise SystemExit(128 + signum)


def _quiet_signal_shutdown(record: logging.LogRecord) -> bool:
    """asyncio reports the SystemExit a signal raised in its loop as an unhandled error; it is not one."""
    return not (_stopping and record.name == "asyncio" and "shutdown" in record.getMessage())


def handle_signals() -> None:
    """SIGTERM and SIGHUP (a client closing, a logout) end the server through SystemExit, so main()'s
    finally runs and runtime.close() quits Chrome and chromedriver."""
    logging.getLogger("asyncio").addFilter(_quiet_signal_shutdown)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _exit_on_signal)


async def serve(server, rpc_in: int, rpc_out: int) -> None:
    """FastMCP.run_stdio_async, but on the saved fds instead of sys.stdin/sys.stdout."""
    import anyio
    from mcp.server.stdio import stdio_server

    stdin = anyio.wrap_file(TextIOWrapper(os.fdopen(rpc_in, "rb"), encoding="utf-8", errors="replace"))
    stdout = anyio.wrap_file(TextIOWrapper(os.fdopen(rpc_out, "wb"), encoding="utf-8"))
    low = server._mcp_server  # FastMCP has no public way to pass streams in mcp 1.30
    async with stdio_server(stdin, stdout) as (read_stream, write_stream):
        await low.run(read_stream, write_stream, low.create_initialization_options())


def main() -> None:
    rpc_in, rpc_out = isolate_stdio()
    root = data_root()
    prepare(root)

    import anyio
    from morrow_mcp.jobs import JobQueue
    from morrow_mcp.server import build_server

    if fake_mode():
        from morrow_mcp.fake import FakeRuntime
        runtime = FakeRuntime(root)
        logger.warning("MORROW_MCP_FAKE=1: fake runtime on %s (tests only)", root)
    else:
        from morrow_mcp.runtime import RealMorrow, Runtime
        runtime = Runtime(root, RealMorrow())
    server = build_server(JobQueue(runtime), runtime)
    logger.info("morrow MCP server on stdio (root %s)", root)
    handle_signals()
    stopped = None
    try:
        anyio.run(serve, server, rpc_in, rpc_out)
    except SystemExit as exc:
        stopped = exc
    finally:
        try:
            runtime.close()
        except Exception:
            logger.exception("closing the runtime failed")
    if stopped is not None:
        # Cleaned up. The transport's stdin reader is still blocked in a worker thread, which a normal
        # interpreter exit would wait for, so leave at once.
        logger.info("stopped by a signal (%s)", stopped.code)
        logging.shutdown()
        sys.stderr.flush()
        os._exit(stopped.code if isinstance(stopped.code, int) else 1)


if __name__ == "__main__":
    main()
