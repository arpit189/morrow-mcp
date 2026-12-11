import json
import threading
import time
from types import SimpleNamespace

import morrow_mcp  # noqa: F401  (puts Morrow on sys.path)
import pytest

from morrow_mcp.jobs import JobQueue


class FakeParked:
    def __init__(self, jobs=()):
        self.jobs = list(jobs)
        self.books = []

    def ready(self, book, claims, injected):
        self.books.append((book, claims, injected))
        return list(self.jobs)


class FakePerJob:
    def all(self):
        return ["CLAIMS"]


class FakeInjections:
    def all(self):
        return ["INJECTED"]


class FakeLedger:
    def __init__(self, counts):
        self.counts = counts
        self.calls = 0

    def open_per_company(self):
        self.calls += 1
        return dict(self.counts)


class FakeRuntime:
    def __init__(self, tmp_path, results=None, cap=2, open_counts=None, parked=()):
        self.user = tmp_path / "user"
        self.settings = SimpleNamespace(max_per_company=cap, apply_delay_min_s=10.0, apply_delay_max_s=30.0)
        self.ledger = FakeLedger(open_counts or {})
        self.engine = SimpleNamespace(book="BOOK")
        self.parked = FakeParked(parked)
        self.per_job = FakePerJob()
        self.injections = FakeInjections()
        self.results = results or {}
        self.calls = []
        self.names = []
        self.loaded = []
        self.thread_names = []
        self.opened = []
        self.gate = None
        self.active = 0
        self.max_active = 0

    def ensure_loaded(self):
        self.loaded.append(threading.current_thread().name)

    def run_one(self, url, mode, resume_path=None, company=None, title=None):
        self.names.append((url, company, title))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.gate is not None:
                self.gate.wait(5)
            self.calls.append((url, mode, resume_path))
            result = self.results.get(url, {"status": "preview_ok", "detail": "fine"})
            if isinstance(result, Exception):
                raise result
            return {"url": url, "site": "x", **result}
        finally:
            self.active -= 1

    def open_page(self, site):
        self.opened.append(site)
        if site == "boom":
            raise RuntimeError("no chrome")
        return {"opened_lanes": [site], "busy_lanes": [], "failed_lanes": {}}


