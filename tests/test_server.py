import asyncio
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import morrow_mcp  # noqa: F401  (puts Morrow on sys.path)
import pytest
from common import llm
from common.answers import AnswerBook
from common.browser_lanes import BOARD_LANES
from common.shared_files import locked_file

from morrow_mcp import server as server_module
from morrow_mcp.jobs import JobQueue
from morrow_mcp.questions import Injections, ParkedStore, PerJobAnswers, inject_answer
from morrow_mcp.server import FACTS_FILE, HOW_TO_ANSWER, LOADING, MODE_ERROR, build_server

TOOLS = {"apply", "job_status", "apply_batch", "batch_status", "pending_questions", "answer_question",
         "retry_pending", "open_login", "session_status", "applied_history"}
URL = "https://www.instahyre.com/job-123456-backend-engineer-at-acme-bangalore/"
RELOCATE = "Are you willing to relocate to Bangalore?"
PYTHON = "How many years of Python experience do you have?"


class SharedBook:
    """Stands in for the worker's AnswerBook: the server may read its path, never call into it."""

    def __init__(self, path):
        self.path = path
        self.profile_fingerprint = None


class FakeLedger:
    def __init__(self, runtime):
        self.runtime = runtime
        self.limits = []

    def recent_applications(self, limit):
        self.runtime.hold()
        self.limits.append(limit)
        return [{"job_id": "instahyre-123456", "status": "applied_platform",
                 "at": datetime(2026, 12, 11, 9, 30), "detail": "Instahyre shows Applied"}]


class FakeRuntime:
    """What the server needs from Runtime. Every slow call waits on `block` when it is set."""

    def __init__(self, tmp_path):
        self.user = tmp_path / "user"
        self.answers = self.user / "inputs" / "answers.txt"
        self.answers.parent.mkdir(parents=True)
        self.answers.write_text("", encoding="utf-8")
        self.parked = ParkedStore(self.user / "mcp" / "parked.json")
        self.per_job = PerJobAnswers(self.user / "mcp" / "per_job.json")
        self.injections = Injections(self.user / "mcp" / "injected.json")
        self._settings = SimpleNamespace(llm_backend="none", answer_mode="propose", external_apply=False,
                                         max_per_company=2, apply_delay_min_s=0.0, apply_delay_max_s=0.0)
        self.engine = self.ledger = None
        self.block = None
        self.busy = {}
        self.calls = []
        self.names = []
        self.opened = []

    def hold(self):
        if self.block is not None:
            self.block.wait(10)

    @property
    def settings(self):
        self.hold()
        return self._settings

    def ensure_loaded(self):
        self.hold()
        if self.engine is None:
            self.engine = SimpleNamespace(book=SharedBook(str(self.answers)))
            self.ledger = FakeLedger(self)

    def lane_busy_readonly(self, lane):
        self.hold()
        return self.busy.get(lane, False)

    def run_one(self, url, mode, resume_path=None, company=None, title=None):
        self.hold()
        self.calls.append((url, mode, resume_path))
        self.names.append((company, title))
        return {"status": "preview_ok" if mode == "preview" else "applied", "url": url}

    def open_page(self, site):
        self.hold()
        self.opened.append(site)
        return {"opened_lanes": [site], "busy_lanes": [], "failed_lanes": {}}


@pytest.fixture
def made(tmp_path):
    runtime = FakeRuntime(tmp_path)
    queue = JobQueue(runtime, sleep=lambda seconds: None)
    try:
        yield runtime, queue, build_server(queue, runtime)
    finally:
        if runtime.block is not None:
            runtime.block.set()


async def _call(server, name, args):
    content, structured = await server.call_tool(name, args)
    return structured


def call(server, name, **args):
    return asyncio.run(_call(server, name, args))


