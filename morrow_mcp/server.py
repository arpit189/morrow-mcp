"""The MCP tools: thin wrappers over JobQueue (applies, batches, sign-in pages) and Runtime.

Every tool answers within 5 s. Applies run on the queue's worker. The few tools that need Morrow
loaded, or a lane's settings, run that work on a short-lived helper thread and wait for it at most
`wait_s` (4 s) without blocking the event loop; past that they say Morrow is still loading.
"""
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from concurrent.futures import Future
from datetime import date
from functools import partial
from typing import Annotated, Any, Callable, NotRequired, Optional, TypedDict

import anyio
from mcp.server.fastmcp import FastMCP
from pydantic import Field

import morrow_mcp  # noqa: F401  (puts Morrow on sys.path)
from common.answers import AnswerBook
from common.browser_lanes import BOARD_LANES

from morrow_mcp.questions import SCRATCH_PREFIX, approve_answer, bank_answer, injected_value
from morrow_mcp.routing import detect

logger = logging.getLogger(__name__)

WAIT_S = 4.0
MODES = ("preview", "live")
MODE_ERROR = "mode must be 'preview' or 'live'"
LOADING = "Morrow is still loading; try again in a few seconds"
SAVE_SLOW = ("saving the answer is taking longer than expected (the answer file is busy); it will be saved "
             "when the file is free: check pending_questions in a few seconds")
STILL_LOADING = "still loading"
HISTORY_MAX = 500
FACTS_FILE = os.environ.get("MORROW_FACTS_FILE") or None  # the user's answers sheet; set in the app registration

HOW_TO_ANSWER = (
    "Answer a parked question yourself with answer_question when the answer follows directly from a fact "
    "in facts_file; when the question lists options, answer with the matching option exactly as written. "
    "Ask the user only when facts_file does not cover the question, then add their new answer to facts_file too, "
    "so the next question like it is covered. Per-job free-text questions (for example \"Why do you want to "
    "join X?\", a cover letter, \"Additional information\") are drafted from the resume and the job, and "
    "shown to the user before saving. Save any answer written for one job with per_job=True and job_url set to "
    "that job: it is kept apart and used only on that job's own runs (preview or live), never on another "
    "company's form, and that job's live run uses it up. Each job can have its own per-job answer to the "
    "same question. Once a job's questions are all answered (by ordinary answers or its own per-job ones), "
    "retry_pending re-runs it."
)

INSTRUCTIONS = """Morrow applies to jobs for the user in a real Chrome window: Instahyre, Cutshort, Hirist, \
Wellfound, YC Work at a Startup, and company career pages.

- mode is "preview" by default on every tool. A preview opens the job and checks it; nothing is sent. \
Use mode="live" only when the user says so for these jobs.
- For more than one live job, use apply_batch, not repeated apply calls: the pauses between applications \
apply only inside a batch. But the per-company cap applies to every live apply whenever the company is known \
(at most MAX_PER_COMPANY open applications per company), so pass company (and title) when you have it.
- apply, apply_batch, retry_pending and open_login return an id at once. Poll job_status(job_id) or \
batch_status(batch_id) every few seconds until state is "done".
- Only the statuses "applied" and "likely_applied" mean an application went through. "preview_ok" means \
a preview found the job and its Apply button. "needs_answers" means questions were parked: see \
pending_questions. "session_expired" means call open_login(site) and ask the user to sign in. "busy" means \
a Chrome window or another job holds that profile.
- An error that mentions "Submit was clicked" or "mid-apply" must not be retried: the application may have \
gone through. The user checks the site. A later live run of that job returns "needs_you" and sends nothing.
- Before any live apply or retry_pending(mode="live"), list in chat the answers saved this session with \
answer_question: for each, the question, the answer, and whether it came from facts_file or was drafted.
- Parked questions (facts_file is %s): %s""" % (FACTS_FILE or "not set: ask the user to set MORROW_FACTS_FILE", HOW_TO_ANSWER)

Mode = Annotated[Any, Field(description='"preview" (default: nothing is sent) or "live" (submits)',
                            json_schema_extra={"type": "string", "enum": list(MODES)})]


class BatchItem(TypedDict):
    """One batch job: its URL, and optionally the company (for the per-company cap) and title."""
    url: str
    company: NotRequired[Optional[str]]
    title: NotRequired[Optional[str]]


