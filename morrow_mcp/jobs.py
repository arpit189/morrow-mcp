"""Background job queue: one worker thread runs applies and batches one at a time.

Every public method returns at once. Anything slow (loading Morrow, reading the ledger and
settings, driving Chrome) happens on the worker thread.
"""
import collections
import itertools
import json
import logging
import random
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

logger = logging.getLogger(__name__)

MAX_BATCH = 50
PREVIEW_PAUSE_S = (2.0, 4.0)
APPLIED = ("applied", "likely_applied")
# Details that mean Submit may have been clicked without a confirmation (matched in any case).
UNCONFIRMED = ("submit was clicked", "browser closed mid-apply")
STOP_AFTER_UNCONFIRMED = 2


def _item(raw) -> Optional[dict]:
    if isinstance(raw, str):
        raw = {"url": raw}
    if not isinstance(raw, dict) or not isinstance(raw.get("url"), str) or not raw["url"].strip():
        return None
    return {"url": raw["url"].strip(), "company": (raw.get("company") or "").strip(),
            "title": (raw.get("title") or "").strip()}


def _failure(url: str, exc: BaseException) -> dict:
    return {"status": "error", "url": url, "detail": "%s: %s" % (type(exc).__name__, exc)}


def _brief(rec: dict) -> dict:
    brief = {"id": rec["id"], "kind": rec["kind"]}
    if rec["kind"] == "open":
        brief["site"] = rec["site"]
        return brief
    brief["mode"] = rec["mode"]
    if rec["kind"] == "job":
        brief["url"] = rec["url"]
    else:
        brief["total"] = rec["total"]
    return brief


def _unconfirmed(result: dict) -> bool:
    detail = str(result.get("detail") or "").casefold()
    return result.get("status") == "error" and any(mark in detail for mark in UNCONFIRMED)