def wait_done(queue, id_, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        status = queue.status(id_)
        if status["state"] == "done":
            return status
        time.sleep(0.005)
    raise AssertionError("not done: %r" % queue.status(id_))


@pytest.fixture
def make(tmp_path):
    def build(**kwargs):
        sleeps = []
        runtime = FakeRuntime(tmp_path, **kwargs)
        queue = JobQueue(runtime, sleep=sleeps.append)
        return runtime, queue, sleeps
    return build


def test_submit_returns_immediately_and_finishes(make):
    runtime, queue, _ = make()
    runtime.gate = threading.Event()
    job_id = queue.submit("https://a/1", "preview", None)
    assert job_id.startswith("j-")
    assert queue.status(job_id)["state"] in ("queued", "running")
    runtime.gate.set()
    done = wait_done(queue, job_id)
    assert done["result"]["status"] == "preview_ok"
    assert runtime.calls == [("https://a/1", "preview", None)]


def test_public_methods_do_not_load_morrow_or_block(make):
    runtime, queue, _ = make(parked=[{"url": "https://a/p", "title": "", "company": "", "site": "x"}])
    runtime.gate = threading.Event()
    first = queue.submit("https://a/0", "preview", None)
    batch = queue.submit_batch(["https://a/1", "https://a/2"], "live", 5, None)
    retry = queue.retry_pending("preview")
    opened = queue.submit_open("instahyre")
    queue.status(batch)
    assert runtime.ledger.calls == 0
    assert runtime.parked.books == []
    assert threading.current_thread().name not in runtime.loaded
    assert queue.status(first)["state"] in ("queued", "running")
    runtime.gate.set()
    for id_ in (first, batch, retry, opened):
        wait_done(queue, id_)
    assert threading.current_thread().name not in runtime.loaded
    assert runtime.loaded  # loaded, but on the worker


def test_batch_runs_in_order_one_at_a_time(make):
    runtime, queue, _ = make()
    urls = ["https://a/%d" % n for n in range(4)]
    first = queue.submit_batch(urls[:2], "preview", 10, None)
    second = queue.submit_batch(urls[2:], "preview", 10, "/r.pdf")
    done = wait_done(queue, second)
    assert wait_done(queue, first)["done"] == 2
    assert [c[0] for c in runtime.calls] == urls
    assert runtime.max_active == 1
    assert [r["url"] for r in done["results"]] == urls[2:]
    assert runtime.calls[2][2] == "/r.pdf"
    assert done["total"] == 2 and done["done"] == 2


def test_batch_clamps_to_max_and_marks_not_run(make):
    runtime, queue, _ = make()
    urls = ["https://a/%d" % n for n in range(5)]
    done = wait_done(queue, queue.submit_batch(urls, "preview", 2, None))
    assert len(runtime.calls) == 2
    assert [r["status"] for r in done["results"]] == ["preview_ok", "preview_ok", "not_run", "not_run", "not_run"]
    assert done["results"][2]["url"] == urls[2] and done["results"][2]["detail"]
    clamped = wait_done(queue, queue.submit_batch(["https://b/%d" % n for n in range(60)], "preview", 500, None))
    assert len([r for r in clamped["results"] if r["status"] != "not_run"]) == 50
    low = wait_done(queue, queue.submit_batch(["https://c/1", "https://c/2"], "preview", 0, None))
    assert [r["status"] for r in low["results"]] == ["preview_ok", "not_run"]


def test_duplicate_url_not_queued_twice(make):
    runtime, queue, _ = make()
    runtime.gate = threading.Event()
    job = queue.submit("https://a/1", "preview", None)
    assert queue.submit(" https://a/1 ", "preview", None) == job
    batch = queue.submit_batch(["https://a/1", "https://a/2", "https://a/2"], "preview", 5, None)
    runtime.gate.set()
    done = wait_done(queue, batch)
    assert done["skipped_duplicates"] == [{"url": "https://a/1", "id": job}, {"url": "https://a/2", "id": batch}]
    assert [c[0] for c in runtime.calls] == ["https://a/1", "https://a/2"]
    wait_done(queue, job)
    again = queue.submit("https://a/1", "preview", None)
    assert again != job  # finished jobs no longer block
    wait_done(queue, again)


def test_per_company_cap_skips_third_live_apply(make):
    applied = {"status": "applied", "detail": "ok"}
    items = [{"url": "https://a/%d" % n, "company": "Acme Pvt Ltd"} for n in range(3)]
    items.append({"url": "https://a/other", "company": "Other"})
    items.append({"url": "https://a/nocompany"})
    runtime, queue, _ = make(results={i["url"]: applied for i in items}, open_counts={"acme": 0})
    done = wait_done(queue, queue.submit_batch(items, "live", 10, None))
    statuses = [r["status"] for r in done["results"]]
    assert statuses == ["applied", "applied", "skipped", "applied", "applied"]
    assert done["results"][2] == {"status": "skipped", "url": "https://a/2", "detail": "per-company cap"}
    assert runtime.ledger.calls == 1
    assert "https://a/2" not in [c[0] for c in runtime.calls]


def test_cap_counts_existing_open_and_likely_applied_and_ignores_preview(make):
    from common.ledger import company_key
    key = company_key("Acme")
    items = [{"url": "https://a/%d" % n, "company": "Acme"} for n in range(3)]
    runtime, queue, _ = make(results={items[0]["url"]: {"status": "likely_applied"}}, open_counts={key: 1})
    done = wait_done(queue, queue.submit_batch(items, "live", 10, None))
    assert [r["status"] for r in done["results"]] == ["likely_applied", "skipped", "skipped"]
    preview = wait_done(queue, queue.submit_batch([dict(i, url=i["url"] + "p") for i in items], "preview", 10, None))
    assert [r["status"] for r in preview["results"]] == ["preview_ok"] * 3
    odd = wait_done(queue, queue.submit_batch([{"url": "https://a/x", "company": "Acme"}], "LIVE", 10, None))
    assert odd["results"][0]["status"] == "preview_ok"
    assert runtime.calls[-1][1] == "LIVE"  # passed through unchanged, treated as preview


@pytest.mark.parametrize("detail", ["Submit was clicked but unconfirmed", "browser closed mid-apply; check the site"])
def test_two_unconfirmed_submits_stop_batch(make, detail):
    urls = ["https://a/%d" % n for n in range(5)]
    bad = {"status": "error", "detail": detail}
    runtime, queue, _ = make(results={urls[0]: bad, urls[2]: bad})
    done = wait_done(queue, queue.submit_batch(urls, "live", 10, None))
    assert [r["status"] for r in done["results"]] == ["error", "preview_ok", "error", "not_run", "not_run"]
    assert len(runtime.calls) == 3


def test_other_errors_do_not_stop_batch(make):
    urls = ["https://a/%d" % n for n in range(4)]
    runtime, queue, _ = make(results={u: {"status": "error", "detail": "page broke"} for u in urls})
    done = wait_done(queue, queue.submit_batch(urls, "live", 10, None))
    assert len(runtime.calls) == 4 and done["done"] == 4


def test_live_pause_between_10_and_30_seconds(make):
    urls = ["https://a/%d" % n for n in range(4)]
    runtime, queue, sleeps = make()
    wait_done(queue, queue.submit_batch(urls, "live", 10, None))
    assert len(sleeps) == 3
    assert all(10 <= s <= 30 for s in sleeps)


def test_preview_pause_short(make):
    runtime, queue, sleeps = make()
    wait_done(queue, queue.submit_batch(["https://a/1", "https://a/2", "https://a/3"], "preview", 10, None))
    assert len(sleeps) == 2 and all(2 <= s <= 4 for s in sleeps)


def test_no_sleep_for_single_skipped_or_stopped_items(make):
    runtime, queue, sleeps = make()
    wait_done(queue, queue.submit_batch(["https://a/1"], "live", 10, None))
    wait_done(queue, queue.submit("https://a/2", "live", None))
    assert sleeps == []
    items = [{"url": "https://c/%d" % n, "company": "Acme"} for n in range(3)]
    runtime2, queue2, sleeps2 = make(cap=1, results={i["url"]: {"status": "applied"} for i in items})
    wait_done(queue2, queue2.submit_batch(items, "live", 10, None))
    assert sleeps2 == []  # one ran, the rest were skipped: nothing to wait for
    urls = ["https://d/%d" % n for n in range(3)]
    bad = {"status": "error", "detail": "Submit was clicked"}
    runtime3, queue3, sleeps3 = make(results={urls[0]: bad, urls[1]: bad})
    wait_done(queue3, queue3.submit_batch(urls, "live", 10, None))
    assert len(sleeps3) == 1  # between the two that ran, not after the stop


def test_retry_pending_runs_only_ready_jobs(make):
    ready = [{"url": "https://a/r1", "title": "t", "company": "Acme", "site": "x"},
             {"url": "https://a/r2", "title": "t", "company": "", "site": "x"}]
    runtime, queue, _ = make(parked=ready)
    batch = queue.retry_pending("preview")
    assert batch.startswith("b-")
    done = wait_done(queue, batch)
    assert [c[0] for c in runtime.calls] == ["https://a/r1", "https://a/r2"]
    assert [c[1] for c in runtime.calls] == ["preview", "preview"]
    assert runtime.parked.books == [("BOOK", ["CLAIMS"], ["INJECTED"])]
    assert done["total"] == 2 and done["done"] == 2


def test_retry_pending_with_nothing_ready(make):
    runtime, queue, _ = make()
    done = wait_done(queue, queue.retry_pending("live"))
    assert done["total"] == 0 and done["results"] == [] and runtime.calls == []


def test_submit_open_runs_open_page_on_worker(make):
    runtime, queue, _ = make()
    done = wait_done(queue, queue.submit_open("instahyre"))
    assert done["result"]["opened_lanes"] == ["instahyre"]
    assert runtime.opened == ["instahyre"]


def test_worker_survives_exceptions(make):
    runtime, queue, _ = make(results={"https://a/1": ValueError("bad thing")})
    first = wait_done(queue, queue.submit("https://a/1", "preview", None))
    assert first["result"] == {"status": "error", "url": "https://a/1", "detail": "ValueError: bad thing"}
    opened = wait_done(queue, queue.submit_open("boom"))
    assert opened["result"]["status"] == "error" and "RuntimeError: no chrome" in opened["result"]["detail"]
    batch = wait_done(queue, queue.submit_batch(["https://a/1", "https://a/2"], "preview", 5, None))
    assert [r["status"] for r in batch["results"]] == ["error", "preview_ok"]


def test_results_appended_to_runs_jsonl(make, tmp_path):
    runtime, queue, _ = make(cap=1, results={"https://a/2": {"status": "applied"}})
    job = wait_done(queue, queue.submit("https://a/1", "preview", None))
    items = [{"url": "https://a/2", "company": "Acme"}, {"url": "https://a/3", "company": "Acme"}, "https://a/4"]
    batch = wait_done(queue, queue.submit_batch(items, "live", 2, None))
    lines = [json.loads(l) for l in (tmp_path / "user" / "mcp" / "runs.jsonl").read_text().splitlines()]
    assert [l["url"] for l in lines] == ["https://a/1", "https://a/2"]  # skipped and not_run are not logged
    assert lines[0]["id"] == job["id"] and lines[0]["mode"] == "preview"
    assert lines[1]["id"] == batch["id"] and lines[1]["mode"] == "live" and lines[1]["status"] == "applied"
    assert lines[0]["ts"].endswith("+00:00")


def test_log_failure_does_not_kill_worker(make, tmp_path):
    runtime, queue, _ = make()
    (tmp_path / "user").mkdir()
    (tmp_path / "user" / "mcp").write_text("a file, not a folder")
    wait_done(queue, queue.submit("https://a/1", "preview", None))
    assert wait_done(queue, queue.submit("https://a/2", "preview", None))["result"]["status"] == "preview_ok"


def test_status_unknown_id(make):
    _, queue, _ = make()
    assert queue.status("j-999")["state"] == "unknown"


def test_submit_batch_returns_before_slow_runtime_finishes(make):
    runtime, queue, _ = make()
    runtime.gate = threading.Event()
    started = time.time()
    batch = queue.submit_batch(["https://a/1", "https://a/2"], "preview", 5, None)
    assert time.time() - started < 1
    status = queue.status(batch)
    assert status["state"] in ("queued", "running") and status["done"] == 0
    runtime.gate.set()
    assert wait_done(queue, batch)["done"] == 2


def test_clamped_url_resubmitted_stays_deduplicated_after_batch_finishes(make):
    runtime, queue, _ = make()
    first = runtime.gate = threading.Event()
    batch = queue.submit_batch(["https://a/A", "https://a/B"], "preview", 1, None)  # B is clamped
    job = queue.submit("https://a/B", "preview", None)  # queued behind the batch
    time.sleep(0.05)  # let the batch's run_one(A) start waiting on `first`
    runtime.gate = threading.Event()  # the job will wait on this one
    first.set()
    assert wait_done(queue, batch)["results"][1]["status"] == "not_run"
    # the batch has written B's not_run row; the job must still own B
    end = time.time() + 5
    while queue.status(job)["state"] == "queued" and time.time() < end:
        time.sleep(0.005)
    assert queue.submit("https://a/B", "preview", None) == job
    runtime.gate.set()
    wait_done(queue, job)


def test_active_lists_running_and_queued_without_waiting(make):
    runtime, queue, _ = make()
    runtime.gate = threading.Event()
    job = queue.submit("https://a/1", "live", None)
    batch = queue.submit_batch(["https://a/2"], "preview", 5, None)
    login = queue.submit_open("instahyre")
    end = time.time() + 5
    while queue.status(job)["state"] != "running" and time.time() < end:
        time.sleep(0.005)
    active = queue.active()
    assert active["running"] == [{"id": job, "kind": "job", "mode": "live", "url": "https://a/1"}]
    assert active["queued"] == [{"id": batch, "kind": "batch", "mode": "preview", "total": 1},
                                {"id": login, "kind": "open", "site": "instahyre"}]
    runtime.gate.set()
    wait_done(queue, login)
    assert queue.active() == {"running": [], "queued": []}


def test_company_and_title_are_passed_to_run_one(make):
    runtime, queue, _ = make()
    wait_done(queue, queue.submit("https://a/1", "live", None, company="Acme", title="SDE"))
    wait_done(queue, queue.submit("https://a/2", "preview", None))
    items = [{"url": "https://b/1", "company": " Beta ", "title": "Backend"}, "https://b/2"]
    wait_done(queue, queue.submit_batch(items, "live", 10, None))
    assert runtime.names == [("https://a/1", "Acme", "SDE"), ("https://a/2", "", ""),
                             ("https://b/1", "Beta", "Backend"), ("https://b/2", "", "")]


def test_retry_pending_passes_the_parked_company_and_title(make):
    ready = [{"url": "https://a/r1", "title": "SDE", "company": "Acme", "site": "x"}]
    runtime, queue, _ = make(parked=ready)
    wait_done(queue, queue.retry_pending("live"))
    assert runtime.names == [("https://a/r1", "Acme", "SDE")]


@pytest.mark.parametrize("detail", ["SUBMIT WAS CLICKED but unconfirmed", "submit was clicked by the agent",
                                    "Browser closed mid-apply; check the site"])
def test_unconfirmed_marks_match_in_any_case(make, detail):
    urls = ["https://a/%d" % n for n in range(4)]
    bad = {"status": "error", "detail": detail}
    runtime, queue, _ = make(results={urls[0]: bad, urls[1]: bad})
    done = wait_done(queue, queue.submit_batch(urls, "live", 10, None))
    assert [r["status"] for r in done["results"]] == ["error", "error", "not_run", "not_run"]
