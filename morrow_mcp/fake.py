"""A stand-in Runtime for the stdio test. Importable only when MORROW_MCP_FAKE is exactly "1".

It never opens Chrome or reads Morrow's settings, and keeps every file under the root it is given
(the test's temp folder), so the real ~/tools/morrow/user is never touched. Its applies make noise
on stdout three ways, so the test can prove none of it reaches the JSON-RPC stream.
"""
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

if os.environ.get("MORROW_MCP_FAKE") != "1":
    raise ImportError("morrow_mcp.fake is for tests only (MORROW_MCP_FAKE=1)")

import morrow_mcp  # noqa: E402,F401  (puts Morrow on sys.path)
from common.answers import AnswerBook  # noqa: E402

from morrow_mcp.questions import Injections, ParkedStore, PerJobAnswers  # noqa: E402


class _Ledger:
    def recent_applications(self, limit):
        return []


class FakeRuntime:
    def __init__(self, root):
        self.root = Path(root)
        self.user = self.root / "user"
        self.parked = ParkedStore(self.user / "mcp" / "parked.json")
        self.per_job = PerJobAnswers(self.user / "mcp" / "per_job.json")
        self.injections = Injections(self.user / "mcp" / "injected.json")
        self.settings = SimpleNamespace(llm_backend="none", answer_mode="propose", external_apply=False,
                                        max_per_company=2, apply_delay_min_s=0.0, apply_delay_max_s=0.0)
        self.engine = self.ledger = None

    def ensure_loaded(self):
        if self.engine is None:
            answers = self.user / "inputs" / "answers.txt"
            answers.parent.mkdir(parents=True, exist_ok=True)
            answers.touch()
            self.engine = SimpleNamespace(book=AnswerBook(str(answers)))
            self.ledger = _Ledger()

    def lane_busy_readonly(self, lane):
        return False

    def run_one(self, url, mode, resume_path=None, company=None, title=None):
        print("noise from print")
        sys.stdout.flush()
        os.write(1, b"noise from fd 1\n")
        subprocess.run(["echo", "child-noise"], check=False)
        if mode != "preview":
            return {"status": "error", "url": url, "detail": "the fake runtime never submits"}
        return {"status": "preview_ok", "site": "fake", "url": url, "title": "", "company": "",
                "detail": "fake preview", "filled": [], "missing": [], "parked_questions": []}

    def open_page(self, site):
        return {"opened_lanes": [], "busy_lanes": [], "failed_lanes": {}, "detail": "fake: no Chrome"}

    def close(self):
        print("fake runtime closed", file=sys.stderr, flush=True)
