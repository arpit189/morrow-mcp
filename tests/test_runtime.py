import asyncio
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import morrow_mcp
import common.profile
from common import browser_lanes
from common.browser_lanes import BOARD_LANES
from common.answers import AnswerBook
from common.ledger import Ledger
from common.models import ApplyResult, ApplyStatus, JobPosting, Profile
from selenium.common.exceptions import WebDriverException
from sites_bot import external, platforms

from morrow_mcp.questions import ParkedStore
from morrow_mcp.jobs import JobQueue
from morrow_mcp.routing import detect
from morrow_mcp.runtime import (MID_APPLY_GONE, MID_APPLY_KEPT, WRITE_AHEAD, ProcessLock, RealMorrow, Runtime,
                                profile_in_use)
from morrow_mcp.server import build_server
from morrow_mcp.statuses import to_result

BOARD_URL = "https://www.instahyre.com/job-123456-backend-engineer-at-acme-bangalore/"
COMPANY_URL = "https://boards.greenhouse.io/acme/jobs/123"

# Path settings a real ~/tools/morrow/.env (loaded when common.paths is imported) could point
# outside the temp root; cleared so every path follows MORROW_USER_DIR.
_PATH_KEYS = ("BROWSER_PROFILE_DIR", "SCREENSHOT_DIR", "RESUME_OUT_DIR", "DATA_DIR", "REPORT_DIR",
              "COURSE_DIR", "PROFILE_UPDATE_STATE_PATH", "MORROW_DATABASE_DIR")


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path / "morrow"
    user = root / "user"
    (user / "inputs").mkdir(parents=True)
    (user / "resume").mkdir()
    shutil.copy(morrow_mcp.MORROW_ROOT / "common" / "profile.example.yaml", user / "inputs" / "profile.yaml")
    (user / "resume" / "base.pdf").write_bytes(b"%PDF-1.4 base resume")
    env = {
        "MORROW_USER_DIR": str(user),
        "PROFILE_PATH": "user/inputs/profile.yaml",
        "RESUME_PATH": "user/resume/base.pdf",
        "DB_PATH": "user/db/naukri_bot.db",
        "LLM_BACKEND": "none",
    }
    (root / ".env").write_text("".join("%s=%s\n" % item for item in env.items()), encoding="utf-8")
    for key in _PATH_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # pdftotext may be missing; a resume PDF only has to have text for Morrow to take it.
    monkeypatch.setattr(common.profile, "extract_pdf_text", lambda content: "Backend engineer, Python")
    return root


class FakeDriver:
    def __init__(self, title="", body=""):
        self.alive = True
        self.visited = []
        self.quit_called = False
        self.current_url = ""
        self.title = title
        self.body = body

    @property
    def window_handles(self):
        if not self.alive:
            raise WebDriverException("chrome not reachable")
        return ["main"]

    def get(self, url):
        self.visited.append(url)
        self.current_url = url

    def find_element(self, by, value):
        assert (by, value) == ("tag name", "body")
        return SimpleNamespace(text=self.body)

    def quit(self):
        self.quit_called = True
        self.alive = False


class FakeAdapter:
    """Records every call; returns canned results; can drop the browser, ask questions or print."""

    def __init__(self, gone=0, ask=(), noise=False, explode=False, page_company=""):
        self.calls = []
        self.drivers = []
        self.gone = gone
        self.ask = list(ask)
        self.noise = noise
        self.explode = explode
        self.page_company = page_company
        self.worked = 0  # how many times Morrow's apply itself ran

    def create_driver(self, settings):
        self.calls.append(("create_driver", settings))
        driver = FakeDriver()
        self.drivers.append(driver)
        return driver

    def _work(self, driver, job, engine, before_apply):
        if self.page_company:
            job.company = self.page_company  # what Morrow reads from the job page
        if before_apply is not None:
            before_apply(job)
        self.worked += 1
        if self.explode:
            raise RuntimeError("boom")
        if self.gone:
            self.gone -= 1
            driver.alive = False
            raise WebDriverException("chrome not reachable")
        if self.noise:
            print("noise from morrow")
        for question, options in self.ask:
            engine.book.add_blank(question, "no fact for it", options)

    def apply_board(self, driver, board_name, job, profile, engine, settings, resume_pdf, dry_run,
                    before_apply=None):
        self.calls.append(("apply_board", dict(driver=driver, board_name=board_name, job=job, settings=settings,
                                               resume_pdf=resume_pdf, dry_run=dry_run)))
        self._work(driver, job, engine, before_apply)
        job.title, job.company = "Backend Engineer", job.company or "Acme"
        status = platforms.DRY_RUN if dry_run else ApplyStatus.APPLIED_PLATFORM
        return ApplyResult(job_id=job.job_id, url=job.url, status=status, detail="Instahyre shows Applied")

    def apply_company(self, driver, job, profile, engine, settings, resume_pdf, dry_run, before_apply=None):
        self.calls.append(("apply_company", dict(driver=driver, job=job, settings=settings,
                                                 resume_pdf=resume_pdf, dry_run=dry_run)))
        self._work(driver, job, engine, before_apply)
        status = external.DRY_RUN if dry_run else ApplyStatus.APPLIED_EXTERNAL
        return external.ExternalResult(status=status, url=job.url, ats="greenhouse",
                                       detail="the page says: thank you", filled=["Name"], missing=[])

    def names(self):
        return [name for name, _ in self.calls]


def ledger_rows(root):
    ledger = Ledger(str(root / "user" / "db" / "naukri_bot.db"))
    try:
        return ledger.recent_applications(50)
    finally:
        ledger.close()


def lane_chrome(root, lane):
    return root / "user" / "browser" / "lanes" / lane / "chrome"


def test_settings_stay_in_temp_root(root):
    settings = Runtime(root, FakeAdapter()).settings
    for value in (settings.db_path, settings.profile_path, settings.resume_path, settings.browser_profile_dir,
                  settings.data_dir, settings.report_dir):
        assert os.path.realpath(value).startswith(os.path.realpath(root)), value


def test_ensure_loaded_opens_ledger_and_engine_once(root):
    runtime = Runtime(root, FakeAdapter())
    assert runtime.engine is None
    runtime.ensure_loaded()
    engine = runtime.engine
    assert engine is not None and runtime.ledger is not None
    runtime.ensure_loaded()
    assert runtime.engine is engine
    runtime.close()


def test_ensure_loaded_installs_the_located_in_patch(root, monkeypatch):
    from common.answers import AnswerEngine
    method = AnswerEngine._located_in_answer
    original = getattr(method, "__wrapped__", method)
    monkeypatch.setattr(AnswerEngine, "_located_in_answer", original)
    runtime = Runtime(root, FakeAdapter())
    runtime.ensure_loaded()
    assert AnswerEngine._located_in_answer is not original
    assert AnswerEngine._located_in_answer.__wrapped__ is original
    # The root profile is the template ("Your City"), which is not India: Morrow alone would say No.
    assert runtime.engine._located_in_answer("are you currently based in india?", ["Yes", "No"]) is None
    runtime.close()