class JobQueue:
    def __init__(self, runtime, sleep: Callable[[float], None] = time.sleep):
        self.runtime = runtime
        self._sleep = sleep
        self._lock = threading.Lock()
        self._wake = threading.Condition(self._lock)
        self._records = {}
        self._waiting = collections.deque()
        self._pending = {}  # url -> id of the job or batch that has it queued or running
        self._counter = itertools.count(1)
        self._worker = None

    # -- public: all quick ---------------------------------------------------

    def submit(self, url: str, mode: str, resume_path: Optional[str], company: Optional[str] = None,
               title: Optional[str] = None) -> str:
        """Queue one apply. A URL already queued or running returns the existing job id."""
        url = (url or "").strip()
        with self._lock:
            if url in self._pending:
                return self._pending[url]
            rec = {"id": "j-%d" % next(self._counter), "kind": "job", "state": "queued", "url": url,
                   "mode": mode, "resume_path": resume_path, "result": None,
                   "company": (company or "").strip(), "title": (title or "").strip()}
            self._pending[url] = rec["id"]
            self._enqueue(rec)
            return rec["id"]

    def submit_open(self, site: str) -> str:
        with self._lock:
            rec = {"id": "j-%d" % next(self._counter), "kind": "open", "state": "queued", "site": site,
                   "result": None}
            self._enqueue(rec)
            return rec["id"]

    def submit_batch(self, items: list, mode: str, max_jobs: int, resume_path: Optional[str]) -> str:
        """Queue several applies. At most max_jobs (clamped to 1..50) run; the rest are not_run.
        URLs already queued or running (or repeated in this list) go to skipped_duplicates."""
        limit = max(1, min(MAX_BATCH, int(max_jobs)))
        with self._lock:
            rec = self._new_batch(mode, resume_path, limit)
            for raw in items or []:
                item = _item(raw)
                if item is None:
                    rec["results"].append({"status": "error", "url": "", "detail": "item has no url"})
                    continue
                self._admit(rec, item)
            self._clamp(rec)
            self._enqueue(rec)
            return rec["id"]

    def retry_pending(self, mode: str) -> str:
        """Queue a batch over the parked jobs whose questions are now answered.

        Those jobs are only known once the worker reads the parked store, so `total` starts at 0
        and is filled in when the batch begins to run. Batches are limited to 50 jobs here too."""
        with self._lock:
            rec = self._new_batch(mode, None, MAX_BATCH)
            rec["from_parked"] = True
            self._enqueue(rec)
            return rec["id"]

    def status(self, id: str) -> dict:
        with self._lock:
            rec = self._records.get(id)
            if rec is None:
                return {"id": id, "state": "unknown"}
            if rec["kind"] == "batch":
                return {"id": id, "state": rec["state"], "done": len(rec["results"]), "total": rec["total"],
                        "results": [dict(r) for r in rec["results"]],
                        "skipped_duplicates": [dict(d) for d in rec["skipped_duplicates"]]}
            return {"id": id, "state": rec["state"], "result": dict(rec["result"]) if rec["result"] else None}

    def active(self) -> dict:
        """What is running and what waits, in order: {"running": [...], "queued": [...]}."""
        with self._lock:
            running = [_brief(rec) for rec in self._records.values() if rec["state"] == "running"]
            queued = [_brief(self._records[id_]) for id_ in self._waiting]
            return {"running": running, "queued": queued}

    # -- bookkeeping (call with the lock held) -------------------------------

    def _new_batch(self, mode, resume_path, limit) -> dict:
        rec = {"id": "b-%d" % next(self._counter), "kind": "batch", "state": "queued", "mode": mode,
               "resume_path": resume_path, "limit": limit, "items": [], "extra": [], "results": [],
               "skipped_duplicates": [], "total": 0, "from_parked": False}
        return rec

    def _admit(self, rec, item) -> None:
        url = item["url"]
        if url in self._pending:
            rec["skipped_duplicates"].append({"url": url, "id": self._pending[url]})
            return
        self._pending[url] = rec["id"]
        rec["items"].append(item)

    def _clamp(self, rec) -> None:
        rec["extra"] = rec["items"][rec["limit"]:]
        rec["items"] = rec["items"][:rec["limit"]]
        for item in rec["extra"]:
            self._pending.pop(item["url"], None)
        rec["total"] = len(rec["results"]) + len(rec["items"]) + len(rec["extra"])

    def _enqueue(self, rec) -> None:
        self._records[rec["id"]] = rec
        self._waiting.append(rec["id"])
        if self._worker is None:
            self._worker = threading.Thread(target=self._work, name="morrow-mcp-jobs", daemon=True)
            self._worker.start()
        self._wake.notify()

    # -- the worker ----------------------------------------------------------

    def _work(self) -> None:
        while True:
            with self._lock:
                while not self._waiting:
                    self._wake.wait()
                rec = self._records[self._waiting.popleft()]
                rec["state"] = "running"
            try:
                if rec["kind"] == "batch":
                    self._run_batch(rec)
                else:
                    self._run_single(rec)
            except Exception:
                logger.exception("job %s crashed", rec["id"])
            finally:
                with self._lock:
                    rec["state"] = "done"
                    for url in [u for u, owner in self._pending.items() if owner == rec["id"]]:
                        del self._pending[url]

    def _call(self, fn, url: str, *args, **kwargs) -> dict:
        try:
            result = fn(*args, **kwargs)
        except Exception as exc:
            logger.exception("run for %s raised", url)
            return _failure(url, exc)
        result = dict(result) if isinstance(result, dict) else {"status": "error", "detail": repr(result)}
        result.setdefault("url", url)
        return result

    def _run_single(self, rec) -> None:
        if rec["kind"] == "open":
            result = self._call(self.runtime.open_page, rec["site"], rec["site"])
        else:
            result = self._call(self.runtime.run_one, rec["url"], rec["url"], rec["mode"], rec["resume_path"],
                                company=rec["company"], title=rec["title"])
        with self._lock:
            rec["result"] = result
        self._log(rec["id"], rec.get("mode"), result)

    def _run_batch(self, rec) -> None:
        live = rec["mode"] == "live"
        try:
            counts, bounds, max_per, key_of = self._prepare(rec, live)
        except Exception as exc:
            logger.exception("batch %s could not start", rec["id"])
            with self._lock:
                for item in rec["items"] + rec["extra"]:
                    rec["results"].append(_failure(item["url"], exc))
                rec["items"], rec["extra"] = [], []
            return
        applied = collections.Counter()
        unconfirmed = 0
        ran = False
        items = rec["items"]
        for index, item in enumerate(items):
            if unconfirmed >= STOP_AFTER_UNCONFIRMED:
                self._finish_rest(rec, items[index:], "stopped after unconfirmed submits")
                break
            key = key_of(item["company"]) if live and item["company"] else ""
            if key and counts.get(key, 0) + applied[key] >= max_per:
                self._add_result(rec, {"status": "skipped", "url": item["url"], "detail": "per-company cap"}, item)
                continue
            if ran:
                self._sleep(random.uniform(*bounds))
            result = self._call(self.runtime.run_one, item["url"], item["url"], rec["mode"], rec["resume_path"],
                                company=item["company"], title=item["title"])
            ran = True
            self._add_result(rec, result, item)
            self._log(rec["id"], rec["mode"], result)
            if key and result.get("status") in APPLIED:
                applied[key] += 1
            if _unconfirmed(result):
                unconfirmed += 1
        with self._lock:
            extra, rec["extra"] = rec["extra"], []
        for item in extra:
            self._add_result(rec, {"status": "not_run", "url": item["url"], "detail": "over the max_jobs limit"}, item)

    def _prepare(self, rec, live: bool):
        """Worker-side reads: load Morrow, the parked jobs, settings and the open count per company."""
        counts, max_per, bounds, key_of = {}, 0, PREVIEW_PAUSE_S, None
        needs_morrow = live or rec["from_parked"]
        if needs_morrow:
            self.runtime.ensure_loaded()
        if rec["from_parked"]:
            ready = self.runtime.parked.ready(self.runtime.engine.book, self.runtime.per_job.all(),
                                              self.runtime.injections.all())
            with self._lock:
                for job in ready:
                    item = _item(job)
                    if item is not None:
                        self._admit(rec, item)
                self._clamp(rec)
        if live:
            from common.ledger import company_key
            key_of = company_key
            settings = self.runtime.settings
            max_per = settings.max_per_company
            bounds = (settings.apply_delay_min_s, settings.apply_delay_max_s)
            if any(item["company"] for item in rec["items"]):
                counts = dict(self.runtime.ledger.open_per_company())
        return counts, bounds, max_per, key_of

    def _add_result(self, rec, result: dict, item: dict) -> None:
        with self._lock:
            rec["results"].append(result)
            if self._pending.get(item["url"]) == rec["id"]:  # not a newer job's entry
                del self._pending[item["url"]]

    def _finish_rest(self, rec, rest: list, detail: str) -> None:
        for item in rest:
            self._add_result(rec, {"status": "not_run", "url": item["url"], "detail": detail}, item)

    def _log(self, id_: str, mode, result: dict) -> None:
        """Append one line to user/mcp/runs.jsonl. Never raises."""
        try:
            path = self.runtime.user / "mcp" / "runs.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            line = {"ts": datetime.now(timezone.utc).isoformat(), "id": id_, "mode": mode, **result}
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, default=str) + "\n")
        except Exception:
            logger.exception("could not write runs.jsonl")