def wait_done(queue, id_, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        status = queue.status(id_)
        if status["state"] == "done":
            return status
        time.sleep(0.005)
    raise AssertionError("not done: %r" % queue.status(id_))


def test_all_ten_tools_listed(made):
    _, _, server = made
    tools = asyncio.run(server.list_tools())
    assert {tool.name for tool in tools} == TOOLS
    assert server.name == "morrow"


@pytest.mark.parametrize("tool, args", [
    ("apply", {"url": URL}),
    ("apply_batch", {"urls": [URL]}),
    ("retry_pending", {}),  # R1: preview, not the design's "live"
])
def test_mode_defaults_to_preview(made, tool, args):
    runtime, queue, server = made
    result = call(server, tool, **args)
    id_ = result.get("job_id") or result.get("batch_id")
    wait_done(queue, id_)
    if tool == "retry_pending":
        assert queue._records[id_]["mode"] == "preview"
    else:
        assert runtime.calls == [(URL, "preview", None)]


def test_mode_schema_offers_only_preview_and_live(made):
    _, _, server = made
    for tool in asyncio.run(server.list_tools()):
        if "mode" in tool.inputSchema["properties"]:
            mode = tool.inputSchema["properties"]["mode"]
            assert mode["enum"] == ["preview", "live"] and mode["default"] == "preview", tool.name


@pytest.mark.parametrize("mode", ["Live", "dry", True, None, "live ", "LIVE", "", 1, ["live"], "null"])
@pytest.mark.parametrize("tool, args", [
    ("apply", {"url": URL}),
    ("apply_batch", {"urls": [URL]}),
    ("retry_pending", {}),
])
def test_bad_mode_rejected(made, tool, args, mode):
    runtime, queue, server = made
    assert call(server, tool, mode=mode, **args) == {"error": MODE_ERROR}
    assert queue.active() == {"running": [], "queued": []}
    # nothing took an id: the next real submit is the first one
    assert queue.submit(URL, "preview", None) == "j-1"
    wait_done(queue, "j-1")
    assert runtime.calls == [(URL, "preview", None)]


def test_live_mode_accepted(made):
    runtime, queue, server = made
    job = call(server, "apply", url=URL, mode="live")["job_id"]
    wait_done(queue, job)
    assert runtime.calls == [(URL, "live", None)]


def test_every_tool_returns_under_5s(made):
    """Every slow runtime call blocks for 10 s; all ten tools, called together, still answer in < 5 s."""
    runtime, queue, server = made
    runtime.block = threading.Event()
    calls = {
        "apply": {"url": URL},
        "job_status": {"job_id": "j-1"},
        "apply_batch": {"urls": ["https://cutshort.io/job/Backend-Engineer-Acme-abc123"]},
        "batch_status": {"batch_id": "b-2"},
        "pending_questions": {},
        "answer_question": {"question": RELOCATE, "answer": "Yes"},
        "retry_pending": {},
        "open_login": {"site": "instahyre"},
        "session_status": {},
        "applied_history": {},
    }

    async def timed(name, args):
        started = time.monotonic()
        result = await _call(server, name, args)
        return name, time.monotonic() - started, result

    async def everything():
        return await asyncio.gather(*(timed(name, args) for name, args in calls.items()))

    results = {name: (took, result) for name, took, result in asyncio.run(everything())}
    assert set(results) == TOOLS
    for name, (took, _) in results.items():
        assert took < 5, name
    assert results["answer_question"][1] == {"error": LOADING}
    assert results["applied_history"][1] == {"error": LOADING}
    status = results["session_status"][1]
    assert status["lanes"] == {lane: {"busy": None, "note": "still loading"} for lane in BOARD_LANES}
    assert status["llm_backend"] is None and status["settings_note"] == "still loading"
    assert results["apply"][1]["job_id"].startswith("j-")
    assert "state" in results["job_status"][1]
    runtime.block.set()
    time.sleep(0.3)
    assert runtime.answers.read_text(encoding="utf-8") == ""  # nothing saved after reporting "loading"


def test_bounded_calls_do_not_block_other_tools(made):
    """A tool waiting on Morrow must not hold up the event loop for the others."""
    runtime, queue, _ = made
    server = build_server(queue, runtime, wait_s=1.0)
    runtime.block = threading.Event()

    async def both():
        slow = asyncio.ensure_future(_call(server, "session_status", {}))
        await asyncio.sleep(0.05)
        started = time.monotonic()
        quick = await _call(server, "job_status", {"job_id": "j-9"})
        took = time.monotonic() - started
        await slow
        return quick, took

    quick, took = asyncio.run(both())
    assert quick == {"id": "j-9", "state": "unknown"}
    assert took < 0.5


def test_answer_question_reports_ready_jobs(made):
    runtime, _, server = made
    job_a = {"url": "https://a/1", "title": "Backend Engineer", "company": "Acme", "site": "instahyre"}
    job_b = {"url": "https://b/2", "title": "SDE 2", "company": "Beta", "site": "cutshort"}
    runtime.parked.add(job_a, [{"question": RELOCATE, "reason": "no fact", "options": None}])
    runtime.parked.add(job_b, [{"question": RELOCATE, "reason": "no fact", "options": None},
                               {"question": PYTHON, "reason": "no fact", "options": None}])
    assert call(server, "answer_question", question=RELOCATE, answer="Yes") == {
        "saved": True, "jobs_now_ready": 1, "previous_answer": None}
    assert call(server, "answer_question", question=PYTHON, answer="5") == {
        "saved": True, "jobs_now_ready": 2, "previous_answer": None}
    book = AnswerBook(str(runtime.answers))
    assert book.answer_for(RELOCATE) == "Yes" and book.answer_for(PYTHON) == "5"
    assert "Saved via morrow-mcp on" in runtime.answers.read_text(encoding="utf-8")


def test_answer_question_returns_the_previous_answer(made):
    runtime, _, server = made
    runtime.answers.write_text("Q: %s\nA: No\n" % RELOCATE, encoding="utf-8")
    assert call(server, "answer_question", question=RELOCATE, answer="Yes")["previous_answer"] == "No"
    assert call(server, "answer_question", question=RELOCATE, answer="Yes, anywhere")["previous_answer"] == "Yes"


COVER = "Why are you interested in this role?"


def test_answer_question_per_job_needs_a_job_url(made):
    runtime, _, server = made
    for args in ({"per_job": True}, {"per_job": True, "job_url": "  "}):
        assert call(server, "answer_question", question=COVER, answer="Acme builds X.", **args) == {
            "error": "job_url is required when per_job is true"}
    result = call(server, "answer_question", question=COVER, answer="Acme builds X.", per_job=True, job_url="nope")
    assert result["error"].startswith("job_url is not a job URL")
    assert runtime.answers.read_text(encoding="utf-8") == ""


ACME = "https://boards.greenhouse.io/acme/jobs/123"
BETA = "https://jobs.lever.co/beta/9"


def _claims(runtime, url):
    return [(e["question"], e["answer"]) for e in runtime.per_job.for_job(url)]


def test_answer_question_per_job_is_recorded_for_that_job_only(made):
    runtime, _, server = made
    runtime.answers.write_text("# asked\nQ: %s\nA:\n" % COVER, encoding="utf-8")
    before = runtime.answers.read_text(encoding="utf-8")
    result = call(server, "answer_question", question=COVER, answer="Acme builds X.", per_job=True,
                  job_url=ACME + "?gh_src=abc")
    assert result == {"saved": True, "jobs_now_ready": 0, "previous_answer": None, "per_job_for": ACME}
    assert _claims(runtime, ACME) == [(COVER, "Acme builds X.")]
    # answers.txt never holds it between runs, so no other job can be sent it.
    assert runtime.answers.read_text(encoding="utf-8") == before
    book = AnswerBook(str(runtime.answers))
    assert book.answer_for(COVER) is None
    assert all(answer != "Acme builds X." for _, answer in book.source_entries)
    assert not list(runtime.per_job.path.parent.glob("morrow-mcp-scratch-*"))  # the scratch copy is gone


def test_a_per_job_answer_is_not_found_by_a_reworded_question(made):
    runtime, _, server = made
    call(server, "answer_question", question=PYTHON, answer="5", per_job=True, job_url=ACME)
    assert AnswerBook(str(runtime.answers)).answer_for("Years of experience in Python?") is None
    call(server, "answer_question", question=PYTHON, answer="5")  # saved as an ordinary answer, it is
    assert AnswerBook(str(runtime.answers)).answer_for("Years of experience in Python?") == "5"


def test_two_jobs_can_each_hold_their_own_per_job_answer(made):
    runtime, _, server = made
    first = call(server, "answer_question", question=COVER, answer="Acme builds X.", per_job=True, job_url=ACME)
    other = call(server, "answer_question", question=COVER, answer="Beta does Y.", per_job=True, job_url=BETA)
    assert first["saved"] is True and other == {"saved": True, "jobs_now_ready": 0, "previous_answer": None,
                                                "per_job_for": BETA}
    assert _claims(runtime, ACME) == [(COVER, "Acme builds X.")]
    assert _claims(runtime, BETA) == [(COVER, "Beta does Y.")]
    again = call(server, "answer_question", question=COVER, answer="Acme builds Z.", per_job=True, job_url=ACME)
    assert again["previous_answer"] == "Acme builds X."  # that job's earlier per-job answer
    assert _claims(runtime, ACME) == [(COVER, "Acme builds Z.")]


def test_a_per_job_previous_answer_is_the_ordinary_one_when_the_job_had_none(made):
    runtime, _, server = made
    runtime.answers.write_text("Q: %s\nA: I like the product.\n" % COVER, encoding="utf-8")
    result = call(server, "answer_question", question=COVER, answer="Acme builds X.", per_job=True, job_url=ACME)
    assert result["previous_answer"] == "I like the product."
    assert AnswerBook(str(runtime.answers)).answer_for(COVER) == "I like the product."  # left as it was


def test_an_ordinary_save_keeps_other_jobs_per_job_answers(made):
    runtime, _, server = made
    call(server, "answer_question", question=COVER, answer="Acme builds X.", per_job=True, job_url=ACME)
    assert call(server, "answer_question", question=COVER, answer="I like the product.")["saved"] is True
    assert _claims(runtime, ACME) == [(COVER, "Acme builds X.")]
    assert AnswerBook(str(runtime.answers)).answer_for(COVER) == "I like the product."


def test_a_per_job_answer_readies_only_its_own_job(made):
    runtime, _, server = made
    job_a = {"url": ACME, "title": "Backend Engineer", "company": "Acme", "site": "greenhouse"}
    job_b = {"url": BETA, "title": "SDE 2", "company": "Beta", "site": "lever"}
    for job in (job_a, job_b):
        runtime.parked.add(job, [{"question": COVER, "reason": "no fact", "options": None}])
    result = call(server, "answer_question", question=COVER, answer="Acme builds X.", per_job=True, job_url=ACME)
    assert result["jobs_now_ready"] == 1
    pending = call(server, "pending_questions")
    assert pending["questions"] == [{"question": COVER, "options": None, "reason": "no fact", "jobs": [job_b]}]
    assert pending["answered_waiting_retry"] == [{"question": COVER, "options": None, "reason": "no fact",
                                                  "jobs": [job_a]}]


def _inject_as_a_run_does(runtime, question, answer, job_url):
    inject_answer(runtime.answers, question, answer, lambda undo: runtime.injections.add(
        dict(undo, path=str(runtime.answers), question=question, injected=answer, job_url=job_url)))


def test_an_answer_injected_for_one_jobs_run_readies_no_other_job(made):
    """While job A's run has its answer in answers.txt (or a failed restore left it there), the tools
    read the bank as it is without it."""
    runtime, _, server = made
    job_a = {"url": ACME, "title": "Backend Engineer", "company": "Acme", "site": "greenhouse"}
    job_b = {"url": BETA, "title": "SDE 2", "company": "Beta", "site": "lever"}
    for job in (job_a, job_b):
        runtime.parked.add(job, [{"question": COVER, "reason": "no fact", "options": None}])
    runtime.parked.add(job_b, [{"question": RELOCATE, "reason": "no fact", "options": None}])
    call(server, "answer_question", question=COVER, answer="Acme builds X.", per_job=True, job_url=ACME)
    _inject_as_a_run_does(runtime, COVER, "Acme builds X.", ACME)
    assert AnswerBook(str(runtime.answers)).answer_for(COVER) == "Acme builds X."
    pending = call(server, "pending_questions")
    assert [(q["question"], q["jobs"]) for q in pending["questions"]] == [(COVER, [job_b]), (RELOCATE, [job_b])]
    assert [(q["question"], q["jobs"]) for q in pending["answered_waiting_retry"]] == [(COVER, [job_a])]
    assert call(server, "answer_question", question=RELOCATE, answer="Yes")["jobs_now_ready"] == 1
    other = call(server, "answer_question", question=COVER, answer="Beta does Y.", per_job=True, job_url=BETA)
    assert other["previous_answer"] is None  # never A's draft
    assert other["jobs_now_ready"] == 2  # B by its own answer
    ordinary = call(server, "answer_question", question=COVER, answer="I like the product.")
    assert ordinary["previous_answer"] is None  # the bank's answer it stands in for, not A's draft


def test_previous_answer_under_an_injection_is_the_banks_own(made):
    runtime, _, server = made
    runtime.answers.write_text("Q: %s\nA: I like the product.\n" % COVER, encoding="utf-8")
    _inject_as_a_run_does(runtime, COVER, "Acme builds X.", ACME)
    other = call(server, "answer_question", question=COVER, answer="Beta does Y.", per_job=True, job_url=BETA)
    assert other["previous_answer"] == "I like the product."
    ordinary = call(server, "answer_question", question=COVER, answer="Mine.")
    assert ordinary["previous_answer"] == "I like the product."


def test_a_per_job_answer_that_cannot_be_saved_is_not_recorded(made, monkeypatch):
    runtime, _, server = made

    def refuse(book, question, answer, today):
        raise RuntimeError("Could not save the answer for: %s" % question)

    monkeypatch.setattr(server_module, "approve_answer", refuse)
    result = call(server, "answer_question", question=COVER, answer="Acme builds X.", per_job=True, job_url=ACME)
    assert result["error"].startswith("could not save the answer: Could not save the answer for")
    assert runtime.per_job.for_job(ACME) == []
    assert runtime.answers.read_text(encoding="utf-8") == ""


def test_per_job_guidance_everywhere(made):
    _, _, server = made
    tool = next(t for t in asyncio.run(server.list_tools()) if t.name == "answer_question")
    for text in (HOW_TO_ANSWER, tool.description, server.instructions):
        assert "per_job=True" in text
    assert "only on that job's own runs" in HOW_TO_ANSWER and "only on that job's own runs" in tool.description
    assert "right after saving" not in HOW_TO_ANSWER and "Live-apply that job" not in tool.description
    assert "previous_answer" in tool.description


def test_instructions_ask_to_show_saved_answers_before_a_live_run(made):
    _, _, server = made
    text = server.instructions
    assert 'Before any live apply or retry_pending(mode="live"), list in chat the answers saved this session' in text
    assert "whether it came from facts_file or was drafted" in text


@pytest.mark.parametrize("question, answer", [("", "Yes"), ("   ", "Yes"), (RELOCATE, ""), (RELOCATE, " \n ")])
def test_answer_question_rejects_empty(made, question, answer):
    runtime, _, server = made
    result = call(server, "answer_question", question=question, answer=answer)
    assert result == {"error": "question and answer must not be empty"}
    assert runtime.answers.read_text(encoding="utf-8") == ""
    assert runtime.engine is None


def test_answer_question_returns_while_answer_file_is_locked(made, tmp_path):
    runtime, queue, _ = made
    server = build_server(queue, runtime, wait_s=0.3)
    with locked_file(runtime.answers):
        started = time.monotonic()
        result = call(server, "answer_question", question=RELOCATE, answer="Yes")
        assert time.monotonic() - started < 2
    assert result == {"error": server_module.SAVE_SLOW}
    end = time.time() + 5  # the save finishes once the file is free
    while "A: Yes" not in runtime.answers.read_text(encoding="utf-8") and time.time() < end:
        time.sleep(0.01)
    assert AnswerBook(str(runtime.answers)).answer_for(RELOCATE) == "Yes"


def test_pending_questions_shape(made):
    runtime, _, server = made
    job = {"url": "https://a/1", "title": "Backend Engineer", "company": "Acme", "site": "instahyre"}
    runtime.parked.add(job, [{"question": "Notice period?", "reason": "no fact", "options": ["Immediate", "30 days"]}])
    result = call(server, "pending_questions")
    assert result["facts_file"] == FACTS_FILE == (os.environ.get("MORROW_FACTS_FILE") or None)
    assert result["how_to_answer"] == HOW_TO_ANSWER
    assert result["questions"] == [{"question": "Notice period?", "options": ["Immediate", "30 days"],
                                    "reason": "no fact", "jobs": [job]}]
    assert result["answered_waiting_retry"] == []


def test_pending_questions_leaves_out_answered_questions(made):
    runtime, _, server = made
    job = {"url": "https://a/1", "title": "Backend Engineer", "company": "Acme", "site": "instahyre"}
    runtime.parked.add(job, [{"question": RELOCATE, "reason": "no fact", "options": None},
                             {"question": PYTHON, "reason": "no fact", "options": None}])
    call(server, "answer_question", question=RELOCATE, answer="Yes")
    result = call(server, "pending_questions")
    assert [q["question"] for q in result["questions"]] == [PYTHON]
    assert result["answered_waiting_retry"] == [{"question": RELOCATE, "options": None, "reason": "no fact",
                                                 "jobs": [job]}]


def test_pending_questions_empty(made):
    _, _, server = made
    assert call(server, "pending_questions")["questions"] == []


def test_how_to_answer_guidance_everywhere(made):
    _, _, server = made
    for phrase in ("answer_question", "facts_file", "option", "Ask the user only when", "Why do you want to join",
                   "shown to the user before saving"):
        assert phrase in HOW_TO_ANSWER, phrase
    tool = next(t for t in asyncio.run(server.list_tools()) if t.name == "pending_questions")
    assert HOW_TO_ANSWER in tool.description
    assert HOW_TO_ANSWER in server.instructions
    assert (FACTS_FILE or "MORROW_FACTS_FILE") in server.instructions


def test_instructions_state_the_rules(made):
    _, _, server = made
    text = server.instructions
    for phrase in ('"preview"', 'mode="live"', "only when the user", "apply_batch", "per-company cap",
                   "job_status", "batch_status", '"applied"', '"likely_applied"'):
        assert phrase in text, phrase


def test_apply_passes_company_and_title(made):
    runtime, queue, server = made
    wait_done(queue, call(server, "apply", url=URL, mode="live", company="Acme", title="SDE")["job_id"])
    wait_done(queue, call(server, "apply", url="https://a/2")["job_id"])
    assert runtime.names == [("Acme", "SDE"), ("", "")]


def test_instructions_say_the_cap_holds_for_every_live_apply(made):
    _, _, server = made
    text = server.instructions
    assert "the per-company cap applies to every live apply whenever the company is known" in text
    assert "pass company" in text
    assert "only inside a batch: the per-company cap" not in text


def test_instructions_forbid_retrying_an_unconfirmed_submit(made):
    _, _, server = made
    text = server.instructions
    assert '"Submit was clicked" or "mid-apply" must not be retried' in text
    assert "The user checks the site" in text


def test_apply_batch_passes_items_and_reports_skipped_duplicates(made):
    runtime, queue, server = made
    runtime.block = threading.Event()
    first = call(server, "apply", url=URL)["job_id"]
    items = [URL, {"url": "https://a/2", "company": "Acme", "title": "SDE"}]
    result = call(server, "apply_batch", urls=items, max=5)
    assert result["skipped_duplicates"] == [{"url": URL, "id": first}]
    assert queue.status(result["batch_id"])["total"] == 1
    runtime.block.set()
    done = wait_done(queue, result["batch_id"])
    assert [r["url"] for r in done["results"]] == ["https://a/2"]


def test_apply_batch_max_is_clamped_by_the_queue(made):
    runtime, queue, server = made
    result = call(server, "apply_batch", urls=["https://a/%d" % n for n in range(3)], max=0)
    done = wait_done(queue, result["batch_id"])
    assert [r["status"] for r in done["results"]] == ["preview_ok", "not_run", "not_run"]


def test_apply_batch_needs_urls(made):
    _, queue, server = made
    assert call(server, "apply_batch", urls=[]) == {"error": "urls must not be empty"}
    assert queue.active() == {"running": [], "queued": []}


def test_apply_needs_url(made):
    _, queue, server = made
    assert call(server, "apply", url="  ") == {"error": "url must not be empty"}
    assert queue.active() == {"running": [], "queued": []}


def test_status_tools_pass_through(made):
    runtime, queue, server = made
    job = call(server, "apply", url=URL, resume_path="/tmp/cv.pdf")["job_id"]
    wait_done(queue, job)
    assert call(server, "job_status", job_id=job) == queue.status(job)
    assert runtime.calls == [(URL, "preview", "/tmp/cv.pdf")]
    batch = call(server, "apply_batch", urls=["https://a/1"])["batch_id"]
    wait_done(queue, batch)
    assert call(server, "batch_status", batch_id=batch) == queue.status(batch)
    assert call(server, "job_status", job_id="j-404") == {"id": "j-404", "state": "unknown"}


def test_retry_pending_live_when_asked(made):
    runtime, queue, server = made
    batch = call(server, "retry_pending", mode="live")["batch_id"]
    wait_done(queue, batch)
    assert queue._records[batch]["mode"] == "live"


def test_open_login_runs_open_page_on_the_worker(made):
    runtime, queue, server = made
    job = call(server, "open_login", site="instahyre")["job_id"]
    assert wait_done(queue, job)["result"]["opened_lanes"] == ["instahyre"]
    assert runtime.opened == ["instahyre"]


def test_session_status_shape(made, monkeypatch):
    runtime, queue, server = made
    runtime.busy = {"hirist": True}
    seen = []

    def build_client(settings):
        seen.append(settings)
        return SimpleNamespace(available=lambda: True)

    monkeypatch.setattr(llm, "build_client", build_client)
    status = call(server, "session_status")
    assert status["lanes"] == {lane: {"busy": lane == "hirist"} for lane in BOARD_LANES}
    assert status["llm_backend"] == "none" and status["llm_available"] is True
    assert status["answer_mode"] == "propose" and status["external_apply"] is False
    assert status["queue"] == {"running": [], "queued": []}
    assert seen == [runtime._settings]
    assert "settings_note" not in status


def test_session_status_reports_a_failed_lane_check(made, monkeypatch):
    runtime, _, server = made

    def lane_busy_readonly(lane):
        if lane == "wellfound":
            raise OSError("no profile folder")
        return False

    monkeypatch.setattr(runtime, "lane_busy_readonly", lane_busy_readonly)
    status = call(server, "session_status")
    assert status["lanes"]["wellfound"] == {"busy": None, "note": "check failed: no profile folder"}
    assert status["lanes"]["hirist"] == {"busy": False}


def test_session_status_real_llm_backend_none(made):
    _, _, server = made
    assert call(server, "session_status")["llm_available"] is False


@pytest.mark.parametrize("limit, used", [(50, 50), (0, 1), (-3, 1), (1, 1), (500, 500), (10000, 500)])
def test_applied_history_clamps_limit_and_is_json_safe(made, limit, used):
    runtime, _, server = made
    result = call(server, "applied_history", limit=limit)
    assert runtime.ledger.limits == [used]
    assert result == {"applications": [{"job_id": "instahyre-123456", "status": "applied_platform",
                                        "at": "2026-12-11 09:30:00", "detail": "Instahyre shows Applied"}]}


def test_applied_history_default_limit(made):
    runtime, _, server = made
    call(server, "applied_history")
    assert runtime.ledger.limits == [50]


def test_server_construction_does_not_load_morrow(tmp_path):
    runtime = FakeRuntime(tmp_path)
    runtime.block = threading.Event()  # any slow call would hang here
    try:
        started = time.monotonic()
        build_server(JobQueue(runtime), runtime)
        assert time.monotonic() - started < 1
        assert runtime.engine is None
    finally:
        runtime.block.set()


@pytest.mark.parametrize("item", [{"url": "https://a/9", "company": 5}, {"url": "https://a/9", "title": ["x"]},
                                  {"company": "Acme"}, 7])
def test_apply_batch_rejects_mistyped_items_before_queueing(made, item):
    runtime, queue, server = made
    with pytest.raises(Exception):
        call(server, "apply_batch", urls=[item])
    assert queue.active() == {"running": [], "queued": []}
    job = queue.submit("https://a/9", "preview", None)  # the URL was not left reserved
    assert job == "j-1"
    wait_done(queue, job)


def test_apply_batch_item_schema(made):
    _, _, server = made
    tool = next(t for t in asyncio.run(server.list_tools()) if t.name == "apply_batch")
    shapes = tool.inputSchema["properties"]["urls"]["items"]["anyOf"]
    assert {"type": "string"} in shapes
    item = next(s for s in shapes if s.get("$ref") or s.get("type") == "object")
    assert item
