"""Questions Morrow left blank, tracked per job, and answers saved for them."""
import contextlib
import json
import logging
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import morrow_mcp  # noqa: F401  (puts Morrow on sys.path)
from common.answers import AnswerBook, _question_key, parse_answers
from common.assist import fill_answer
from common.shared_files import atomic_write_text, locked_file

logger = logging.getLogger(__name__)


class Capture:
    """Records every add_blank call (even a duplicate) between start and stop."""

    def __init__(self):
        self._items = None

    def start(self) -> None:
        self._items = []

    def stop(self) -> list:
        items, self._items = self._items or [], None
        return items

    def record(self, question, reason, options) -> None:
        if self._items is not None:
            self._items.append({"question": question, "reason": reason,
                                "options": list(options) if options else options})


def install_capture(book: AnswerBook) -> Capture:
    capture = Capture()
    original = book.add_blank

    def add_blank(question, reason, options=None, context=None):
        capture.record(question, reason, options)
        return original(question, reason, options, context)

    book.add_blank = add_blank
    return capture


def _aside(path: Path, what: str) -> None:
    aside = path.with_name("%s.corrupt-%s" % (path.name, datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")))
    path.replace(aside)
    logger.warning("%s was unreadable; moved it to %s", what, aside)


class ParkedStore:
    """parked.json: {"questions": {key: {question, options, reason, jobs: [job]}}}."""

    def __init__(self, path):
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            return {}
        try:
            return json.loads(text)["questions"]
        except (ValueError, KeyError, TypeError):
            _aside(self.path, "parked.json")
            return {}

    def _save(self, questions: dict) -> None:
        atomic_write_text(self.path, json.dumps({"questions": questions}, indent=2, ensure_ascii=False) + "\n")

    def add(self, job: dict, questions: list) -> None:
        with locked_file(self.path):
            data = self._load()
            for item in questions:
                key = _question_key(item["question"])
                entry = data.setdefault(key, {"question": item["question"], "options": item.get("options"),
                                              "reason": item.get("reason", ""), "jobs": []})
                if all(known["url"] != job["url"] for known in entry["jobs"]):
                    entry["jobs"].append(dict(job))
            self._save(data)

    def pending(self) -> list:
        return list(self._load().values())

    @contextlib.contextmanager
    def _bank(self, book: AnswerBook, injected: list):
        """The book to read ordinary answers from: `book`, or, while a per-job answer is injected for a
        run (or a failed restore left one), a private copy of answers.txt without it, in a scratch
        folder next to parked.json that is removed after. So no injected answer, by exact key or by
        Morrow's semantic match, ever counts for a job; its own job counts by its claim."""
        if injected:
            text = _read(book.path)
            undone = _undone(text, injected)
            if undone != text:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix=SCRATCH_PREFIX, dir=self.path.parent) as scratch:
                    copy = Path(scratch) / "answers.txt"
                    copy.write_text(undone, encoding="utf-8")
                    view = AnswerBook(str(copy))
                    view.profile_fingerprint = book.profile_fingerprint
                    yield view
                return
        yield book

    def split(self, book: AnswerBook, claims: list, injected: list) -> tuple:
        """(entries still unanswered, entries answered and waiting for a retry), per job, by the same
        check ready() uses. An entry answered for some of its jobs only (by their own per-job answers)
        is in both lists, each listing just its own jobs."""
        waiting, answered = [], []
        claimed = _claimed(claims)
        with self._bank(book, injected) as bank:
            for entry in self._load().values():
                ordinary = bank.answer_for(entry["question"], entry.get("options")) is not None
                if not entry["jobs"]:
                    (answered if ordinary else waiting).append(entry)
                    continue
                key = _question_key(entry["question"])
                done = [job for job in entry["jobs"] if ordinary or (key, job["url"]) in claimed]
                left = [job for job in entry["jobs"] if not (ordinary or (key, job["url"]) in claimed)]
                if done:
                    answered.append(dict(entry, jobs=done))
                if left:
                    waiting.append(dict(entry, jobs=left))
        return waiting, answered

    def ready(self, book: AnswerBook, claims: list, injected: list) -> list:
        """Jobs whose every parked question now has an answer for them: an ordinary answer in the
        book, or a per-job answer (from `claims`, PerJobAnswers.all()) written for that job. Answers
        injected for a run right now (`injected`, Injections.all()) do not count as ordinary ones."""
        data = self._load()
        claimed = _claimed(claims)
        jobs, blocked = {}, set()
        with self._bank(book, injected) as bank:
            for entry in data.values():
                ordinary = bank.answer_for(entry["question"], entry.get("options")) is not None
                key = _question_key(entry["question"])
                for job in entry["jobs"]:
                    jobs.setdefault(job["url"], job)
                    if not (ordinary or (key, job["url"]) in claimed):
                        blocked.add(job["url"])
        return [job for url, job in jobs.items() if url not in blocked]

    def clear_job(self, url: str) -> None:
        with locked_file(self.path):
            data = self._load()
            for key in list(data):
                data[key]["jobs"] = [job for job in data[key]["jobs"] if job["url"] != url]
                if not data[key]["jobs"]:
                    del data[key]
            self._save(data)


def _claimed(claims: list) -> set:
    return {(_question_key(item["question"]), item["job_url"]) for item in claims}


def _same(one: str, other: str) -> bool:
    return " ".join(one.split()) == " ".join(other.split())


class _JsonList:
    """A list of records in one JSON file under one key; atomic writes, a corrupt file moved aside."""

    def __init__(self, path, key: str):
        self.path = Path(path)
        self._key = key

    def _load(self) -> list:
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            return []
        try:
            items = json.loads(text)[self._key]
            if not isinstance(items, list):
                raise TypeError("%s is not a list" % self._key)
            return items
        except (ValueError, KeyError, TypeError):
            _aside(self.path, self.path.name)
            return []

    def _save(self, items: list) -> None:
        atomic_write_text(self.path, json.dumps({self._key: items}, indent=2, ensure_ascii=False) + "\n")

    def all(self) -> list:
        return [dict(item) for item in self._load()]

    def _remove(self, match) -> None:
        with locked_file(self.path):
            items = self._load()
            kept = [item for item in items if not match(item)]
            if len(kept) != len(items) or not self.path.exists():
                self._save(kept)


class PerJobAnswers(_JsonList):
    """per_job.json: {"answers": [{question, answer, job_url, saved_on}]}, answers written for one job.

    They never sit in answers.txt between runs: the runtime puts a job's own answers in place only
    while that job runs, and puts back what was there after. So each job can have its own answer to
    the same question, and no other company is ever sent it. A job's live run uses them up.
    Morrow's own bots and dashboard share answers.txt but do not take morrow-mcp's Chrome lock, so do
    not run them while morrow-mcp is applying: they could read a job's answer while it is in place.
    """

    def __init__(self, path):
        super().__init__(path, "answers")

    def claim(self, question: str, answer: str, job_url: str, today: str = "") -> Optional[str]:
        """Record the answer as written for job_url, replacing that job's earlier answer to the same
        question (returned; None when it had none). Other jobs' answers are left as they are."""
        key = _question_key(question)
        previous = None
        with locked_file(self.path):
            answers = self._load()
            kept = []
            for item in answers:
                if _question_key(item["question"]) == key and item["job_url"] == job_url:
                    previous = item["answer"]
                else:
                    kept.append(item)
            kept.append({"question": question, "answer": answer, "job_url": job_url, "saved_on": today})
            self._save(kept)
        return previous

    def for_job(self, job_url: str) -> list:
        return [dict(item) for item in self._load() if item["job_url"] == job_url]

    def drop(self, job_url: str, question: str, answer: Optional[str] = None) -> None:
        """Forget the job's answer to the question; when `answer` is given, only if it is still that one."""
        key = _question_key(question)
        self._remove(lambda item: item["job_url"] == job_url and _question_key(item["question"]) == key
                     and (answer is None or _same(item["answer"], answer)))


class Injections(_JsonList):
    """injected.json: {"injected": [{path, question, injected, previous, job_url}]}, the per-job answers
    in answers.txt right now and what each replaced ("" for a blank). Written before the answer is,
    so a process that dies mid-run leaves enough to put the file back on its next start."""

    def __init__(self, path):
        super().__init__(path, "injected")

    def add(self, record: dict) -> None:
        """Keep the record, replacing one for the same job and question."""
        with locked_file(self.path):
            items = [item for item in self._load() if not same_injection(item, record)]
            items.append(dict(record))
            self._save(items)

    def discard(self, record: dict) -> None:
        self._remove(lambda item: same_injection(item, record))


def same_injection(one: dict, other: dict) -> bool:
    """Whether two injection records are for the same job and question."""
    return one["job_url"] == other["job_url"] and _question_key(one["question"]) == _question_key(other["question"])


def _exact_answer(text: str, question: str) -> Optional[str]:
    """The answer of the first block whose Q: is this question, the one approve_answer replaces;
    None when there is no such block or its answer is blank."""
    wanted = _question_key(question)
    for questions, answer in parse_answers(text):
        if any(_question_key(q) == wanted for q in questions):
            return answer or None
    return None


def _find_block(lines: list, question: str) -> Optional[tuple]:
    """(start, answer_at, end) of the first block whose Q: is this question: its first Q: line, its A:
    line (or where one goes), and the line after its answer (answer_at when it has no A:). None if
    there is no such block."""
    wanted = _question_key(question)
    for index, line in enumerate(lines):
        if not (line.strip().upper().startswith("Q:") and _question_key(line.strip()[2:]) == wanted):
            continue
        start = index
        while start > 0 and lines[start - 1].strip().upper().startswith("Q:"):
            start -= 1
        cursor = index + 1
        while cursor < len(lines) and (lines[cursor].strip().upper().startswith("Q:")
                                       or lines[cursor].lstrip().startswith("#")):
            cursor += 1
        end = cursor
        if cursor < len(lines) and lines[cursor].strip().upper().startswith("A:"):
            end = cursor + 1
            while end < len(lines) and lines[end].strip() and not lines[end].strip().upper().startswith("Q:"):
                end += 1
        return start, cursor, end
    return None


def _joined(lines: list) -> str:
    return "\n".join(lines) + "\n" if lines else ""


def _replace_answer(text: str, question: str, answer: str, note: Optional[str]):
    """Replace the answer of the first block whose Q: matches, keeping its other lines; `note`, when
    given, goes above the block."""
    lines = text.splitlines()
    block = _find_block(lines, question)
    if block is None:
        return None
    start, cursor, end = block
    kept = [l for l in lines[cursor + 1:end] if l.lstrip().startswith("#")]
    lines[cursor:end] = [_answer_line(answer)] + kept
    if note:
        lines.insert(start, "# %s" % note)
    return _joined(lines)


def _answer_line(answer: str) -> str:
    return "A: %s" % answer if answer else "A:"  # an empty "A:" is Morrow's blank (add_blank writes it)


def approve_answer(book: AnswerBook, question: str, answer: str, today: str) -> Optional[str]:
    """Save an answer so Morrow treats it as the user's own (no answer_learning metadata).

    The latest approved answer wins: an existing answer, or a blank fill_answer can't fill,
    is replaced in place. Returns the answer it replaced, or None.
    """
    question, answer = " ".join(question.split()), " ".join(answer.split())
    note = "Saved via morrow-mcp on %s" % today
    with locked_file(book.path) as path:
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        previous = _exact_answer(text, question)
        updated = fill_answer(text, question, answer, note)
        if updated is None:
            updated = _replace_answer(text, question, answer, note)
        if updated is None:
            updated = text + "\n# %s\nQ: %s\nA: %s\n" % (note, question, answer)
        atomic_write_text(path, updated)
    book.reload()
    if book.answer_for(question) != answer:
        raise RuntimeError("Could not save the answer for: %s" % question)
    return previous


APPENDED_NOTE = "# Put in by morrow-mcp for one job's run only; taken out again after it"
# Scratch folders (copies of answers.txt) are made under user/mcp with this prefix and removed after use.
SCRATCH_PREFIX = "morrow-mcp-scratch-"


def inject_answer(path, question: str, answer: str, before_write) -> str:
    """Put a per-job answer in answers.txt for its own job's run; restore_answer takes it out again.

    Under the same lock and atomic write approve_answer uses, `before_write(undo)` is called before
    anything is written, so the caller can record first how to put the file back. undo is
    {"previous": the answer replaced ("" for a blank or no block), "previous_lines": the block's A: and
    continuation lines as they were (None when there was no block), "appended": whether a new block is
    added}. No note is added to an existing block, so restoring leaves the file as it was. Returns
    undo["previous"]. Raises if Morrow would not then find the answer (what was written stays
    recorded, so it can still be put back)."""
    question, answer = " ".join(question.split()), " ".join(answer.split())
    with locked_file(path) as locked:
        text = locked.read_text(encoding="utf-8") if locked.exists() else ""
        lines = text.splitlines()
        block = _find_block(lines, question)
        if block is not None:
            undo = {"previous": _exact_answer(text, question) or "", "previous_lines": lines[block[1]:block[2]],
                    "appended": False}
            updated = _replace_answer(text, question, answer, None)
        else:
            undo = {"previous": "", "previous_lines": None, "appended": True}
            gap = "" if not text or text.endswith("\n") else "\n"
            updated = text + gap + "\n%s\nQ: %s\nA: %s\n" % (APPENDED_NOTE, question, answer)
        before_write(undo)
        atomic_write_text(locked, updated)
    if AnswerBook(str(path)).answer_for(question) != answer:
        raise RuntimeError("Could not put in the answer for: %s" % question)
    return undo["previous"]


def undo_text(text: str, question: str, expected: str, previous: str, previous_lines: Optional[list] = None,
              appended: bool = False) -> Optional[str]:
    """`text` with one injection undone, or None when the question's answer is no longer `expected`
    (changed since, or gone). A block inject_answer appended is taken out; otherwise the block's A:
    and continuation lines go back exactly as they were (`previous_lines`), or, for a record without
    them, `previous` on one A: line ("" is Morrow's blank, an empty A:). Either way every # line that
    appeared in the block during the run (such as Morrow's "# Morrow learned:" markers) is kept."""
    current = _exact_answer(text, question)
    if current is None or not _same(current, expected):
        return None
    lines = text.splitlines()
    block = _find_block(lines, question)
    if block is None:
        return None
    start, cursor, end = block
    if appended:
        # Every # line in the block was added during the run (Morrow's "# Morrow learned:" markers land
        # under the last block's A:): keep them, where Morrow's own save_learned would have put them.
        kept = [line for line in lines[start:end] if _comment(line)]
        if start > 0 and lines[start - 1].strip() == APPENDED_NOTE:
            start -= 1
        if start > 0 and not lines[start - 1].strip():
            start -= 1
        lines[start:end] = kept
        return _joined(lines)
    if previous_lines is None:
        return _replace_answer(text, question, " ".join(previous.split()), None)
    # # lines under the A: that were not there before the injection were added during the run: keep
    # them under the restored answer. Morrow matches its markers by question and answer, not place.
    before = [line for line in previous_lines if _comment(line)]
    added = []
    for line in lines[cursor + 1:end]:
        if not _comment(line):
            continue
        if line in before:
            before.remove(line)
        else:
            added.append(line)
    lines[cursor:end] = list(previous_lines) + added
    return _joined(lines)


def _comment(line: str) -> bool:
    return line.lstrip().startswith("#")


def restore_answer(path, question: str, expected: str, previous: str, previous_lines: Optional[list] = None,
                   appended: bool = False) -> bool:
    """Undo one injection in answers.txt (see undo_text) if the question's answer is still `expected`;
    the same locked, atomic write approve_answer uses. False when the answer has changed since (it is
    the person's now) or is gone. Raises if the file does not then read as it did before.

    One rare case is not told apart: if, during the run, the person saves as their own answer exactly
    the text that was injected, it still reads as the injected answer and is put back too."""
    with locked_file(path) as locked:
        text = locked.read_text(encoding="utf-8") if locked.exists() else ""
        updated = undo_text(text, question, expected, previous, previous_lines, appended)
        if updated is None:
            return False
        if updated != text:
            atomic_write_text(locked, updated)
    after = _exact_answer(Path(path).read_text(encoding="utf-8"), question)
    if appended:
        back = after is None or not _same(after, expected)
    elif previous:
        back = after is not None and _same(after, previous)
    else:
        back = AnswerBook(str(path)).answer_for(question) is None
    if not back:
        raise RuntimeError("Could not put back the answer for: %s" % question)
    return True


def _undone(text: str, injected: list) -> str:
    """answers.txt as it is without the per-job answers injected now (records still in place)."""
    for record in reversed(list(injected)):
        undone = undo_text(text, record["question"], record["injected"], record["previous"],
                           record.get("previous_lines"), record.get("appended", False))
        if undone is not None:
            text = undone
    return text


def _read(path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def bank_answer(path, question: str, injected: list) -> Optional[str]:
    """The answer the bank holds for the question (its first block, the one approve_answer replaces),
    read past any per-job answer injected for a running job (`injected`: Injections.all()). None when
    there is none or it is blank."""
    return _exact_answer(_undone(_read(path), injected), " ".join(question.split()))


def injected_value(question: str, value: Optional[str], injected: list) -> Optional[str]:
    """`value`, an answer approve_answer just replaced, or, when that was a per-job answer injected for
    a run, the bank's own answer it stood in for (None for a blank)."""
    if value is None:
        return None
    key = _question_key(question)
    for record in injected:
        if _question_key(record["question"]) == key and _same(record["injected"], value):
            return record["previous"] or None
    return value
