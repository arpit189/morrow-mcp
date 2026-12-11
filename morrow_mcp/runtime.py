"""Run one Morrow apply in the right Chrome profile ("lane"), with busy detection."""
import contextlib
import dataclasses
import fcntl
import hashlib
import logging
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional, Protocol

import morrow_mcp  # noqa: F401  (puts Morrow on sys.path)
from common import browser_lanes, config
from common.answers import AnswerEngine, _question_key
from common.browser import profile_dir_for, safe_get
from common.models import ApplyResult, ApplyStatus, JobPosting
from selenium.common.exceptions import NoSuchElementException, WebDriverException
from selenium.webdriver.common.by import By
from sites_bot import platforms

from morrow_mcp import patches
from morrow_mcp.questions import (SCRATCH_PREFIX, Injections, ParkedStore, PerJobAnswers, inject_answer,
                                  install_capture, restore_answer, same_injection)
from morrow_mcp.routing import detect
from morrow_mcp.statuses import to_result

logger = logging.getLogger(__name__)

IN_USE_ELSEWHERE = "in use by another app"
# Every detail below contains "Submit was clicked", so Morrow's ledger.sent_unconfirmed() holds the job.
WRITE_AHEAD = "Submit was clicked? live run did not finish; check the site before retrying"
MID_APPLY_GONE = ("browser closed mid-apply, so whether Submit was clicked is unknown; "
                  "check the site before retrying")
MID_APPLY_KEPT = ("the browser stopped answering mid-apply, so whether Submit was clicked is unknown; its window "
                  "is left open to show what happened; check the site before retrying")
LEFT_IN = ("The answer written for this job to %s could not be taken out of answers.txt again (see the "
           "log), so no job runs until it is.")
SCRATCH_STALE_S = 600  # a scratch copy lives for milliseconds; one this old was left by a crash
NOT_PUT_BACK = ("answers.txt still holds an answer written for %s that could not be put back (see the log); "
                "no job runs until it is, so no other company is sent it")
# A live run that ends in one of these settles the job: its parked questions are cleared.
SETTLED = ("applied", "likely_applied", "already_applied", "skipped")
_YC = "https://www.workatastartup.com/"
_GMAIL = "https://mail.google.com/"


class MorrowAdapter(Protocol):
    """The browser-facing part of Morrow, so tests can run without Chrome.

    before_apply(job), when given, is called once the job page is open and checked, right before
    Morrow's own apply function runs; it may raise to stop the run there."""

    def create_driver(self, settings) -> Any: ...

    def apply_board(self, driver, board_name, job, profile, engine, settings, resume_pdf, dry_run,
                    before_apply=None): ...

    def apply_company(self, driver, job, profile, engine, settings, resume_pdf, dry_run, before_apply=None): ...


class RealMorrow:
    """MorrowAdapter over the real Morrow; heavy work is imported only when first used."""

    def create_driver(self, settings):
        from common import browser
        return browser.create_driver(settings)

    def apply_board(self, driver, board_name, job, profile, engine, settings, resume_pdf, dry_run,
                    before_apply=None):
        from sites_bot import platforms as boards
        stop = open_and_check(driver, job, profile, (boards.PAGE_WAIT_S, boards.PAGE_WAIT_S + 1.0))
        if stop is not None:
            status, detail = stop
            return ApplyResult(job_id=job.job_id, url=job.url, status=status, detail=detail[:500],
                               quota_consumed=False)
        if before_apply is not None:
            boards._names_from_page(driver, boards.BOARDS[board_name], job)  # Morrow's title/company reader
            before_apply(job)
        return boards.apply_to(driver, boards.BOARDS[board_name], job, profile, engine, settings, resume_pdf, dry_run)

    def apply_company(self, driver, job, profile, engine, settings, resume_pdf, dry_run, before_apply=None):
        from sites_bot import external
        engine.set_job_context(job)
        stop = open_and_check(driver, job, profile, (1.5, 3.0))
        if stop is not None:
            status, detail = stop
            return external.ExternalResult(status=status, url=job.url, detail=detail)
        if before_apply is not None:
            before_apply(job)
        return external.apply_here(driver, job, profile, engine, settings, resume_pdf, dry_run)