def _bad_mode(mode) -> bool:
    # Any, not str, in the signature: FastMCP must hand True/None/1 to this check, not coerce them.
    return not (type(mode) is str and mode in MODES)


def _reason(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__


class _Helpers:
    """Short-lived threads for calls that may block; one per key at a time (keyless: always new)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._running = {}

    def start(self, key: Optional[str], fn: Callable[[], Any]) -> Future:
        with self._lock:
            future = self._running.get(key) if key else None
            if future is not None and not future.done():
                return future
            future = Future()
            if key:
                self._running[key] = future

        def run():
            future.set_running_or_notify_cancel()
            try:
                future.set_result(fn())
            except BaseException as exc:  # handed to whoever waits
                future.set_exception(exc)

        threading.Thread(target=run, name="morrow-mcp-%s" % (key or "call"), daemon=True).start()
        return future


async def _settle(futures, deadline: float) -> bool:
    """Wait without blocking the event loop until all are done or the deadline passes."""
    while not all(future.done() for future in futures):
        if time.monotonic() >= deadline:
            return False
        await anyio.sleep(0.01)
    return True


def _json_safe(value):
    return json.loads(json.dumps(value, default=str))


def _settings_view(settings) -> dict:
    from common import llm
    return {"llm_backend": settings.llm_backend,
            "llm_available": bool(llm.build_client(settings).available()),
            "answer_mode": settings.answer_mode,
            "external_apply": bool(settings.external_apply)}


def build_server(queue, runtime, wait_s: float = WAIT_S) -> FastMCP:
    """The "morrow" FastMCP server over a JobQueue and its Runtime. Loads nothing."""
    server = FastMCP("morrow", instructions=INSTRUCTIONS)
    helpers = _Helpers()

    async def loaded(deadline: float) -> Optional[dict]:
        """None once Morrow is loaded; otherwise the error to return."""
        load = helpers.start("load", runtime.ensure_loaded)
        if not await _settle([load], deadline):
            return {"error": LOADING}
        try:
            load.result()
        except Exception as exc:
            logger.exception("loading Morrow failed")
            return {"error": "could not load Morrow: %s" % _reason(exc)}
        return None

    @server.tool()
    def apply(url: str, mode: Mode = "preview", resume_path: Optional[str] = None, company: Optional[str] = None,
              title: Optional[str] = None) -> dict[str, Any]:
        """Start one apply in the background and return its job_id at once; poll job_status.

        The board is found from the URL (Instahyre, Cutshort, Hirist, Wellfound, YC); any other URL is a
        company career page. mode="preview" (default) sends nothing; mode="live" submits, so use it only
        when the user says so, and use apply_batch for more than one live job. resume_path: an optional .pdf
        to attach instead of the default resume. company and title: pass them when known, so a live
        apply keeps to the per-company cap."""
        if _bad_mode(mode):
            return {"error": MODE_ERROR}
        if not url.strip():
            return {"error": "url must not be empty"}
        return {"job_id": queue.submit(url, mode, resume_path, company=company, title=title)}

    @server.tool()
    def job_status(job_id: str) -> dict[str, Any]:
        """State of one job ("queued", "running", "done" or "unknown") and, once done, its result.

        Only result statuses "applied" and "likely_applied" mean the application went through."""
        return queue.status(job_id)

    @server.tool()
    def apply_batch(urls: list[str | BatchItem], mode: Mode = "preview", max: int = 20,
                    resume_path: Optional[str] = None) -> dict[str, Any]:
        """Start a background batch, one job at a time with pauses; returns batch_id at once.

        urls: job URLs, or {url, company?, title?} objects (company lets live batches apply the
        per-company cap). At most `max` jobs run (1 to 50); the rest come back as not_run. URLs already
        queued or running are listed in skipped_duplicates. mode="live" submits: only when the user says so."""
        if _bad_mode(mode):
            return {"error": MODE_ERROR}
        if not urls:
            return {"error": "urls must not be empty"}
        batch_id = queue.submit_batch(urls, mode, max, resume_path)
        return {"batch_id": batch_id, "skipped_duplicates": queue.status(batch_id)["skipped_duplicates"]}

    @server.tool()
    def batch_status(batch_id: str) -> dict[str, Any]:
        """Progress of a batch: state, done/total, per-job results and skipped_duplicates."""
        return queue.status(batch_id)

    @server.tool(description="Questions Morrow could not answer and that have no answer yet, each with its "
                             "options, why it was left blank, and the jobs waiting on it; "
                             "answered_waiting_retry lists the ones answered since, whose jobs retry_pending "
                             "re-runs; plus facts_file and how_to_answer.\n\n" + HOW_TO_ANSWER)
    async def pending_questions() -> dict[str, Any]:
        deadline = time.monotonic() + wait_s
        result = {"facts_file": FACTS_FILE, "how_to_answer": HOW_TO_ANSWER}
        problem = await loaded(deadline)
        if problem is None:
            split = helpers.start(None, partial(_split_pending, runtime))
            if not await _settle([split], deadline):
                problem = {"error": LOADING}
            else:
                try:
                    waiting, answered = split.result()
                except Exception as exc:
                    logger.exception("reading the parked questions failed")
                    problem = {"error": "could not read the answers: %s" % _reason(exc)}
        if problem is not None:  # every parked question, unfiltered, rather than nothing
            waiting, answered = runtime.parked.pending(), []
            result["note"] = "%s; answered questions may still be listed" % problem["error"]
        result["questions"] = [_question_view(entry) for entry in waiting]
        result["answered_waiting_retry"] = [_question_view(entry) for entry in answered]
        return result

    @server.tool()
    async def answer_question(question: str, answer: str, per_job: bool = False,
                              job_url: Optional[str] = None) -> dict[str, Any]:
        """Save an approved answer (it replaces any earlier answer it stands in for).

        Without per_job, it goes into Morrow's answer bank and is used on every later form.
        per_job=True (job_url required): the answer was written for that one job. It is kept apart, not in
        the answer bank, and used only on that job's own runs (preview or live), never on another
        company's form; that job's live run uses it up, so later jobs ask again. Each job can have its own
        per-job answer to the same question; saving again for the same job replaces it.
        Returns jobs_now_ready (parked jobs whose every question is answered for them now; retry_pending
        re-runs them) and previous_answer: without per_job, the bank's answer it replaced; with per_job,
        that job's earlier per-job answer to the question if it had one, else the bank's current answer
        (which stays as it is for other jobs); null if neither. See pending_questions for when to ask
        the user first."""
        if not question.strip() or not answer.strip():
            return {"error": "question and answer must not be empty"}
        target = None
        if per_job is True:
            if not (job_url or "").strip():
                return {"error": "job_url is required when per_job is true"}
            try:
                target = detect(job_url).url
            except ValueError as exc:
                return {"error": "job_url is not a job URL: %s" % exc}
        deadline = time.monotonic() + wait_s
        problem = await loaded(deadline)
        if problem:
            return problem
        save = helpers.start(None, partial(_save_answer, runtime, question, answer, target))
        if not await _settle([save], deadline):
            return {"error": SAVE_SLOW}
        try:
            ready, previous = save.result()
        except Exception as exc:
            logger.exception("saving the answer failed")
            return {"error": "could not save the answer: %s" % _reason(exc)}
        result = {"saved": True, "jobs_now_ready": ready, "previous_answer": previous}
        if target:
            result["per_job_for"] = target
        return result

    @server.tool()
    def retry_pending(mode: Mode = "preview") -> dict[str, Any]:
        """Re-run, as a batch, every parked job whose questions are now all answered; returns batch_id.

        mode="preview" (default) sends nothing; mode="live" submits, only when the user says so."""
        if _bad_mode(mode):
            return {"error": MODE_ERROR}
        return {"batch_id": queue.retry_pending(mode)}

    @server.tool()
    def open_login(site: str) -> dict[str, Any]:
        """Open a sign-in page in the right Chrome profile and leave it open for the user; returns job_id.

        site: instahyre, cutshort, hirist, wellfound, yc, gmail (opens in every board profile) or an
        http(s) URL. The job's result lists opened_lanes, busy_lanes and failed_lanes."""
        return {"job_id": queue.submit_open(site)}

    @server.tool()
    async def session_status() -> dict[str, Any]:
        """Per Chrome profile (lane): busy or free; the screening-answer AI backend and whether it is
        available; answer_mode; external_apply; and what the queue is running now."""
        deadline = time.monotonic() + wait_s
        lanes = {lane: helpers.start("lane:" + lane, partial(runtime.lane_busy_readonly, lane)) for lane in BOARD_LANES}
        settings = helpers.start("settings", lambda: _settings_view(runtime.settings))
        await _settle(list(lanes.values()) + [settings], deadline)
        status = {"lanes": {lane: _lane_view(future) for lane, future in lanes.items()}}
        if not settings.done():
            status.update(dict.fromkeys(("llm_backend", "llm_available", "answer_mode", "external_apply")),
                          settings_note=STILL_LOADING)
        elif settings.exception() is not None:
            status.update(dict.fromkeys(("llm_backend", "llm_available", "answer_mode", "external_apply")),
                          settings_note="could not read the settings: %s" % _reason(settings.exception()))
        else:
            status.update(settings.result())
        status["queue"] = queue.active()
        return _json_safe(status)

    @server.tool()
    async def applied_history(limit: int = 50) -> dict[str, Any]:
        """Recent application attempts from Morrow's ledger, newest first (limit 1 to 500)."""
        count = max(1, min(HISTORY_MAX, limit))
        deadline = time.monotonic() + wait_s
        problem = await loaded(deadline)
        if problem:
            return problem
        rows = helpers.start(None, lambda: runtime.ledger.recent_applications(count))
        if not await _settle([rows], deadline):
            return {"error": LOADING}
        try:
            return {"applications": _json_safe(rows.result())}
        except Exception as exc:
            logger.exception("reading the ledger failed")
            return {"error": "could not read the ledger: %s" % _reason(exc)}

    return server


def _lane_view(future: Future) -> dict:
    if not future.done():
        return {"busy": None, "note": STILL_LOADING}
    if future.exception() is not None:
        return {"busy": None, "note": "check failed: %s" % _reason(future.exception())}
    return {"busy": bool(future.result())}


def _question_view(entry: dict) -> dict:
    return {"question": entry.get("question"), "options": entry.get("options"), "reason": entry.get("reason", ""),
            "jobs": entry.get("jobs", [])}


def _private_book(runtime) -> AnswerBook:
    shared = runtime.engine.book
    book = AnswerBook(shared.path)
    book.profile_fingerprint = shared.profile_fingerprint
    return book


def _split_pending(runtime) -> tuple:
    """Parked questions split per job by a private AnswerBook (see _save_answer for why not the
    worker's) and the per-job answers."""
    return runtime.parked.split(_private_book(runtime), runtime.per_job.all(), runtime.injections.all())


def _check_saveable(runtime, question: str, answer: str, today: str) -> None:
    """Raise unless Morrow would find this answer once it is in answers.txt: approve_answer on a
    scratch copy of the file (in user/mcp, removed after). The real file is not touched."""
    scratch_root = runtime.per_job.path.parent
    scratch_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=SCRATCH_PREFIX, dir=scratch_root) as scratch:
        copy = os.path.join(scratch, "answers.txt")
        source = runtime.engine.book.path
        if os.path.exists(source):
            shutil.copyfile(source, copy)
        book = AnswerBook(copy)
        book.profile_fingerprint = runtime.engine.book.profile_fingerprint
        approve_answer(book, question, answer, today)