def test_preview_board_calls_apply_to_with_dry_run_true(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.run_one(BOARD_URL, "preview")
    assert adapter.names() == ["create_driver", "apply_board"]
    call = adapter.calls[1][1]
    assert call["dry_run"] is True
    assert call["board_name"] == "instahyre"
    assert call["job"].job_id == platforms.board_job_id(platforms.BOARDS["instahyre"], BOARD_URL)
    assert call["job"].url == BOARD_URL
    assert call["settings"].browser_profile_dir.endswith(os.path.join("lanes", "instahyre"))
    assert call["resume_pdf"] == (root / "user" / "resume" / "base.pdf").resolve()
    assert result["status"] == "preview_ok"
    assert (result["site"], result["url"], result["title"], result["company"]) == (
        "instahyre", BOARD_URL, "Backend Engineer", "Acme")
    runtime.close()


def test_live_company_records_attempt(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.run_one(COMPANY_URL, "live")
    call = adapter.calls[1][1]
    assert adapter.names() == ["create_driver", "apply_company"]
    assert call["dry_run"] is False
    assert call["job"].job_id.startswith("manual-") and len(call["job"].job_id) == len("manual-") + 12
    assert call["settings"].browser_profile_dir.endswith(os.path.join("lanes", "startups"))
    assert result["status"] == "applied"
    assert result["filled"] == ["Name"]
    rows = ledger_rows(root)
    assert [(r["job_id"], r["url"], r["status"]) for r in rows] == [  # newest first, over the write-ahead row
        (call["job"].job_id, COMPANY_URL, ApplyStatus.APPLIED_EXTERNAL),
        (call["job"].job_id, COMPANY_URL, ApplyStatus.ERROR)]
    runtime.close()


def test_preview_does_not_record_attempt(root):
    runtime = Runtime(root, FakeAdapter())
    assert runtime.run_one(COMPANY_URL, "preview")["status"] == "preview_ok"
    assert runtime.run_one(BOARD_URL, "preview")["status"] == "preview_ok"
    assert ledger_rows(root) == []
    runtime.close()


def test_live_already_in_ledger_skips_browser(root):
    job_id = platforms.board_job_id(platforms.BOARDS["instahyre"], BOARD_URL)
    db = root / "user" / "db"
    db.mkdir(parents=True)
    ledger = Ledger(str(db / "naukri_bot.db"))
    ledger.record_attempt(ApplyResult(job_id=job_id, url=BOARD_URL, status=ApplyStatus.APPLIED_PLATFORM),
                          title="Backend Engineer", company="Acme")
    ledger.close()
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.run_one(BOARD_URL, "live")
    assert result["status"] == "already_applied"
    assert adapter.calls == []
    assert runtime.run_one(BOARD_URL, "preview")["status"] == "preview_ok"  # preview still looks
    runtime.close()


def test_busy_when_singletonlock_pid_alive(root):
    chrome = lane_chrome(root, "instahyre")
    chrome.mkdir(parents=True)
    os.symlink("somehost-%d" % os.getpid(), chrome / "SingletonLock")
    assert profile_in_use(chrome)
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    assert runtime.lane_busy("instahyre")
    assert not runtime.lane_busy("cutshort")
    result = runtime.run_one(BOARD_URL, "preview")
    assert result["status"] == "busy"
    assert adapter.calls == []
    runtime.close()


def test_stale_singletonlock_not_busy(root):
    chrome = lane_chrome(root, "instahyre")
    chrome.mkdir(parents=True)
    os.symlink("somehost-999999", chrome / "SingletonLock")
    assert not profile_in_use(chrome)
    assert not profile_in_use(lane_chrome(root, "cutshort"))  # no lock at all
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    assert not runtime.lane_busy("instahyre")
    assert runtime.run_one(BOARD_URL, "preview")["status"] == "preview_ok"
    runtime.close()


def test_open_lane_driver_reused_despite_its_own_singletonlock(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    runtime.run_one(BOARD_URL, "preview")
    chrome = lane_chrome(root, "instahyre")
    chrome.mkdir(parents=True)
    os.symlink("somehost-%d" % os.getpid(), chrome / "SingletonLock")  # our own Chrome holds it now
    assert runtime.run_one(BOARD_URL, "preview")["status"] == "preview_ok"
    assert adapter.names() == ["create_driver", "apply_board", "apply_board"]
    runtime.close()
    assert adapter.drivers[0].quit_called


def test_busy_when_process_lock_held(root):
    path = root / "user" / "mcp" / "morrow-mcp.lock"
    held = ProcessLock(path)
    assert held.acquire()
    assert not ProcessLock(path).acquire()
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.run_one(BOARD_URL, "preview")
    assert result["status"] == "busy"
    assert "another app" in result["detail"]
    assert adapter.calls == []
    held.release()
    assert runtime.run_one(BOARD_URL, "preview")["status"] == "preview_ok"
    runtime.close()


def test_preview_retried_once_after_browser_gone_mid_run(root):
    adapter = FakeAdapter(gone=1)
    runtime = Runtime(root, adapter)
    assert runtime.run_one(BOARD_URL, "preview")["status"] == "preview_ok"
    assert adapter.names() == ["create_driver", "apply_board", "create_driver", "apply_board"]
    assert adapter.drivers[0].quit_called
    runtime.close()

    twice = FakeAdapter(gone=2)
    runtime = Runtime(root, twice)
    result = runtime.run_one(BOARD_URL, "preview")
    assert result["status"] == "error"
    assert twice.names() == ["create_driver", "apply_board", "create_driver", "apply_board"]
    runtime.close()


def test_live_not_retried_after_browser_gone_mid_run(root):
    adapter = FakeAdapter(gone=1)
    runtime = Runtime(root, adapter)
    result = runtime.run_one(COMPANY_URL, "live")
    assert result["status"] == "error"
    assert result["detail"] == MID_APPLY_GONE
    assert "Submit was clicked" in result["detail"] and "mid-apply" in result["detail"]
    assert adapter.names() == ["create_driver", "apply_company"]
    assert adapter.drivers[0].quit_called
    rows = ledger_rows(root)  # newest first: the mid-apply result over the write-ahead row
    assert [(r["status"], r["detail"]) for r in rows] == [
        (ApplyStatus.ERROR, MID_APPLY_GONE), (ApplyStatus.ERROR, WRITE_AHEAD)]
    # Submit may have gone through: a second live run sends nothing and opens no browser.
    again = runtime.run_one(COMPANY_URL, "live")
    assert again["status"] == "needs_you"
    assert again["detail"].startswith("Submit may already have gone through on 20")
    assert again["detail"].endswith("; check the site")
    assert adapter.names() == ["create_driver", "apply_company"]
    # A preview still looks, in a new window (the dead one was dropped).
    assert runtime.run_one(COMPANY_URL, "preview")["status"] == "preview_ok"
    assert adapter.calls[-1][1]["driver"] is adapter.drivers[1]
    runtime.close()


# -- no second submit after an unconfirmed or unrecorded one (C1) ---------------

class Unconfirmed(FakeAdapter):
    """Morrow clicked Submit on the company site and saw no confirmation."""

    def apply_company(self, driver, job, profile, engine, settings, resume_pdf, dry_run, before_apply=None):
        self.calls.append(("apply_company", {}))
        if before_apply is not None:
            before_apply(job)
        return external.ExternalResult(status=ApplyStatus.ERROR, url=job.url,
                                       detail="Submit was clicked but no confirmation")


def test_unconfirmed_company_submit_is_not_sent_again(root):
    adapter = Unconfirmed()
    runtime = Runtime(root, adapter)
    first = runtime.run_one(COMPANY_URL, "live")
    assert first["status"] == "error" and "Submit was clicked" in first["detail"]
    second = runtime.run_one(COMPANY_URL, "live")
    assert second["status"] == "needs_you"
    assert second["detail"].startswith("Submit may already have gone through on 20")
    assert adapter.names() == ["create_driver", "apply_company"]
    runtime.close()


def test_unconfirmed_board_submit_is_not_sent_again(root):
    job_id = platforms.board_job_id(platforms.BOARDS["instahyre"], BOARD_URL)
    db = root / "user" / "db"
    db.mkdir(parents=True)
    ledger = Ledger(str(db / "naukri_bot.db"))
    ledger.record_attempt(ApplyResult(job_id=job_id, url=BOARD_URL, status=ApplyStatus.ERROR,
                                      detail="Submit was clicked but Instahyre did not show Applied after a reload"))
    ledger.close()
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    assert runtime.run_one(BOARD_URL, "live")["status"] == "needs_you"
    assert adapter.calls == []
    assert runtime.run_one(BOARD_URL, "preview")["status"] == "preview_ok"  # preview still looks
    runtime.close()


class Watching(FakeAdapter):
    """Reads the ledger from another connection while Morrow's apply runs."""

    def __init__(self, root, **kwargs):
        super().__init__(**kwargs)
        self.root = root
        self.seen = None

    def _work(self, driver, job, engine, before_apply):
        super()._work(driver, job, engine, before_apply)
        self.seen = [(r["status"], r["detail"]) for r in ledger_rows(self.root)]


@pytest.mark.parametrize("url", [COMPANY_URL, BOARD_URL])
def test_write_ahead_row_is_written_before_morrow_applies(root, url):
    adapter = Watching(root)
    runtime = Runtime(root, adapter)
    result = runtime.run_one(url, "live")
    assert result["status"] == "applied"
    assert adapter.seen == [(ApplyStatus.ERROR, WRITE_AHEAD)]
    assert "Submit was clicked? live run did not finish" in WRITE_AHEAD
    runtime.ensure_loaded()
    job_id = adapter.calls[1][1]["job"].job_id
    # The final row supersedes it: applied, and no longer held as unconfirmed.
    assert runtime.ledger.has_applied(job_id)
    assert job_id not in runtime.ledger.sent_unconfirmed()
    assert runtime.run_one(url, "live")["status"] == "already_applied"
    runtime.close()


def test_preview_writes_no_write_ahead_row(root):
    adapter = Watching(root)
    runtime = Runtime(root, adapter)
    assert runtime.run_one(COMPANY_URL, "preview")["status"] == "preview_ok"
    assert adapter.seen == [] and ledger_rows(root) == []
    runtime.close()


class Killed(FakeAdapter):
    """The server is killed (or Claude closed) while Morrow is on the form."""

    def _work(self, driver, job, engine, before_apply):
        super()._work(driver, job, engine, before_apply)
        raise SystemExit(143)


def test_a_run_killed_mid_apply_leaves_the_job_held(root):
    runtime = Runtime(root, Killed())
    with pytest.raises(SystemExit):
        runtime.run_one(COMPANY_URL, "live")
    runtime.close()
    rows = ledger_rows(root)
    assert [(r["status"], r["detail"]) for r in rows] == [(ApplyStatus.ERROR, WRITE_AHEAD)]
    adapter = FakeAdapter()
    restarted = Runtime(root, adapter)
    assert restarted.ensure_loaded() is None and rows[0]["job_id"] in restarted.ledger.sent_unconfirmed()
    result = restarted.run_one(COMPANY_URL, "live")
    assert result["status"] == "needs_you" and "Submit may already have gone through" in result["detail"]
    assert adapter.calls == []
    restarted.close()


def test_an_error_row_after_the_write_ahead_keeps_the_job_held(root):
    adapter = FakeAdapter(explode=True)
    runtime = Runtime(root, adapter)
    result = runtime.run_one(COMPANY_URL, "live")
    assert result["status"] == "error" and "boom" in result["detail"]
    assert "Submit was clicked" in result["detail"]
    assert ledger_rows(root)[0]["detail"] == result["detail"]
    adapter.explode = False
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "needs_you"
    assert adapter.worked == 1
    runtime.close()


def test_a_live_browser_error_with_the_window_still_open_keeps_it_open(root):
    class Stale(FakeAdapter):
        def _work(self, driver, job, engine, before_apply):
            super()._work(driver, job, engine, before_apply)
            raise WebDriverException("stale element reference")  # the window itself is fine

    adapter = Stale()
    runtime = Runtime(root, adapter)
    result = runtime.run_one(COMPANY_URL, "live")
    assert result["status"] == "error" and result["detail"] == MID_APPLY_KEPT
    assert "left open" in result["detail"] and "Submit was clicked" in result["detail"]
    assert not adapter.drivers[0].quit_called  # the page that shows what happened stays up
    assert ledger_rows(root)[0]["detail"] == MID_APPLY_KEPT
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "needs_you"
    runtime.close()


# -- the ledger is written under the process lock (minor 1) --------------------

def test_ledger_rows_are_written_while_the_process_lock_is_held(root):
    runtime = Runtime(root, FakeAdapter())
    runtime.ensure_loaded()
    original, held = runtime.ledger.record_attempt, []

    def record(result, **kwargs):
        other = ProcessLock(runtime.lock.path)
        held.append(not other.acquire())
        other.release()
        return original(result, **kwargs)

    runtime.ledger.record_attempt = record
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "applied"
    assert held == [True, True]  # the write-ahead row and the final one
    runtime.close()


def test_has_applied_is_checked_again_once_the_lock_is_taken(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    runtime.ensure_loaded()
    job_id = platforms.board_job_id(platforms.BOARDS["instahyre"], BOARD_URL)
    acquire = runtime.lock.acquire

    def another_process_applied_first():
        runtime.ledger.record_attempt(ApplyResult(job_id=job_id, url=BOARD_URL, status=ApplyStatus.APPLIED_PLATFORM))
        return acquire()

    runtime.lock.acquire = another_process_applied_first
    assert runtime.run_one(BOARD_URL, "live")["status"] == "already_applied"
    assert adapter.calls == []
    runtime.close()


def test_a_failed_final_ledger_write_keeps_the_real_status(root):
    runtime = Runtime(root, FakeAdapter())
    runtime.ensure_loaded()
    original = runtime.ledger.record_attempt

    def record(result, **kwargs):
        if result.detail != WRITE_AHEAD:
            raise sqlite3.OperationalError("database is locked")
        return original(result, **kwargs)

    runtime.ledger.record_attempt = record
    result = runtime.run_one(COMPANY_URL, "live")
    assert result["status"] == "applied"
    assert result["detail"].endswith("(ledger write failed: database is locked)")
    runtime.close()


def test_a_failed_write_ahead_row_sends_nothing(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    runtime.ensure_loaded()

    def record(result, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    runtime.ledger.record_attempt = record
    result = runtime.run_one(COMPANY_URL, "live")
    assert result["status"] == "error" and "disk I/O error" in result["detail"]
    assert adapter.worked == 0
    runtime.close()


# -- live needs the resume (minor 4) -------------------------------------------

def test_live_refuses_when_the_configured_resume_cannot_be_built(root, monkeypatch):
    from common import resume as resume_module

    def broken(settings):
        raise resume_module.ResumeError("no text in the PDF")

    monkeypatch.setattr(resume_module, "build_base_pdf", broken)
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.run_one(COMPANY_URL, "live")
    assert result["status"] == "error" and "no text in the PDF" in result["detail"]
    assert adapter.calls == []  # no browser action at all
    assert ledger_rows(root) == []
    preview = runtime.run_one(COMPANY_URL, "preview")
    assert preview["status"] == "preview_ok"  # a preview warns and goes on
    assert adapter.calls[-1][1]["resume_pdf"] is None
    runtime.close()


def test_driver_found_dead_before_start_is_recreated_then_runs_once(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    runtime.run_one(BOARD_URL, "preview")
    adapter.drivers[0].alive = False  # closed between runs
    assert runtime.run_one(BOARD_URL, "live")["status"] == "applied"
    assert adapter.names() == ["create_driver", "apply_board", "create_driver", "apply_board"]
    assert adapter.calls[3][1]["driver"] is adapter.drivers[1]
    assert [r["status"] for r in ledger_rows(root)] == [ApplyStatus.APPLIED_PLATFORM, ApplyStatus.ERROR]
    runtime.close()


def test_captured_questions_are_parked_and_status_needs_answers(root):
    adapter = FakeAdapter(ask=[("Notice period?", ["30 days", "60 days"]), ("Notice period?", ["30 days", "60 days"])])
    runtime = Runtime(root, adapter)
    result = runtime.run_one(COMPANY_URL, "preview")
    assert result["status"] == "needs_answers"
    assert [q["question"] for q in result["parked_questions"]] == ["Notice period?"]
    store = ParkedStore(root / "user" / "mcp" / "parked.json")
    pending = store.pending()
    assert [p["question"] for p in pending] == ["Notice period?"]
    assert pending[0]["options"] == ["30 days", "60 days"]
    assert pending[0]["jobs"] == [{"url": COMPANY_URL, "title": "", "company": "", "site": "company"}]
    adapter.ask = []
    assert runtime.run_one(COMPANY_URL, "preview")["status"] == "preview_ok"
    assert [p["question"] for p in store.pending()] == ["Notice period?"]  # a preview never clears
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "applied"
    assert store.pending() == []
    runtime.close()


def test_resume_on_desktop_is_copied_into_user_resume(root, tmp_path):
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    (desktop / "tailored.pdf").write_bytes(b"%PDF-1.4 tailored")
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.run_one(BOARD_URL, "preview", resume_path=str(desktop / "tailored.pdf"))
    copy = root / "user" / "resume" / "tailored.pdf"
    assert result["status"] == "preview_ok"
    assert copy.read_bytes() == b"%PDF-1.4 tailored"
    call = adapter.calls[1][1]
    assert call["resume_pdf"] == copy.resolve()
    assert os.path.realpath(call["settings"].resume_path) == os.path.realpath(copy)
    # A resume already inside user/resume is used where it is.
    inside = root / "user" / "resume" / "base.pdf"
    runtime.run_one(BOARD_URL, "preview", resume_path=str(inside))
    assert adapter.calls[-1][1]["resume_pdf"] == inside.resolve()
    assert sorted(p.name for p in (root / "user" / "resume").iterdir()) == ["base.pdf", "tailored.pdf"]
    runtime.close()


def test_missing_resume_is_error_without_browser(root, tmp_path):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.run_one(BOARD_URL, "preview", resume_path=str(tmp_path / "nope.pdf"))
    assert result["status"] == "error"
    assert "nope.pdf" in result["detail"]
    assert adapter.calls == []
    runtime.close()


def test_non_pdf_resume_is_error(root, tmp_path):
    doc = tmp_path / "cv.docx"
    doc.write_bytes(b"PK")
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.run_one(BOARD_URL, "preview", resume_path=str(doc))
    assert result["status"] == "error"
    assert ".pdf" in result["detail"]
    assert adapter.calls == []
    assert not (root / "user" / "resume" / "cv.docx").exists()
    runtime.close()


def test_bad_url_is_error_without_browser(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.run_one("not a url", "preview")
    assert result["status"] == "error"
    assert adapter.calls == []
    runtime.close()


def test_unexpected_adapter_error_is_error_result(root):
    adapter = FakeAdapter(explode=True)
    runtime = Runtime(root, adapter)
    result = runtime.run_one(BOARD_URL, "preview")
    assert result["status"] == "error"
    assert "boom" in result["detail"]
    assert ledger_rows(root) == []
    # The lock is released, so the next run can go.
    adapter.explode = False
    assert runtime.run_one(BOARD_URL, "preview")["status"] == "preview_ok"
    runtime.close()


def test_stdout_redirected_during_apply(root, capsys):
    runtime = Runtime(root, FakeAdapter(noise=True))
    result = runtime.run_one(BOARD_URL, "preview")
    captured = capsys.readouterr()
    assert result["status"] == "preview_ok"
    assert captured.out == ""
    assert "noise from morrow" in captured.err
    runtime.close()


def test_open_page_gmail_opens_all_five_lanes(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.open_page("gmail")
    assert result["opened_lanes"] == list(BOARD_LANES)
    assert adapter.names() == ["create_driver"] * 5
    profiles = [settings.browser_profile_dir for _, settings in adapter.calls]
    assert [os.path.basename(p) for p in profiles] == list(BOARD_LANES)
    assert all(driver.visited == ["https://mail.google.com/"] for driver in adapter.drivers)
    assert not any(driver.quit_called for driver in adapter.drivers)  # windows stay open
    # A later apply on one of those lanes reuses its window.
    runtime.run_one(BOARD_URL, "preview")
    assert adapter.names()[-1] == "apply_board" and adapter.calls[-1][1]["driver"] is adapter.drivers[1]
    runtime.close()


def test_open_page_sites(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    assert runtime.open_page("cutshort")["opened_lanes"] == ["cutshort"]
    assert runtime.open_page("yc")["opened_lanes"] == ["startups"]
    assert runtime.open_page("https://jobs.acme.com/apply")["opened_lanes"] == ["startups"]
    assert adapter.drivers[0].visited == [platforms.BOARDS["cutshort"].home]
    assert adapter.drivers[1].visited == ["https://www.workatastartup.com/", "https://jobs.acme.com/apply"]
    assert "error" in runtime.open_page("myspace")
    chrome = lane_chrome(root, "hirist")
    chrome.mkdir(parents=True)
    os.symlink("somehost-%d" % os.getpid(), chrome / "SingletonLock")
    busy = runtime.open_page("hirist")
    assert busy["opened_lanes"] == [] and busy["busy_lanes"] == ["hirist"]
    assert len(adapter.drivers) == 2
    runtime.close()


def test_real_morrow_wires_morrow_functions(monkeypatch):
    seen = []
    monkeypatch.setattr(platforms, "apply_to", lambda *args: seen.append(("apply_to",) + args) or "board-result")
    monkeypatch.setattr(external, "apply_here", lambda *args: seen.append(("apply_here",) + args) or "site-result")
    import common.browser
    monkeypatch.setattr(common.browser, "human_pause", lambda low, high: seen.append(("pause", low, high)))

    class Engine:
        def set_job_context(self, job):
            seen.append(("context", job.job_id))

    driver, engine, job = FakeDriver(), Engine(), JobPosting(job_id="manual-x", url=COMPANY_URL)
    real = RealMorrow()
    assert real.apply_board(driver, "cutshort", job, "profile", engine, "settings", None, True) == "board-result"
    assert seen == [("pause", platforms.PAGE_WAIT_S, platforms.PAGE_WAIT_S + 1.0),
                    ("apply_to", driver, platforms.BOARDS["cutshort"], job, "profile", engine, "settings",
                     None, True)]
    seen.clear()
    assert real.apply_company(driver, job, "profile", engine, "settings", None, False) == "site-result"
    assert driver.visited == [COMPANY_URL, COMPANY_URL]
    assert seen == [("context", "manual-x"), ("pause", 1.5, 3.0),
                    ("apply_here", driver, job, "profile", engine, "settings", None, False)]


# -- the current employer is refused from the page, before Morrow applies -----

WELLFOUND_URL = "https://wellfound.com/jobs/123456-backend-engineer"
WORKABLE_URL = "https://apply.workable.com/j/ABC123"
EMPLOYER = Profile(extra_facts={"current_company": "Globex Labs (Initech)", "never_apply_to": ["Globex Labs", "Initech"]})


@pytest.fixture
def morrow_calls(monkeypatch):
    seen = []
    monkeypatch.setattr(platforms, "apply_to", lambda *args: seen.append("apply_to") or "board-result")
    monkeypatch.setattr(external, "apply_here", lambda *args: seen.append("apply_here") or "site-result")
    import common.browser
    monkeypatch.setattr(common.browser, "human_pause", lambda low, high: None)
    return seen


def _apply(kind, driver, dry_run):
    real, engine = RealMorrow(), SimpleNamespace(set_job_context=lambda job: None)
    if kind == "board":
        job = JobPosting(job_id="wellfound-123456", url=WELLFOUND_URL)
        return job, real.apply_board(driver, "wellfound", job, EMPLOYER, engine, "settings", None, dry_run)
    job = JobPosting(job_id="manual-x", url=WORKABLE_URL)
    return job, real.apply_company(driver, job, EMPLOYER, engine, "settings", None, dry_run)


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("kind", ["board", "company"])
@pytest.mark.parametrize("page", [
    dict(title="Backend Engineer at Globex Labs | Wellfound", body="Apply now"),
    dict(title="Backend Engineer", body="About us\nInitech builds evaluation tools for AI systems."),
])
def test_a_page_naming_the_current_employer_is_never_applied_to(morrow_calls, kind, page, dry_run):
    driver = FakeDriver(**page)
    job, raw = _apply(kind, driver, dry_run)
    assert morrow_calls == []  # Morrow's apply function never ran
    assert raw.status == ApplyStatus.OWN_COMPANY
    assert "current employer" in raw.detail and "named on the job page" in raw.detail
    assert job.company in ("Globex Labs", "Initech")
    url = WELLFOUND_URL if kind == "board" else WORKABLE_URL
    result = to_result(raw, route=detect(url), url=url, title="", company=job.company, parked=[])
    assert result["status"] == "skipped"
    if kind == "company":
        assert raw.to_apply_result(job).status == ApplyStatus.OWN_COMPANY  # what a live run records


@pytest.mark.parametrize("kind", ["board", "company"])
def test_a_clean_page_still_goes_to_morrow(morrow_calls, kind):
    driver = FakeDriver(title="Backend Engineer at Acme", body="Acme is hiring. Apply now")
    _, raw = _apply(kind, driver, True)
    assert raw == ("board-result" if kind == "board" else "site-result")
    assert morrow_calls == ["apply_to" if kind == "board" else "apply_here"]


@pytest.mark.parametrize("kind", ["board", "company"])
def test_a_page_that_cannot_be_read_is_not_applied_to(morrow_calls, kind):
    class Unreadable(FakeDriver):
        @property
        def title(self):
            raise WebDriverException("chrome not reachable")

        @title.setter
        def title(self, value):
            pass

    _, raw = _apply(kind, Unreadable(), False)
    assert morrow_calls == []
    assert raw.status == ApplyStatus.ERROR and "check the employer" in raw.detail


# -- read-only lane check (session_status) ------------------------------------

def _no_preparing(monkeypatch):
    calls = []

    def refuse(name):
        def fail(*args, **kwargs):
            calls.append(name)
            raise AssertionError("%s must not run for a read-only check" % name)
        return fail

    monkeypatch.setattr(browser_lanes, "own_profile", refuse("own_profile"))
    monkeypatch.setattr(browser_lanes, "prepare", refuse("prepare"))
    return calls


@pytest.fixture(params=["default", "custom"])
def base(request, root, tmp_path, monkeypatch):
    """The main Chrome profile folder: Morrow's default under user/, or a separate temp folder."""
    if request.param == "custom":
        folder = tmp_path / "chrome-base" / "main"
        folder.mkdir(parents=True)
        monkeypatch.setenv("BROWSER_PROFILE_DIR", str(folder))
    return request.param


@pytest.mark.parametrize("lane", BOARD_LANES)
def test_readonly_lane_path_matches_prepared_path(root, base, lane):
    fresh = Runtime(root, FakeAdapter())
    before = fresh.lane_chrome_dir_readonly(lane)
    lanes_root = before.parent.parent
    assert lanes_root.name == "lanes" and before.name == "chrome"
    if base == "custom":
        assert lanes_root.parent.name == "chrome-base"
    assert not (lanes_root / lane).exists()  # computing it made nothing
    prepared = Runtime(root, FakeAdapter())
    assert prepared._chrome_dir(lane) == before  # what the run path uses after prepare()
    assert prepared.lane_chrome_dir_readonly(lane) == before  # cached lane settings agree
    assert Runtime(root, FakeAdapter()).lane_chrome_dir_readonly(lane) == before  # and once the folder exists


def test_lane_busy_readonly_never_prepares(root, monkeypatch):
    calls = _no_preparing(monkeypatch)
    runtime = Runtime(root, FakeAdapter())
    assert [runtime.lane_busy_readonly(lane) for lane in BOARD_LANES] == [False] * len(BOARD_LANES)
    assert calls == []
    assert not (root / "user" / "browser" / "lanes").exists()


def test_lane_busy_readonly_detects_a_busy_lane(root, monkeypatch):
    chrome = lane_chrome(root, "instahyre")
    chrome.mkdir(parents=True)
    os.symlink("somehost-%d" % os.getpid(), chrome / "SingletonLock")
    calls = _no_preparing(monkeypatch)
    runtime = Runtime(root, FakeAdapter())
    assert runtime.lane_busy_readonly("instahyre")
    assert not runtime.lane_busy_readonly("cutshort")
    assert calls == []


def test_lane_busy_readonly_does_not_wait_on_init_once_settings_are_read(root):
    runtime = Runtime(root, FakeAdapter())
    runtime.settings  # read once
    held, release = threading.Event(), threading.Event()

    def hold():
        with runtime._init:  # the worker loading Morrow or copying a lane profile
            held.set()
            release.wait(10)

    threading.Thread(target=hold, daemon=True).start()
    held.wait(5)
    try:
        started = time.monotonic()
        assert [runtime.lane_busy_readonly(lane) for lane in BOARD_LANES] == [False] * len(BOARD_LANES)
        assert time.monotonic() - started < 0.5
    finally:
        release.set()


def test_session_status_on_real_runtime_prepares_no_lane(root, monkeypatch):
    calls = _no_preparing(monkeypatch)
    runtime = Runtime(root, FakeAdapter())
    server = build_server(JobQueue(runtime), runtime)
    content, status = asyncio.run(server.call_tool("session_status", {}))
    assert status["lanes"] == {lane: {"busy": False} for lane in BOARD_LANES}
    assert status["llm_backend"] == "none"
    assert calls == []
    assert not (root / "user" / "browser" / "lanes").exists()
    assert runtime._lanes == {}
    runtime.close()


def test_real_morrow_calls_before_apply_after_the_page_check_and_before_morrow(monkeypatch):
    seen = []
    monkeypatch.setattr(platforms, "apply_to", lambda *args: seen.append("apply_to") or "board-result")
    monkeypatch.setattr(external, "apply_here", lambda *args: seen.append("apply_here") or "site-result")
    import common.browser
    monkeypatch.setattr(common.browser, "human_pause", lambda low, high: None)
    engine = SimpleNamespace(set_job_context=lambda job: None)
    real = RealMorrow()
    driver = FakeDriver(title="Backend Engineer job at Acme Corp - Instahyre", body="Apply now")
    job = JobPosting(job_id="instahyre-123456", url=BOARD_URL)
    hook = lambda job: seen.append(("before_apply", job.title, job.company))  # noqa: E731
    assert real.apply_board(driver, "instahyre", job, Profile(), engine, "settings", None, False,
                            before_apply=hook) == "board-result"
    # Morrow's own page-name reader ran first, so the company is known for the per-company cap.
    assert seen == [("before_apply", "Backend Engineer", "Acme Corp"), "apply_to"]
    seen.clear()
    job = JobPosting(job_id="manual-x", url=COMPANY_URL, company="Acme")
    assert real.apply_company(FakeDriver(title="Jobs", body="Apply"), job, Profile(), engine, "settings", None,
                              False, before_apply=hook) == "site-result"
    assert seen == [("before_apply", "", "Acme"), "apply_here"]
    seen.clear()
    own = FakeDriver(title="Backend Engineer at Globex Labs", body="")
    job = JobPosting(job_id="manual-y", url=WORKABLE_URL)
    raw = real.apply_company(own, job, EMPLOYER, engine, "settings", None, False, before_apply=hook)
    assert raw.status == ApplyStatus.OWN_COMPANY and seen == []  # refused before the hook: no write-ahead row


# -- one job id per job, whatever tracking the URL carries (I1) -----------------

def test_company_url_variants_are_one_job(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "applied"
    for variant in (COMPANY_URL + "?gh_src=abc", COMPANY_URL + "#app", COMPANY_URL + "?utm_source=x#apply"):
        result = runtime.run_one(variant, "live")
        assert result["status"] == "already_applied", variant
        assert result["url"] == COMPANY_URL
    assert adapter.names().count("apply_company") == 1
    runtime.close()


def test_company_url_run_live_twice_is_already_applied_with_one_driver(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "applied"
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "already_applied"
    assert adapter.names() == ["create_driver", "apply_company"]
    runtime.close()


def test_non_canonical_board_url_records_the_canonical_url_and_id(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.run_one(BOARD_URL + "?utm=linkedin#top", "live")
    assert result["status"] == "applied" and result["url"] == BOARD_URL
    job_id = platforms.board_job_id(platforms.BOARDS["instahyre"], BOARD_URL)
    assert {(r["job_id"], r["url"]) for r in ledger_rows(root)} == {(job_id, BOARD_URL)}
    assert runtime.run_one(BOARD_URL, "live")["status"] == "already_applied"
    runtime.close()


# -- company and title reach the run; the per-company cap holds for every live run (I5) --

def _open_at(root, company, count):
    db = root / "user" / "db"
    db.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(str(db / "naukri_bot.db"))
    for n in range(count):
        ledger.record_attempt(ApplyResult(job_id="manual-open%d" % n, url="https://x/%d" % n,
                                          status=ApplyStatus.APPLIED_EXTERNAL), title="SDE", company=company)
    ledger.close()


def test_company_and_title_go_into_the_job_and_the_ledger(root):
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.run_one(COMPANY_URL, "live", company="Acme", title="Backend Engineer")
    job = adapter.calls[1][1]["job"]
    assert (job.company, job.title) == ("Acme", "Backend Engineer")
    assert (result["company"], result["title"]) == ("Acme", "Backend Engineer")
    assert {(r["company"], r["title"]) for r in ledger_rows(root)} == {("Acme", "Backend Engineer")}
    runtime.close()


def test_live_run_over_the_cap_is_skipped_before_any_browser(root):
    _open_at(root, "Acme Pvt Ltd", 2)
    adapter = FakeAdapter()
    runtime = Runtime(root, adapter)
    result = runtime.run_one(COMPANY_URL, "live", company="Acme")
    assert result["status"] == "skipped" and result["detail"] == "per-company cap"
    assert adapter.calls == []
    assert len(ledger_rows(root)) == 2  # nothing recorded for this job
    assert runtime.run_one(COMPANY_URL, "preview", company="Acme")["status"] == "preview_ok"  # preview looks
    assert runtime.run_one(COMPANY_URL, "live", company="Other")["status"] == "applied"
    runtime.close()


def test_live_run_over_the_cap_by_the_page_company_is_skipped_before_morrow_applies(root):
    _open_at(root, "Acme", 2)
    adapter = FakeAdapter(page_company="Acme")  # no company given; the job page names it
    runtime = Runtime(root, adapter)
    result = runtime.run_one(BOARD_URL, "live")
    assert result["status"] == "skipped" and result["detail"] == "per-company cap"
    assert adapter.names() == ["create_driver", "apply_board"] and adapter.worked == 0
    assert len(ledger_rows(root)) == 2  # no write-ahead row either
    runtime.close()


def test_under_the_cap_or_no_cap_still_applies(root, monkeypatch):
    _open_at(root, "Acme", 1)
    runtime = Runtime(root, FakeAdapter())
    assert runtime.run_one(COMPANY_URL, "live", company="Acme")["status"] == "applied"
    assert runtime.run_one(COMPANY_URL + "/2", "live", company="Acme")["status"] == "skipped"  # now 2 open
    runtime.close()
    monkeypatch.setenv("MAX_PER_COMPANY", "0")  # 0 turns the cap off, as in Morrow
    runtime = Runtime(root, FakeAdapter())
    assert runtime.run_one(COMPANY_URL + "/3", "live", company="Acme")["status"] == "applied"
    runtime.close()


# -- parked questions are cleared only by a live run that settles the job (I2) ----

NOTICE = "Notice period?"


def _parked_urls(runtime):
    return [job["url"] for entry in runtime.parked.pending() for job in entry["jobs"]]


def _park(root, adapter=None):
    adapter = adapter or FakeAdapter(ask=[(NOTICE, None)])
    runtime = Runtime(root, adapter)
    assert runtime.run_one(COMPANY_URL, "preview")["status"] == "needs_answers"
    adapter.ask = []
    return runtime, adapter


def test_a_preview_retry_keeps_the_job_ready_for_a_live_retry(root):
    from morrow_mcp.questions import approve_answer
    runtime, adapter = _park(root)
    approve_answer(runtime.engine.book, NOTICE, "Immediate", "2026-12-11")
    assert [j["url"] for j in runtime.parked.ready(runtime.engine.book, runtime.per_job.all(), runtime.injections.all())] == [COMPANY_URL]
    assert runtime.run_one(COMPANY_URL, "preview")["status"] == "preview_ok"
    assert [j["url"] for j in runtime.parked.ready(runtime.engine.book, runtime.per_job.all(), runtime.injections.all())] == [COMPANY_URL]
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "applied"
    assert runtime.parked.pending() == []
    runtime.close()


@pytest.mark.parametrize("mode", ["preview", "live"])
def test_an_error_run_keeps_the_job_parked(root, mode):
    class CannotOpen(FakeAdapter):
        def apply_company(self, driver, job, profile, engine, settings, resume_pdf, dry_run, before_apply=None):
            self.calls.append(("apply_company", {}))
            return external.ExternalResult(status=ApplyStatus.ERROR, url=job.url, detail="could not open the page")

    runtime, _ = _park(root)
    runtime.adapter = CannotOpen()
    assert runtime.run_one(COMPANY_URL, mode)["status"] == "error"
    assert _parked_urls(runtime) == [COMPANY_URL]
    runtime.close()


def test_a_session_expired_run_keeps_the_job_parked(root):
    class SignedOut(FakeAdapter):
        def apply_board(self, driver, board_name, job, profile, engine, settings, resume_pdf, dry_run,
                        before_apply=None):
            return ApplyResult(job_id=job.job_id, url=job.url, status=ApplyStatus.SESSION_EXPIRED, detail="signed out")

    adapter = FakeAdapter(ask=[(NOTICE, None)])
    runtime = Runtime(root, adapter)
    assert runtime.run_one(BOARD_URL, "preview")["status"] == "needs_answers"
    runtime.adapter = SignedOut()
    assert runtime.run_one(BOARD_URL, "live")["status"] == "session_expired"
    assert _parked_urls(runtime) == [BOARD_URL]
    runtime.close()


def test_a_live_apply_that_captured_an_optional_blank_still_clears_the_job(root):
    adapter = FakeAdapter(ask=[("Optional: portfolio?", None)])
    runtime = Runtime(root, adapter)
    result = runtime.run_one(COMPANY_URL, "live")
    assert result["status"] == "applied"
    assert runtime.parked.pending() == []
    runtime.close()


def test_already_applied_in_the_ledger_clears_the_job(root):
    runtime, _ = _park(root)
    job_id = "manual-" + __import__("hashlib").sha1(COMPANY_URL.encode()).hexdigest()[:12]
    runtime.ledger.record_attempt(ApplyResult(job_id=job_id, url=COMPANY_URL, status=ApplyStatus.APPLIED_EXTERNAL))
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "already_applied"
    assert runtime.parked.pending() == []
    runtime.close()


def test_a_skipped_live_run_clears_the_job(root):
    runtime, _ = _park(root)
    _open_at(root, "Acme", 2)
    assert runtime.run_one(COMPANY_URL, "live", company="Acme")["status"] == "skipped"
    assert runtime.parked.pending() == []
    runtime.close()


def test_park_answer_preview_retry_live_retry_end_to_end(root):
    """Runtime, queue and server together: park, answer, preview retry (still ready), live retry, cleared."""
    adapter = FakeAdapter(ask=[(NOTICE, ["Immediate", "30 days"])])
    runtime = Runtime(root, adapter)
    queue = JobQueue(runtime, sleep=lambda seconds: None)
    server = build_server(queue, runtime)

    def tool(name, **args):
        return asyncio.run(server.call_tool(name, args))[1]

    def done(id_):
        end = time.time() + 10
        while time.time() < end:
            status = queue.status(id_)
            if status["state"] == "done":
                return status
            time.sleep(0.01)
        raise AssertionError(queue.status(id_))

    assert done(tool("apply", url=COMPANY_URL)["job_id"])["result"]["status"] == "needs_answers"
    pending = tool("pending_questions")
    assert [q["question"] for q in pending["questions"]] == [NOTICE]
    adapter.ask = []
    assert tool("answer_question", question=NOTICE, answer="Immediate")["jobs_now_ready"] == 1
    pending = tool("pending_questions")
    assert pending["questions"] == []  # answered: no longer asked for (I3)
    assert [q["question"] for q in pending["answered_waiting_retry"]] == [NOTICE]
    preview = done(tool("retry_pending")["batch_id"])
    assert [r["status"] for r in preview["results"]] == ["preview_ok"]
    assert [j["url"] for j in runtime.parked.ready(runtime.engine.book, runtime.per_job.all(), runtime.injections.all())] == [COMPANY_URL]
    live = done(tool("retry_pending", mode="live")["batch_id"])
    assert [r["status"] for r in live["results"]] == ["applied"]
    assert runtime.parked.pending() == []
    assert tool("pending_questions")["answered_waiting_retry"] == []
    assert [c for c in adapter.names() if c != "create_driver"] == ["apply_company"] * 3
    runtime.close()



# -- an answer written for one job reaches only that job's own runs (I4) ----------

COVER = "Why are you interested in this role?"
DRAFT = "Acme builds what I work on."
OTHER_URL = "https://jobs.lever.co/beta/9"


def _server_over(runtime):
    queue = JobQueue(runtime, sleep=lambda seconds: None)
    server = build_server(queue, runtime)
    return lambda name, **args: asyncio.run(server.call_tool(name, args))[1]


class Seeing(FakeAdapter):
    """Records what Morrow's own book answers to COVER while the form is being filled."""

    def __init__(self, during=None, **kwargs):
        super().__init__(**kwargs)
        self.seen = []
        self.during = during

    def _work(self, driver, job, engine, before_apply):
        self.seen.append(engine.book.answer_for(COVER))
        if self.during is not None:
            self.during(engine)
        super()._work(driver, job, engine, before_apply)


def _answers(runtime):
    runtime.ensure_loaded()
    return Path(runtime.engine.book.path)


@pytest.mark.parametrize("url", [COMPANY_URL, BOARD_URL])
@pytest.mark.parametrize("earlier", ["blank", "ordinary", "none"])
def test_a_per_job_answer_is_used_only_during_its_own_jobs_runs(root, url, earlier):
    adapter = Seeing()
    runtime = Runtime(root, adapter)
    answers = _answers(runtime)
    answers.write_text({"blank": "Q: Other?\nA: x\n\n# asked\nQ: %s\nA:\n" % COVER,
                        "ordinary": "Q: %s\nA: I like the product.\n" % COVER,
                        "none": "Q: Other?\nA: x\n"}[earlier], encoding="utf-8")
    before = answers.read_text(encoding="utf-8")
    tool = _server_over(runtime)
    assert tool("answer_question", question=COVER, answer=DRAFT, per_job=True, job_url=url + "#apply")["saved"]
    assert answers.read_text(encoding="utf-8") == before
    restored = None if earlier != "ordinary" else "I like the product."

    assert runtime.run_one(url, "preview")["status"] == "preview_ok"
    assert adapter.seen == [DRAFT]
    assert AnswerBook(str(answers)).answer_for(COVER) == restored
    assert answers.read_text(encoding="utf-8") == before  # put back as it was, an appended block taken out
    assert [e["answer"] for e in runtime.per_job.for_job(url)] == [DRAFT]  # a preview keeps it
    assert runtime.injections.all() == []

    assert runtime.run_one(OTHER_URL, "preview")["status"] == "preview_ok"
    assert adapter.seen[-1] == restored  # another job never sees it

    assert runtime.run_one(url, "live")["status"] == "applied"
    assert adapter.seen[-1] == DRAFT
    assert AnswerBook(str(answers)).answer_for(COVER) == restored
    assert runtime.per_job.for_job(url) == []  # a live run uses it up
    assert runtime.injections.all() == []
    runtime.close()


def test_the_next_job_asks_again_after_a_per_job_answer_was_used(root):
    adapter = Seeing()
    runtime = Runtime(root, adapter)
    tool = _server_over(runtime)
    tool("answer_question", question=COVER, answer=DRAFT, per_job=True, job_url=COMPANY_URL)
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "applied"
    adapter.ask = [(COVER, None)]
    other = runtime.run_one(OTHER_URL, "preview")
    assert other["status"] == "needs_answers"
    assert [q["question"] for q in other["parked_questions"]] == [COVER]
    runtime.close()


@pytest.mark.parametrize("mode", ["preview", "live"])
def test_a_run_that_raises_still_puts_the_answer_back(root, mode):
    adapter = Seeing(explode=True)
    runtime = Runtime(root, adapter)
    answers = _answers(runtime)
    answers.write_text("Q: %s\nA:\n" % COVER, encoding="utf-8")
    tool = _server_over(runtime)
    tool("answer_question", question=COVER, answer=DRAFT, per_job=True, job_url=COMPANY_URL)
    assert runtime.run_one(COMPANY_URL, mode)["status"] == "error"
    assert adapter.seen == [DRAFT]
    assert answers.read_text(encoding="utf-8") == "Q: %s\nA:\n" % COVER
    assert runtime.injections.all() == []
    assert len(runtime.per_job.for_job(COMPANY_URL)) == (1 if mode == "preview" else 0)
    runtime.close()


def test_two_jobs_each_see_only_their_own_per_job_answer(root):
    adapter = Seeing()
    runtime = Runtime(root, adapter)
    tool = _server_over(runtime)
    tool("answer_question", question=COVER, answer="A draft.", per_job=True, job_url=COMPANY_URL)
    tool("answer_question", question=COVER, answer="B draft.", per_job=True, job_url=OTHER_URL)
    assert runtime.run_one(OTHER_URL, "preview")["status"] == "preview_ok"
    assert runtime.run_one(COMPANY_URL, "preview")["status"] == "preview_ok"
    assert runtime.run_one(BOARD_URL, "preview")["status"] == "preview_ok"
    assert adapter.seen == ["B draft.", "A draft.", None]
    assert AnswerBook(str(_answers(runtime))).answer_for(COVER) is None
    runtime.close()


def test_an_answer_the_person_changes_during_the_run_is_kept(root):
    from morrow_mcp.questions import approve_answer

    def edit(engine):
        approve_answer(AnswerBook(engine.book.path), COVER, "My own answer.", "2026-12-11")

    adapter = Seeing(during=edit)
    runtime = Runtime(root, adapter)
    tool = _server_over(runtime)
    tool("answer_question", question=COVER, answer=DRAFT, per_job=True, job_url=COMPANY_URL)
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "applied"
    assert AnswerBook(str(_answers(runtime))).answer_for(COVER) == "My own answer."
    assert runtime.injections.all() == []
    runtime.close()


def test_loading_morrow_mid_run_does_not_undo_the_running_jobs_answer(root):
    seen_after = []

    def load_elsewhere(engine):
        other = threading.Thread(target=runtime.ensure_loaded)  # what a tool call does meanwhile
        other.start()
        other.join(5)
        seen_after.append(AnswerBook(engine.book.path).answer_for(COVER))

    runtime = Runtime(root, Seeing(during=load_elsewhere))
    tool = _server_over(runtime)
    tool("answer_question", question=COVER, answer=DRAFT, per_job=True, job_url=COMPANY_URL)
    assert runtime.run_one(COMPANY_URL, "preview")["status"] == "preview_ok"
    assert seen_after == [DRAFT]
    assert AnswerBook(str(_answers(runtime))).answer_for(COVER) is None
    runtime.close()


def _leftover(runtime, value, previous=""):
    """What a process killed mid-run leaves: the injected answer in answers.txt and its record."""
    answers = _answers(runtime)
    answers.write_text("Q: Other?\nA: x\n\nQ: %s\nA: %s\n" % (COVER, value), encoding="utf-8")
    runtime.injections.add({"path": str(answers), "question": COVER, "injected": DRAFT, "previous": previous,
                            "job_url": COMPANY_URL})
    return answers


@pytest.mark.parametrize("previous, after", [("", None), ("I like the product.", "I like the product.")])
def test_a_leftover_injection_is_undone_when_morrow_loads(root, previous, after):
    first = Runtime(root, FakeAdapter())
    answers = _leftover(first, DRAFT, previous)
    first.engine = None  # as if the process had died
    runtime = Runtime(root, FakeAdapter())
    runtime.ensure_loaded()
    assert AnswerBook(str(answers)).answer_for(COVER) == after
    assert AnswerBook(str(answers)).answer_for("Other?") == "x"
    assert runtime.injections.all() == []
    runtime.close()


def test_a_leftover_injection_changed_since_is_left_alone(root):
    runtime = Runtime(root, FakeAdapter())
    answers = _leftover(runtime, "My own answer.")
    runtime.ensure_loaded()
    assert AnswerBook(str(answers)).answer_for(COVER) == "My own answer."
    assert runtime.injections.all() == []
    runtime.close()


def test_closing_undoes_a_leftover_injection(root):
    runtime = Runtime(root, FakeAdapter())
    answers = _leftover(runtime, DRAFT)
    runtime.close()
    assert AnswerBook(str(answers)).answer_for(COVER) is None
    assert Runtime(root, FakeAdapter()).injections.all() == []


def test_no_job_runs_while_an_injection_cannot_be_undone(root, tmp_path):
    adapter = Seeing()
    runtime = Runtime(root, adapter)
    tool = _server_over(runtime)
    tool("answer_question", question=COVER, answer=DRAFT, per_job=True, job_url=COMPANY_URL)
    unreadable = tmp_path / "not-a-file"
    unreadable.mkdir()
    runtime.injections.add({"path": str(unreadable), "question": COVER, "injected": "B draft.", "previous": "",
                            "job_url": OTHER_URL})
    runtime.ensure_loaded()  # logs the failure, does not raise
    for url, mode in ((OTHER_URL, "preview"), (COMPANY_URL, "live")):
        result = runtime.run_one(url, mode)
        assert result["status"] == "error" and "could not be put back" in result["detail"]
    assert adapter.worked == 0 and adapter.seen == []
    assert len(runtime.per_job.for_job(COMPANY_URL)) == 1  # it never ran, so its answer is kept
    assert len(runtime.injections.all()) == 1
    runtime.close()


def test_a_live_run_that_never_reached_the_form_keeps_the_per_job_answer(root):
    held = ProcessLock(root / "user" / "mcp" / "morrow-mcp.lock")
    assert held.acquire()
    adapter = Seeing()
    runtime = Runtime(root, adapter)
    tool = _server_over(runtime)
    tool("answer_question", question=COVER, answer=DRAFT, per_job=True, job_url=COMPANY_URL)
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "busy"
    assert [e["answer"] for e in runtime.per_job.for_job(COMPANY_URL)] == [DRAFT]
    held.release()
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "applied"
    assert adapter.seen == [DRAFT] and runtime.per_job.for_job(COMPANY_URL) == []
    runtime.close()


def test_a_live_run_that_settles_the_job_drops_its_per_job_answers(root):
    runtime = Runtime(root, Seeing())
    tool = _server_over(runtime)
    tool("answer_question", question=COVER, answer=DRAFT, per_job=True, job_url=COMPANY_URL)
    job_id = "manual-" + __import__("hashlib").sha1(COMPANY_URL.encode()).hexdigest()[:12]
    runtime.ledger.record_attempt(ApplyResult(job_id=job_id, url=COMPANY_URL, status=ApplyStatus.APPLIED_EXTERNAL))
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "already_applied"
    assert runtime.per_job.for_job(COMPANY_URL) == []
    runtime.close()


def _park_both(runtime, adapter):
    adapter.ask = [(COVER, None)]
    for url in (COMPANY_URL, OTHER_URL):
        assert runtime.run_one(url, "preview")["status"] == "needs_answers"
    adapter.ask = []


def _ready_urls(runtime):
    return [job["url"] for job in runtime.parked.ready(AnswerBook(str(_answers(runtime))), runtime.per_job.all(),
                                                       runtime.injections.all())]


def test_no_other_job_counts_as_ready_while_a_run_has_its_answer_in_place(root):
    seen_ready = []
    adapter = Seeing(during=lambda engine: seen_ready.append(_ready_urls(runtime)))
    runtime = Runtime(root, adapter)
    _park_both(runtime, adapter)
    tool = _server_over(runtime)
    tool("answer_question", question=COVER, answer=DRAFT, per_job=True, job_url=COMPANY_URL)
    assert runtime.run_one(COMPANY_URL, "preview")["status"] == "preview_ok"
    assert adapter.seen[-1] == DRAFT and seen_ready[-1] == [COMPANY_URL]  # B is not ready mid-run
    runtime.close()


def test_a_restore_that_fails_in_the_runs_own_finally_is_reported_and_readies_no_other_job(root, monkeypatch):
    import morrow_mcp.runtime as runtime_module
    real_restore = runtime_module.restore_answer

    def failing(*args):
        raise OSError("disk full")

    adapter = Seeing()
    runtime = Runtime(root, adapter)
    _park_both(runtime, adapter)
    tool = _server_over(runtime)
    tool("answer_question", question=COVER, answer=DRAFT, per_job=True, job_url=COMPANY_URL)
    monkeypatch.setattr(runtime_module, "restore_answer", failing)
    result = runtime.run_one(COMPANY_URL, "live")
    assert result["status"] == "applied"  # the status is kept
    assert "could not be taken out of answers.txt" in result["detail"] and COVER in result["detail"]
    assert AnswerBook(str(_answers(runtime))).answer_for(COVER) == DRAFT  # stuck there for now
    assert len(runtime.injections.all()) == 1
    # Job B shares the question: it must not count as ready from A's stuck draft.
    assert _ready_urls(runtime) == []
    assert tool("pending_questions")["answered_waiting_retry"] == []
    queue = JobQueue(runtime, sleep=lambda seconds: None)
    batch = queue.retry_pending("preview")
    end = time.time() + 10
    while queue.status(batch)["state"] != "done" and time.time() < end:
        time.sleep(0.01)
    assert queue.status(batch)["results"] == []
    # Once the file can be written again, the next run puts it back first, then runs.
    monkeypatch.setattr(runtime_module, "restore_answer", real_restore)
    assert runtime.run_one(OTHER_URL, "preview")["status"] == "preview_ok"
    assert adapter.seen[-1] is None
    assert runtime.injections.all() == []
    runtime.close()


def test_a_left_in_note_on_an_empty_detail_does_not_start_with_a_separator(root, monkeypatch):
    import morrow_mcp.runtime as runtime_module

    class Silent(Seeing):
        def apply_company(self, driver, job, profile, engine, settings, resume_pdf, dry_run, before_apply=None):
            self._work(driver, job, engine, before_apply)
            return external.ExternalResult(status=external.DRY_RUN, url=job.url, ats="greenhouse", detail="")

    runtime = Runtime(root, Silent())
    tool = _server_over(runtime)
    tool("answer_question", question=COVER, answer=DRAFT, per_job=True, job_url=COMPANY_URL)
    monkeypatch.setattr(runtime_module, "restore_answer", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    result = runtime.run_one(COMPANY_URL, "preview")
    assert result["detail"].startswith("The answer written for this job to "), result["detail"]
    runtime.close()


def test_loading_morrow_sweeps_stale_scratch_folders_only(root):
    mcp = root / "user" / "mcp"
    mcp.mkdir(parents=True, exist_ok=True)
    stale, fresh, other = mcp / "morrow-mcp-scratch-old", mcp / "morrow-mcp-scratch-new", mcp / "tmpkeep"
    for folder in (stale, fresh, other):
        folder.mkdir()
        (folder / "answers.txt").write_text("Q: x\nA: y\n", encoding="utf-8")
    old = time.time() - 3600
    for path in (stale / "answers.txt", stale, other):
        os.utime(path, (old, old))
    runtime = Runtime(root, FakeAdapter())
    runtime.ensure_loaded()
    assert not stale.exists() and fresh.exists() and other.exists()
    runtime.close()


def test_an_ordinary_answer_survives_live_runs(root):
    runtime = Runtime(root, FakeAdapter())
    tool = _server_over(runtime)
    tool("answer_question", question=NOTICE, answer="Immediate")
    assert runtime.run_one(COMPANY_URL, "live")["status"] == "applied"
    assert AnswerBook(str(runtime.engine.book.path)).answer_for(NOTICE) == "Immediate"
    runtime.close()