def protected_on_page(driver, profile, job) -> str:
    """The protected company (current employer, never_apply_to) the job or the open page names, else ''.

    Morrow checks only the job it is handed, before the page loads, and this server hands it a bare
    URL. So the page's URL, <title> and visible text are checked here as well. Browser errors propagate.
    """
    from common import guardrails
    url = driver.current_url or ""
    title = driver.title or ""
    try:
        body = driver.find_element(By.TAG_NAME, "body").text or ""
    except NoSuchElementException:
        body = ""
    return (guardrails.guard_job(profile, job)
            or guardrails.own_company(profile, url=url, text="%s\n%s" % (title, body)))


def open_and_check(driver, job, profile, pause) -> Optional[tuple]:
    """Open the job page and refuse a protected employer: (status, detail) to stop with, or None to go on.

    Runs before any Morrow apply call, in preview and live alike. A page that cannot be read is not
    applied to, since the employer could not be checked.
    """
    from common import browser, guardrails
    if not browser.safe_get(driver, job.url):
        return ApplyStatus.ERROR, "could not open the page"
    browser.human_pause(*pause)
    try:
        own = protected_on_page(driver, profile, job)
    except WebDriverException as exc:
        return ApplyStatus.ERROR, "could not read the page to check the employer: %s" % _reason(exc)
    if own:
        job.company = job.company or own
        logger.warning("refusing %s: the page names %s, a company never applied to", job.url, own)
        return ApplyStatus.OWN_COMPANY, "%s (named on the job page)" % guardrails.refusal(own)
    return None