def _save_answer(runtime, question: str, answer: str, per_job_url: Optional[str] = None) -> tuple:
    """Save through a private AnswerBook on the same file, never the worker's own book.

    The worker may be mid-apply on that book, and AnswerBook is not thread-safe: reload() rebuilds
    its lookup table in place, and answer_for() sets last_match, which the engine reads right after
    its own answer_for(). The file itself is safe to share: approve_answer and Morrow both write it
    under an flock and replace it atomically, and the worker's book reloads when it sees the change.

    A per-job answer goes only into per_job.json (the runtime puts it in answers.txt for its own job's
    runs alone), once a scratch copy shows Morrow would find it. An ordinary answer goes into
    answers.txt; it leaves every job's per-job answers as they are. Both read the bank past any per-job
    answer injected for a running job (or left by a failed restore), so neither the ready count nor the
    previous answer ever comes from another job's draft. Returns (jobs now ready, the previous answer)."""
    today = date.today().isoformat()
    if per_job_url:
        _check_saveable(runtime, question, answer, today)
        replaced = runtime.per_job.claim(" ".join(question.split()), " ".join(answer.split()), per_job_url, today)
        if replaced is None:  # the bank's own answer, never a running job's injected one
            replaced = bank_answer(runtime.engine.book.path, question, runtime.injections.all())
        previous = replaced
        book = _private_book(runtime)
    else:
        book = _private_book(runtime)
        previous = injected_value(question, approve_answer(book, question, answer, today), runtime.injections.all())
    return len(runtime.parked.ready(book, runtime.per_job.all(), runtime.injections.all())), previous