def profile_in_use(chrome_dir: Path) -> bool:
    """A live Chrome holds this profile: SingletonLock links to "<host>-<pid>" and that pid runs."""
    try:
        target = os.readlink(Path(chrome_dir) / "SingletonLock")
        pid = int(target.rsplit("-", 1)[1])
    except (OSError, ValueError, IndexError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # the process exists, it is just not ours
    return True


class ProcessLock:
    """One process at a time drives Chrome: an exclusive, non-blocking flock on a file."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._fd = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> bool:
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None


class _Refused(Exception):
    """A run that stops before any browser opens, with the status to report."""

    def __init__(self, status: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _plain(status: str, url: str, detail: str, site: str = "") -> dict:
    return {"status": status, "site": site, "url": url, "title": "", "company": "", "detail": detail,
            "filled": [], "missing": [], "parked_questions": []}


def _reason(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__


def _unique(questions: list) -> list:
    seen, kept = set(), []
    for item in questions:
        key = _question_key(item["question"])
        if key not in seen:
            seen.add(key)
            kept.append(item)
    return kept


class Runtime:
    """Settings, lanes and drivers for one server; run_one runs on a single worker thread."""

    def __init__(self, root: Path, adapter: MorrowAdapter):
        self.root = Path(root)
        self.adapter = adapter
        self.user = self.root / "user"
        self.lock = ProcessLock(self.user / "mcp" / "morrow-mcp.lock")
        self.parked = ParkedStore(self.user / "mcp" / "parked.json")
        self.per_job = PerJobAnswers(self.user / "mcp" / "per_job.json")
        self.injections = Injections(self.user / "mcp" / "injected.json")
        self._init = threading.RLock()
        self._settings = None
        self._lanes = {}
        self._drivers = {}
        self._running = None
        self.ledger = self.profile = self.engine = self._capture = None

    # -- set-up, all lazy so the server starts fast --------------------------

    @property
    def settings(self):
        with self._init:
            if self._settings is None:
                self._settings = config.load_settings(str(self.root / ".env"))
            return self._settings

    def _morrow(self) -> None:
        with self._init:
            if self.engine is not None:
                return
            from common import ledger as ledger_module, llm, profile as profile_module
            patches.apply()  # before the engine answers anything
            settings = self.settings
            profile = profile_module.load_profile(settings)
            ledger = ledger_module.open_ledger(settings)
            engine = AnswerEngine(ledger, llm.build_client(settings), profile, settings)
            self._capture = install_capture(engine.book)
            self.ledger, self.profile, self.engine = ledger, profile, engine

    def ensure_loaded(self) -> None:
        """Load Morrow (profile, ledger, answer engine) now; a no-op once loaded. Also puts back any
        per-job answer a run left in answers.txt (a process that died mid-run), when no run is on."""
        self._morrow()
        self._undo_when_idle()
        self._sweep_scratch()

    def _sweep_scratch(self) -> None:
        """Remove scratch copies of answers.txt a hard crash left in user/mcp: only folders with
        morrow-mcp's scratch prefix, and only stale ones (another thread may be using a fresh one).
        Never raises."""
        try:
            folder = self.user / "mcp"
            if not folder.is_dir():
                return
            cutoff = time.time() - SCRATCH_STALE_S
            for path in folder.glob(SCRATCH_PREFIX + "*"):
                if path.is_dir() and not path.is_symlink() and path.stat().st_mtime < cutoff:
                    shutil.rmtree(path, ignore_errors=True)
        except Exception:
            logger.exception("could not remove the stale scratch folders in %s", self.user / "mcp")

    # -- per-job answers: in answers.txt only while their own job runs -------
    # Morrow's own bots and dashboard share answers.txt but do not take morrow-mcp's Chrome lock, so do
    # not run them while morrow-mcp is applying: they could read a job's answer while it is in place.

    def _undo_when_idle(self) -> None:
        """Undo leftover injections, but only while no run holds the Chrome lock (in this process or
        another): a running job's own answers are put back by that run. Never raises."""
        try:
            if not self.injections.all():
                return
            probe = ProcessLock(self.lock.path)  # its own descriptor, so it fails while a run holds the lock
            if not probe.acquire():
                return
            try:
                self._undo_injections()
            finally:
                probe.release()
        except Exception:
            logger.exception("could not put back the per-job answers left in answers.txt")

    def _undo_injections(self) -> list:
        """Put back every recorded injection; the records that could not be, for now."""
        return [record for record in self.injections.all() if not self._put_back(record)]

    def _put_back(self, record: dict) -> bool:
        """Put back what answers.txt held before the injection, if it still holds the injected answer
        (one changed since is the person's own and is kept). True once the record is dealt with; False,
        logged, when it could not be done now (it stays recorded, and no job runs until it is)."""
        try:
            if restore_answer(record["path"], record["question"], record["injected"], record["previous"],
                              record.get("previous_lines"), record.get("appended", False)):
                logger.info("put back the answer to %r after a run of %s", record["question"], record["job_url"])
            else:
                logger.info("kept the answer to %r: it changed during the run of %s", record["question"],
                            record["job_url"])
            self.injections.discard(record)
            return True
        except Exception:
            logger.exception("could not put back the answer to %r after a run of %s", record["question"],
                             record["job_url"])
            return False

    def _inject(self, url: str) -> list:
        """Put the job's own per-job answers in answers.txt for its run; the records of what was put in.
        Call with the Chrome lock held, so no other run (here or in another process) sees them. Refuses
        while an earlier injection is still in the file."""
        outstanding = self._undo_injections()
        if outstanding:
            raise _Refused("error", NOT_PUT_BACK % outstanding[0]["job_url"])
        claims = self.per_job.for_job(url)
        injected = []
        path = str(self.engine.book.path)
        try:
            for claim in claims:
                def record_first(undo, claim=claim):
                    record = dict(undo, path=path, question=claim["question"],
                                  injected=" ".join(claim["answer"].split()), job_url=url)
                    self.injections.add(record)
                    injected.append(record)

                inject_answer(path, claim["question"], claim["answer"], record_first)
        except Exception as exc:
            logger.exception("could not put in the per-job answers of %s", url)
            self._put_all_back(injected)
            raise _Refused("error", "could not put in the answers written for this job (%s); nothing was sent"
                           % _reason(exc))
        return injected

    def _put_all_back(self, records: list) -> None:
        for record in reversed(records):
            self._put_back(record)

    def _drop_per_job(self, url: str, used: list, settled: bool) -> None:
        """After a job's live run: drop the per-job answers that run used, whatever it ended in, and,
        when it settled the job, all of the job's others. One never put in (the run stopped before the
        form, e.g. busy) is kept for the next run. A live run refused by the per-company cap ("skipped")
        settles the job, so it drops that job's per-job answers too, though none was used."""
        try:
            for record in used:
                self.per_job.drop(url, record["question"], answer=record["injected"])
            if settled:
                for item in self.per_job.for_job(url):
                    self.per_job.drop(url, item["question"])
        except Exception:
            logger.exception("could not drop the per-job answers of %s", url)

    def _lane_settings(self, lane: str):
        with self._init:
            if lane not in self._lanes:
                self._lanes[lane] = browser_lanes.own_profile(self.settings, lane)
            return self._lanes[lane]

    def _chrome_dir(self, lane: str) -> Optional[Path]:
        folder = profile_dir_for(self._lane_settings(lane), "chrome")
        return Path(folder) if folder else None

    def lane_busy(self, lane: str) -> bool:
        """A job of ours is running in the lane, or another Chrome holds its profile."""
        if self._running == lane:
            return True
        if lane in self._drivers:
            return False
        chrome = self._chrome_dir(lane)
        return chrome is not None and profile_in_use(chrome)

    def lane_chrome_dir_readonly(self, lane: str) -> Optional[Path]:
        """The folder _chrome_dir(lane) gives once the lane is prepared, worked out without preparing,
        creating or copying anything. Takes _init only if the settings were never read."""
        settings = self._lanes.get(lane)
        if settings is None:
            settings = self._settings if self._settings is not None else self.settings
            base = (settings.browser_profile_dir or "").strip()
            # As browser_lanes.own_profile decides, minus prepare(): no base, or a base that already
            # is this lane, keeps the settings; a folder it would refuse falls back to the main profile.
            if base and Path(base).name != lane:
                try:
                    folder = browser_lanes.profile_dir(lane, base)
                except (OSError, ValueError):
                    folder = None
                if folder is not None:
                    settings = dataclasses.replace(settings, browser_profile_dir=str(folder))
        chrome = profile_dir_for(settings, "chrome")
        return Path(chrome) if chrome else None

    def lane_busy_readonly(self, lane: str) -> bool:
        """lane_busy for status checks: never prepares the lane's profile (that may copy the whole main
        Chrome profile under _init), so it never blocks the worker or changes anything on disk."""
        if self._running == lane:
            return True
        if lane in self._drivers:
            return False
        chrome = self.lane_chrome_dir_readonly(lane)
        return chrome is not None and profile_in_use(chrome)

    # -- drivers -------------------------------------------------------------

    def _alive(self, driver) -> bool:
        try:
            return platforms.browser_alive(driver)
        except platforms.BROWSER_GONE:
            return False

    def _drop(self, lane: str) -> None:
        driver = self._drivers.pop(lane, None)
        if driver is None:
            return
        try:
            driver.quit()
        except Exception as exc:  # a dead browser may fail to quit in many ways
            logger.debug("quitting the %s browser: %s", lane, exc)

    def _driver(self, lane: str, settings):
        """The lane's open driver, or a new one; _Refused('busy') when another Chrome holds the profile."""
        driver = self._drivers.get(lane)
        if driver is not None and self._alive(driver):
            return driver
        self._drop(lane)
        chrome = self._chrome_dir(lane)
        if chrome is not None and profile_in_use(chrome):
            raise _Refused("busy", "the %s Chrome profile is %s (a Chrome window is open on it)"
                           % (lane, IN_USE_ELSEWHERE))
        with contextlib.redirect_stdout(sys.stderr):
            driver = self.adapter.create_driver(settings)
        self._drivers[lane] = driver
        return driver

    # -- one apply -----------------------------------------------------------

    def _resume(self, resume_path: Optional[str]) -> str:
        if resume_path is None:
            return self.settings.resume_path
        source = Path(resume_path).expanduser()
        if not source.is_file():
            raise _Refused("error", "resume not found: %s" % resume_path)
        if source.suffix.lower() != ".pdf":
            raise _Refused("error", "resume must be a .pdf file: %s" % resume_path)
        folder = (self.user / "resume").resolve()
        source = source.resolve()
        if source.is_relative_to(folder):
            return str(source)
        folder.mkdir(parents=True, exist_ok=True)
        copy = folder / source.name
        shutil.copy2(source, copy)
        logger.info("copied the resume %s to %s", source, copy)
        return str(copy)

    def _resume_pdf(self, settings, live: bool) -> Optional[Path]:
        """The resume to attach. A configured one that cannot be built stops a live run (it would go
        out with no resume); a preview warns and goes on."""
        from common import resume as resume_module
        if not settings.resume_path:
            return None
        try:
            return resume_module.build_base_pdf(settings)
        except resume_module.ResumeError as exc:
            if live:
                raise _Refused("error", "the resume could not be prepared, so nothing was sent: %s" % exc)
            logger.warning("no resume PDF to attach (%s)", exc)
            return None

    # -- the ledger: what stops a second submit ------------------------------

    def _held(self, job_id: str, route) -> Optional[dict]:
        """The result to stop a live run with before anything opens, or None to go on."""
        if self.ledger.has_applied(job_id):
            return _plain("already_applied", route.url, "the ledger already has this job as applied", route.site)
        if job_id in self.ledger.sent_unconfirmed():
            return _plain("needs_you", route.url, "Submit may already have gone through on %s; check the site"
                          % self._last_attempt_on(job_id), route.site)
        return None

    def _last_attempt_on(self, job_id: str) -> str:
        """The date of the job's latest ledger row. Morrow's Ledger has no reader for one job's rows,
        so this reads its table directly, under its own lock."""
        try:
            with self.ledger._lock:
                row = self.ledger._connection.execute(
                    "SELECT at FROM applications WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)).fetchone()
            return str(row[0])[:10] if row and row[0] else "an earlier run"
        except Exception as exc:  # only the wording depends on it
            logger.warning("could not read when %s was last tried: %s", job_id, exc)
            return "an earlier run"

    def _check_cap(self, job) -> None:
        """Stop a live run at a company that already has max_per_company open applications (Morrow's
        own count over every bot, the last 30 days); a company not known yet is not capped."""
        from common.ledger import company_key
        limit = self.settings.max_per_company
        key = company_key(job.company)
        if limit > 0 and key and self.ledger.open_per_company().get(key, 0) >= limit:
            logger.info("skipping %s: %s already has %d open applications", job.url, job.company, limit)
            raise _Refused("skipped", "per-company cap")

    def _write_ahead(self, job) -> None:
        """Before Morrow may click Submit: a row that keeps the job held (sent_unconfirmed) if the run
        never finishes. The run's own row, written after, replaces it as the latest. If it cannot be
        written, nothing is sent."""
        try:
            self.ledger.record_attempt(ApplyResult(job_id=job.job_id, url=job.url, status=ApplyStatus.ERROR,
                                                   detail=WRITE_AHEAD, quota_consumed=False),
                                       title=job.title, company=job.company)
        except Exception as exc:
            raise _Refused("error", "could not write the ledger before submitting, so nothing was sent: %s"
                           % _reason(exc))

    def _record(self, attempt, job) -> str:
        """Record a live run's outcome; '' or, if the write failed, a note for the detail."""
        try:
            self.ledger.record_attempt(attempt, title=job.title, company=job.company)
        except Exception as exc:
            logger.exception("could not record %s in the ledger", job.url)
            return " (ledger write failed: %s)" % _reason(exc)
        return ""

    def run_one(self, url: str, mode: str, resume_path: Optional[str] = None, company: Optional[str] = None,
                title: Optional[str] = None) -> dict:
        """One apply. company and title, when known, go into the job (and the per-company cap)."""
        try:
            route = detect(url)
        except ValueError as exc:
            return _plain("error", url, str(exc))
        live = mode == "live"
        used = []
        try:
            result = self._run(route, live, resume_path, (company or "").strip(), (title or "").strip(), used)
        except _Refused as refused:
            result = _plain(refused.status, route.url, refused.detail, route.site)
        except Exception as exc:
            logger.exception("run for %s failed", route.url)
            result = _plain("error", route.url, "%s: %s" % (type(exc).__name__, exc), route.site)
        left = [record for record in used if any(same_injection(record, kept) for kept in self.injections.all())]
        if left:  # the status stands; the detail says why the next runs will be refused
            note = LEFT_IN % ", ".join(repr(record["question"]) for record in left)
            detail = (result.get("detail") or "").rstrip()
            result["detail"] = "%s; %s" % (detail, note[0].lower() + note[1:]) if detail else note
        if live:
            settled = result["status"] in SETTLED
            if settled:
                self._settle_parked(route.url)
            self._drop_per_job(route.url, used, settled)
        return result

    def _settle_parked(self, url: str) -> None:
        """A live run settled the job: its parked questions are no longer waiting on anything. Only a
        live run does this; a preview (which may never reach the form) or a failed run leaves them."""
        try:
            self.parked.clear_job(url)
        except Exception:
            logger.exception("could not clear the parked questions of %s", url)

    def _run(self, route, live: bool, resume_path: Optional[str], company: str = "", title: str = "",
             used: Optional[list] = None) -> dict:
        resume = self._resume(resume_path)
        self._morrow()
        if route.kind == "board":
            job_id = platforms.board_job_id(platforms.BOARDS[route.site], route.url)
        else:
            job_id = "manual-" + hashlib.sha1(route.url.encode("utf-8")).hexdigest()[:12]
        if live:
            held = self._held(job_id, route)
            if held is not None:
                return held
        if not self.lock.acquire():
            raise _Refused("busy", "Chrome is %s (another morrow-mcp holds %s)" % (IN_USE_ELSEWHERE, self.lock.path))
        self._running = route.lane
        try:
            if live:  # another process may have applied between the check above and the lock
                held = self._held(job_id, route)
                if held is not None:
                    return held
            job = JobPosting(job_id=job_id, url=route.url, title=title, company=company)
            if live:
                self._check_cap(job)
            settings = dataclasses.replace(self._lane_settings(route.lane), resume_path=resume)
            resume_pdf = self._resume_pdf(settings, live)
            started = []

            def before_apply(job):
                if live:
                    self._check_cap(job)  # the job page may have named the company
                    self._write_ahead(job)
                    started.append(True)

            try:
                injected = self._inject(route.url)
                if used is not None:
                    used.extend(injected)
                try:
                    raw, questions = self._apply(route, job, settings, resume_pdf, live, before_apply)
                finally:
                    self._put_all_back(injected)  # whatever happened, before the lock is let go
            except _Refused as refused:
                if started:  # MID_APPLY_GONE / MID_APPLY_KEPT: Submit may have been clicked
                    self._record(ApplyResult(job_id=job_id, url=route.url, status=ApplyStatus.ERROR,
                                             detail=refused.detail, quota_consumed=False), job)
                raise
            except Exception as exc:
                if not started:
                    raise
                logger.exception("live run for %s failed after the write-ahead row", route.url)
                detail = ("the live run failed (%s: %s), so whether Submit was clicked is unknown; "
                          "check the site before retrying" % (type(exc).__name__, _reason(exc)))[:500]
                self._record(ApplyResult(job_id=job_id, url=route.url, status=ApplyStatus.ERROR, detail=detail,
                                         quota_consumed=False), job)
                raise _Refused("error", detail)
            if live:
                attempt = raw if route.kind == "board" else raw.to_apply_result(job)
                failed = self._record(attempt, job)
                if failed:
                    raw.detail = (raw.detail or "") + failed
        finally:
            self._running = None
            self.lock.release()
        questions = _unique(questions)
        result = to_result(raw, route=route, url=route.url, title=job.title, company=job.company, parked=questions)
        if live and result["status"] in SETTLED:
            result["parked_questions"] = []  # run_one clears the job; nothing is left to ask about it
        elif questions:
            self.parked.add({"url": route.url, "title": job.title, "company": job.company, "site": route.site},
                            questions)
        return result

    def _apply(self, route, job, settings, resume_pdf, live: bool, before_apply=None):
        """The adapter call. A driver found dead beforehand is replaced (in _driver). If the browser
        goes away during the call, a preview is tried once more in a new one; a live run is not,
        because Submit may already have been clicked. A live run's window is closed only if it is
        dead: one still open shows what happened."""
        for attempt in (1, 2):
            driver = self._driver(route.lane, settings)
            self._capture.start()
            try:
                with contextlib.redirect_stdout(sys.stderr):
                    if route.kind == "board":
                        raw = self.adapter.apply_board(driver, route.site, job, self.profile, self.engine,
                                                       settings, resume_pdf, not live, before_apply=before_apply)
                    else:
                        raw = self.adapter.apply_company(driver, job, self.profile, self.engine,
                                                         settings, resume_pdf, not live, before_apply=before_apply)
            except platforms.BROWSER_GONE as exc:
                self._capture.stop()
                if live:
                    if self._alive(driver):
                        logger.warning("the %s browser failed mid-apply (%s); leaving its window open, not "
                                       "retrying a live run", route.lane, _reason(exc))
                        raise _Refused("error", MID_APPLY_KEPT)
                    self._drop(route.lane)
                    logger.warning("the %s browser closed mid-apply (%s); not retrying a live run",
                                   route.lane, _reason(exc))
                    raise _Refused("error", MID_APPLY_GONE)
                self._drop(route.lane)
                if attempt == 2:
                    raise _Refused("error", "the browser stopped answering twice: %s" % _reason(exc))
                logger.warning("the %s browser stopped answering (%s); opening a new one", route.lane, exc)
                continue
            except BaseException:
                self._capture.stop()
                raise
            return raw, self._capture.stop()
        raise AssertionError("unreachable")

    # -- sign-in pages -------------------------------------------------------

    def open_page(self, site: str) -> dict:
        """Open a sign-in page in its lane(s) and leave the windows open."""
        name = (site or "").strip()
        if name.lower() in platforms.BOARDS:
            targets = [(name.lower(), platforms.BOARDS[name.lower()].home)]
        elif name.lower() == "yc":
            targets = [("startups", _YC)]
        elif name.lower() == "gmail":
            targets = [(lane, _GMAIL) for lane in browser_lanes.BOARD_LANES]
        elif name.lower().startswith(("http://", "https://")):
            targets = [("startups", name)]
        else:
            return {"opened_lanes": [], "busy_lanes": [], "failed_lanes": {}, "error": "unknown site %r: use instahyre, cutshort, "
                    "hirist, wellfound, yc, gmail or an http(s) URL" % site}
        if not self.lock.acquire():
            return {"opened_lanes": [], "busy_lanes": [lane for lane, _ in targets], "failed_lanes": {},
                    "detail": "Chrome is %s" % IN_USE_ELSEWHERE}
        opened, busy, failed = [], [], {}
        try:
            for lane, page in targets:
                try:
                    driver = self._driver(lane, self._lane_settings(lane))
                    with contextlib.redirect_stdout(sys.stderr):
                        shown = safe_get(driver, page)
                except _Refused:
                    busy.append(lane)
                    continue
                except Exception as exc:
                    logger.exception("could not open %s in the %s lane", page, lane)
                    failed[lane] = _reason(exc)
                    continue
                if shown:
                    opened.append(lane)
                else:
                    failed[lane] = "could not open %s" % page
        finally:
            self.lock.release()
        return {"opened_lanes": opened, "busy_lanes": busy, "failed_lanes": failed}

    def close(self) -> None:
        """Quit Chrome and the ledger. First puts back any per-job answer still in answers.txt: all of
        them when this process's own run holds the Chrome lock (the process is ending; no other can be
        running), otherwise only when no run holds it."""
        try:
            if self.lock.held:
                self._undo_injections()
            else:
                self._undo_when_idle()
        except Exception:
            logger.exception("could not put back the per-job answers left in answers.txt")
        for lane in list(self._drivers):
            self._drop(lane)
        if self.ledger is not None:
            self.ledger.close()
        self.ledger = self.profile = self.engine = self._capture = None
        self.lock.release()
