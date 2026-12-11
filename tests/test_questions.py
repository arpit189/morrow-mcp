import json

import pytest

import morrow_mcp  # noqa: F401
from common.answers import AnswerBook

from morrow_mcp.questions import ParkedStore, approve_answer, install_capture

JOB_A = {"url": "https://x.com/a", "title": "Eng", "company": "A", "site": "lever"}
JOB_B = {"url": "https://x.com/b", "title": "Dev", "company": "B", "site": "greenhouse"}


def make_book(tmp_path, text=""):
    path = tmp_path / "answers.txt"
    path.write_text(text, encoding="utf-8")
    return AnswerBook(str(path))


def q(question="Notice period?", options=None):
    return {"question": question, "reason": "AI would write it", "options": options}


def test_capture_records_duplicate_blank(tmp_path):
    book = make_book(tmp_path, "# c\nQ: Notice period?\nA:\n")
    capture = install_capture(book)
    capture.start()
    assert book.add_blank("Notice period?", "why", ["30", "60"]) is False
    got = capture.stop()
    assert got == [{"question": "Notice period?", "reason": "why", "options": ["30", "60"]}]


def test_capture_only_between_start_and_stop(tmp_path):
    book = make_book(tmp_path)
    capture = install_capture(book)
    book.add_blank("Before?", "r")
    capture.start()
    assert book.add_blank("During?", "r", context={"title": "T", "company": "C"}) is True
    got = capture.stop()
    book.add_blank("After?", "r")
    assert [g["question"] for g in got] == ["During?"]
    assert capture.stop() == []
    assert "Before?" in book.blank_questions() and "After?" in book.blank_questions()


def test_store_maps_one_question_to_two_jobs(tmp_path):
    store = ParkedStore(tmp_path / "mcp" / "parked.json")
    assert store.pending() == []
    store.add(JOB_A, [q("Notice period?")])
    store.add(JOB_B, [q("notice  period ?")])
    pending = store.pending()
    assert len(pending) == 1
    assert [j["url"] for j in pending[0]["jobs"]] == [JOB_A["url"], JOB_B["url"]]
    assert ParkedStore(tmp_path / "mcp" / "parked.json").pending() == pending
    json.loads((tmp_path / "mcp" / "parked.json").read_text())


def test_ready_after_approval(tmp_path):
    book = make_book(tmp_path, "# c\nQ: Notice period?\nA:\n")
    store = ParkedStore(tmp_path / "parked.json")
    store.add(JOB_A, [q()])
    store.add(JOB_B, [q("notice  period ?")])
    assert store.ready(book, [], []) == []
    approve_answer(book, "Notice period?", "30 days", "2026-12-11")
    assert book.answer_for("Notice period?") == "30 days"
    assert [j["url"] for j in store.ready(book, [], [])] == [JOB_A["url"], JOB_B["url"]]
    store.clear_job(JOB_A["url"])
    assert [j["url"] for j in store.pending()[0]["jobs"]] == [JOB_B["url"]]
    store.clear_job(JOB_B["url"])
    assert store.pending() == []


def test_job_not_ready_until_every_question_answered(tmp_path):
    book = make_book(tmp_path, "Q: One?\nA:\n\nQ: Two?\nA:\n")
    store = ParkedStore(tmp_path / "parked.json")
    store.add(JOB_A, [q("One?"), q("Two?")])
    approve_answer(book, "One?", "yes", "2026-12-11")
    assert store.ready(book, [], []) == []
    approve_answer(book, "Two?", "no", "2026-12-11")
    assert len(store.ready(book, [], [])) == 1


def test_approved_answer_is_source_entry(tmp_path):
    book = make_book(tmp_path, "# c\nQ: Notice period?\nA:\n")
    approve_answer(book, "Notice period?", "30 days", "2026-12-11")
    assert (["Notice period?"], "30 days") in book.source_entries
    assert "Saved via morrow-mcp on 2026-12-11" in open(book.path).read()


def test_approve_new_question_appends_block(tmp_path):
    book = make_book(tmp_path, "Q: Other?\nA: x\n")
    approve_answer(book, "Current CTC?", "10 LPA", "2026-12-11")
    text = open(book.path).read()
    assert "\n# Saved via morrow-mcp on 2026-12-11\nQ: Current CTC?\nA: 10 LPA\n" in text
    assert book.answer_for("Current CTC?") == "10 LPA"
    assert (["Current CTC?"], "10 LPA") in book.source_entries


def test_approve_replaces_existing_answer(tmp_path):
    book = make_book(tmp_path, "# keep\nQ: Notice period?\nA: 60 days\nsecond line\n\nQ: Other?\nA: x\n")
    approve_answer(book, "Notice period?", "30 days", "2026-12-11")
    text = open(book.path).read()
    assert book.answer_for("Notice period?") == "30 days"
    assert "60 days" not in text and "second line" not in text
    assert "# keep" in text and "Q: Other?\nA: x" in text
    assert text.count("Q: Notice period?") == 1
    assert "# Saved via morrow-mcp on 2026-12-11" in text


def test_approve_fills_unfillable_blank(tmp_path):
    book = make_book(tmp_path, "Q: Notice period?\nA:\nstray text\n\nQ: Other?\nA: x\n")
    approve_answer(book, "Notice period?", "30 days", "2026-12-11")
    assert book.answer_for("Notice period?") == "30 days"
    assert "stray text" not in open(book.path).read()


def test_approve_raises_when_not_saved(tmp_path):
    import pytest
    book = make_book(tmp_path)
    book.reload = lambda: None
    with pytest.raises(RuntimeError, match="Notice period"):
        approve_answer(book, "Notice period?", "30 days", "2026-12-11")


def test_corrupt_store_moved_aside(tmp_path, caplog):
    path = tmp_path / "parked.json"
    path.write_text("{not json")
    store = ParkedStore(path)
    store.add(JOB_A, [q()])
    assert len(store.pending()) == 1
    aside = list(tmp_path.glob("parked.json.corrupt-*"))
    assert len(aside) == 1 and aside[0].read_text() == "{not json"
    assert "unreadable" in caplog.text


def test_split_separates_answered_from_unanswered(tmp_path):
    from morrow_mcp.questions import approve_answer
    book = AnswerBook(str(tmp_path / "answers.txt"))
    store = ParkedStore(tmp_path / "parked.json")
    job = {"url": "https://a/1", "title": "", "company": "", "site": "x"}
    store.add(job, [{"question": "Notice period?", "reason": "r", "options": None},
                    {"question": "Expected CTC?", "reason": "r", "options": None}])
    approve_answer(book, "Notice period?", "Immediate", "2026-12-11")
    waiting, answered = store.split(book, [], [])
    assert [e["question"] for e in waiting] == ["Expected CTC?"]
    assert [e["question"] for e in answered] == ["Notice period?"]
    assert answered[0]["jobs"] == [job]


# -- answers written for one job (I4) and the answer they replaced (I7) ----------

def test_approve_returns_the_answer_it_replaced(tmp_path):
    book = make_book(tmp_path, "Q: Notice period?\nA: 60 days\n\nQ: Blank one?\nA:\n")
    assert approve_answer(book, "Notice period?", "30 days", "2026-12-11") == "60 days"
    assert approve_answer(book, "Blank one?", "Yes", "2026-12-11") is None
    assert approve_answer(book, "Brand new?", "No", "2026-12-11") is None


# -- a per-job answer lives in per_job.json and reaches only its own job's run (I4) --

COVER = "Why are you interested in this role?"


def test_a_per_job_answer_readies_only_its_own_job(tmp_path):
    from morrow_mcp.questions import PerJobAnswers
    book = make_book(tmp_path, "# c\nQ: %s\nA:\n" % COVER)
    store = ParkedStore(tmp_path / "parked.json")
    store.add(JOB_A, [q(COVER)])
    store.add(JOB_B, [q(COVER)])
    claims = PerJobAnswers(tmp_path / "per_job.json")
    claims.claim(COVER, "A builds X.", JOB_A["url"])
    assert [j["url"] for j in store.ready(book, claims.all(), [])] == [JOB_A["url"]]
    waiting, answered = store.split(book, claims.all(), [])
    assert [(e["question"], [j["url"] for j in e["jobs"]]) for e in answered] == [(COVER, [JOB_A["url"]])]
    assert [(e["question"], [j["url"] for j in e["jobs"]]) for e in waiting] == [(COVER, [JOB_B["url"]])]
    claims.claim(COVER, "B does Y.", JOB_B["url"])
    assert [j["url"] for j in store.ready(book, claims.all(), [])] == [JOB_A["url"], JOB_B["url"]]
    waiting, answered = store.split(book, claims.all(), [])
    assert waiting == [] and [len(e["jobs"]) for e in answered] == [2]


def test_a_job_is_ready_only_when_every_question_is_answered_ordinarily_or_for_it(tmp_path):
    from morrow_mcp.questions import PerJobAnswers
    book = make_book(tmp_path)
    store = ParkedStore(tmp_path / "parked.json")
    store.add(JOB_A, [q(COVER), q("Notice period?")])
    claims = PerJobAnswers(tmp_path / "per_job.json")
    claims.claim(COVER, "A builds X.", JOB_A["url"])
    assert store.ready(book, claims.all(), []) == []
    approve_answer(book, "Notice period?", "30 days", "2026-12-11")
    assert [j["url"] for j in store.ready(book, claims.all(), [])] == [JOB_A["url"]]


def test_per_job_store_holds_one_answer_per_job_and_question(tmp_path):
    from morrow_mcp.questions import PerJobAnswers
    store = PerJobAnswers(tmp_path / "per_job.json")
    assert store.claim("Cover letter", "draft A", "https://a/1", "2026-12-11") is None
    assert store.claim("cover letter?", "draft A2", "https://a/1") == "draft A"  # same job: replaced
    assert store.claim("Cover Letter", "draft B", "https://b/2") is None  # another job: its own answer
    assert [(e["question"], e["answer"]) for e in store.for_job("https://a/1")] == [("cover letter?", "draft A2")]
    assert [(e["question"], e["answer"]) for e in store.for_job("https://b/2")] == [("Cover Letter", "draft B")]
    assert len(store.all()) == 2
    store.drop("https://a/1", "Cover letter", answer="an older draft")  # not the answer it holds: kept
    assert len(store.for_job("https://a/1")) == 1
    store.drop("https://a/1", "Cover letter", answer="draft A2")
    assert store.for_job("https://a/1") == [] and len(store.for_job("https://b/2")) == 1
    store.drop("https://b/2", "COVER LETTER")
    assert json.loads((tmp_path / "per_job.json").read_text()) == {"answers": []}


def test_inject_answer_puts_it_in_place_without_a_note_and_reports_what_it_replaced(tmp_path):
    from morrow_mcp.questions import inject_answer
    text = "# keep\nQ: %s\nA:\n\nQ: Notice period?\nA: 60 days\n" % COVER
    book = make_book(tmp_path, text)
    seen = []
    assert inject_answer(book.path, COVER, "A  builds X.", seen.append) == ""
    assert inject_answer(book.path, "Notice period?", "30 days", seen.append) == "60 days"
    assert [undo["previous"] for undo in seen] == ["", "60 days"]
    assert open(book.path).read() == "# keep\nQ: %s\nA: A builds X.\n\nQ: Notice period?\nA: 30 days\n" % COVER
    assert AnswerBook(book.path).answer_for(COVER) == "A builds X."


def test_inject_answer_appends_a_question_the_file_does_not_have(tmp_path):
    from morrow_mcp.questions import inject_answer
    book = make_book(tmp_path, "Q: Other?\nA: x\n")
    assert inject_answer(book.path, COVER, "A builds X.", lambda previous: None) == ""
    assert AnswerBook(book.path).answer_for(COVER) == "A builds X."
    assert AnswerBook(book.path).answer_for("Other?") == "x"


def test_inject_answer_persists_before_it_writes(tmp_path):
    from morrow_mcp.questions import inject_answer
    book = make_book(tmp_path, "Q: %s\nA:\n" % COVER)

    def before_write(previous):
        assert "A builds X." not in open(book.path).read()
        raise OSError("disk full")

    import pytest
    with pytest.raises(OSError):
        inject_answer(book.path, COVER, "A builds X.", before_write)
    assert open(book.path).read() == "Q: %s\nA:\n" % COVER


def test_restore_answer_puts_back_the_blank_byte_for_byte(tmp_path):
    from common.assist import fill_answer
    from morrow_mcp.questions import inject_answer, restore_answer
    text = "Q: Other?\nA: x\n\n# asked by Morrow\nQ: %s\nA:\n" % COVER
    book = make_book(tmp_path, text)
    inject_answer(book.path, COVER, "A builds X.", lambda previous: None)
    assert restore_answer(book.path, COVER, "A builds X.", "")
    assert open(book.path).read() == text  # Morrow's blank again: an empty A:
    fresh = AnswerBook(book.path)
    assert fresh.answer_for(COVER) is None and COVER in fresh.blank_questions()
    assert fill_answer(text, COVER, "B does Y.", "n") is not None  # fillable again


def test_restore_answer_puts_back_the_earlier_ordinary_answer(tmp_path):
    from morrow_mcp.questions import inject_answer, restore_answer
    book = make_book(tmp_path, "Q: %s\nA: I like the product.\n" % COVER)
    previous = inject_answer(book.path, COVER, "A builds X.", lambda previous: None)
    assert restore_answer(book.path, COVER, "A builds X.", previous)
    assert AnswerBook(book.path).answer_for(COVER) == "I like the product."
    assert "A builds X." not in open(book.path).read()


def test_restore_answer_leaves_an_answer_changed_since(tmp_path):
    from morrow_mcp.questions import restore_answer
    book = make_book(tmp_path, "Q: Cover letter\nA: the person's own text\n")
    assert not restore_answer(book.path, "Cover letter", "the per-job draft", "")
    assert AnswerBook(book.path).answer_for("Cover letter") == "the person's own text"


def test_restore_answer_of_a_question_with_no_block_changes_nothing(tmp_path):
    from morrow_mcp.questions import restore_answer
    book = make_book(tmp_path, "Q: Other?\nA: x\n")
    assert not restore_answer(book.path, COVER, "A builds X.", "")
    assert open(book.path).read() == "Q: Other?\nA: x\n"


def test_injection_log_keeps_one_record_per_job_and_question(tmp_path):
    from morrow_mcp.questions import Injections
    log = Injections(tmp_path / "mcp" / "injected.json")
    assert log.all() == []
    first = {"path": "p", "question": COVER, "injected": "A builds X.", "previous": "", "job_url": "https://a/1"}
    log.add(first)
    log.add(dict(first, previous="old"))  # same job and question: replaced
    log.add(dict(first, job_url="https://b/2"))
    assert [(r["job_url"], r["previous"]) for r in log.all()] == [("https://a/1", "old"), ("https://b/2", "")]
    log.discard(first)
    assert [r["job_url"] for r in Injections(tmp_path / "mcp" / "injected.json").all()] == ["https://b/2"]


# -- round 1: an injected answer counts for no other job; exact restores ----------

PYTHON = "How many years of Python experience do you have?"


def _inject_for(book, question, answer, job_url):
    """inject_answer as the runtime calls it: the record of what to put back, kept first."""
    from morrow_mcp.questions import inject_answer
    records = []
    inject_answer(book.path, question, answer, lambda undo: records.append(
        dict(undo, path=book.path, question=question, injected=answer, job_url=job_url)))
    return records


def _restore(record):
    from morrow_mcp.questions import restore_answer
    return restore_answer(record["path"], record["question"], record["injected"], record["previous"],
                          record["previous_lines"], record["appended"])


@pytest.mark.parametrize("text, b_ready", [("Q: %s\nA:\n" % COVER, False),
                                           ("Q: %s\nA: I like the product.\n" % COVER, True),
                                           ("Q: Other?\nA: x\n", False)])
def test_another_jobs_injected_answer_readies_no_other_job(tmp_path, text, b_ready):
    from morrow_mcp.questions import PerJobAnswers
    book = make_book(tmp_path, text)
    store = ParkedStore(tmp_path / "parked.json")
    store.add(JOB_A, [q(COVER)])
    store.add(JOB_B, [q(COVER)])
    claims = PerJobAnswers(tmp_path / "per_job.json")
    claims.claim(COVER, "A builds X.", JOB_A["url"])
    injected = _inject_for(book, COVER, "A builds X.", JOB_A["url"])
    assert book.answer_for(COVER) == "A builds X."  # what the running job's form is filled from
    expected = [JOB_A["url"], JOB_B["url"]] if b_ready else [JOB_A["url"]]
    assert [j["url"] for j in store.ready(book, claims.all(), injected)] == expected
    waiting, answered = store.split(book, claims.all(), injected)
    assert [[j["url"] for j in e["jobs"]] for e in answered] == [expected]
    assert [[j["url"] for j in e["jobs"]] for e in waiting] == ([] if b_ready else [[JOB_B["url"]]])
    assert not list(tmp_path.glob("morrow-mcp-scratch-*"))  # the scratch copy is gone


def test_an_injected_answer_readies_no_job_by_a_reworded_question(tmp_path):
    book = make_book(tmp_path)
    store = ParkedStore(tmp_path / "parked.json")
    store.add(JOB_B, [q("Years of experience in Python?")])
    injected = _inject_for(book, PYTHON, "5", JOB_A["url"])
    assert book.answer_for("Years of experience in Python?") == "5"  # Morrow's semantic match
    assert store.ready(book, [], injected) == []
    waiting, answered = store.split(book, [], injected)
    assert answered == [] and len(waiting) == 1


def test_a_record_whose_answer_changed_since_is_not_undone_in_the_view(tmp_path):
    book = make_book(tmp_path, "Q: %s\nA:\n" % COVER)
    store = ParkedStore(tmp_path / "parked.json")
    store.add(JOB_B, [q(COVER)])
    injected = _inject_for(book, COVER, "A builds X.", JOB_A["url"])
    approve_answer(book, COVER, "I like the product.", "2026-12-11")  # the person's own, saved meanwhile
    assert [j["url"] for j in store.ready(book, [], injected)] == [JOB_B["url"]]


def test_bank_answer_reads_past_an_injection(tmp_path):
    from morrow_mcp.questions import bank_answer
    book = make_book(tmp_path, "Q: %s\nA: I like the product.\n" % COVER)
    injected = _inject_for(book, COVER, "A builds X.", JOB_A["url"])
    assert bank_answer(book.path, COVER, injected) == "I like the product."
    assert bank_answer(book.path, COVER, []) == "A builds X."
    assert bank_answer(book.path, "Unknown?", injected) is None


def test_restore_puts_back_a_multi_line_answer_exactly(tmp_path):
    text = "# keep\nQ: %s\nA: line one\nline two\n# inside\n\nQ: Other?\nA: x\n" % COVER
    book = make_book(tmp_path, text)
    [record] = _inject_for(book, COVER, "A builds X.", JOB_A["url"])
    assert record["previous"] == "line one line two"
    assert AnswerBook(book.path).answer_for(COVER) == "A builds X."
    assert _restore(record)
    assert open(book.path).read() == text


def test_restore_takes_out_a_block_it_appended(tmp_path):
    text = "Q: Other?\nA: x\n"
    book = make_book(tmp_path, text)
    [record] = _inject_for(book, COVER, "A builds X.", JOB_A["url"])
    assert record["appended"] is True
    assert _restore(record)
    assert open(book.path).read() == text
    assert COVER not in AnswerBook(book.path).blank_questions()


def test_taking_out_an_appended_block_keeps_the_semantic_match_it_hid(tmp_path):
    book = make_book(tmp_path, "Q: %s\nA: 5\n" % PYTHON)
    [record] = _inject_for(book, "Years of experience in Python?", "6", JOB_A["url"])
    assert AnswerBook(book.path).answer_for("Years of experience in Python?") == "6"
    assert _restore(record)
    assert AnswerBook(book.path).answer_for("Years of experience in Python?") == "5"


def test_an_appended_block_changed_since_is_kept(tmp_path):
    book = make_book(tmp_path, "Q: Other?\nA: x\n")
    [record] = _inject_for(book, COVER, "A builds X.", JOB_A["url"])
    approve_answer(book, COVER, "I like the product.", "2026-12-11")
    assert not _restore(record)
    assert AnswerBook(book.path).answer_for(COVER) == "I like the product."


# -- round 2: Morrow's own learned markers written during the run survive the restore --

LEARNED = "Notice period?"


def _learn_during_the_run(book_path, question=LEARNED, answer="30 days"):
    """What Morrow's engine does mid-form: save an AI answer with its learned marker."""
    engine_book = AnswerBook(book_path)
    engine_book.profile_fingerprint = "f1"
    assert engine_book.save_learned(question, answer, "learned during the run")


def _is_learned(book_path, question=LEARNED, answer="30 days"):
    book = AnswerBook(book_path)
    book.profile_fingerprint = "f1"
    text = open(book_path).read()
    return ("# Morrow learned: " in text and ([question], answer) not in book.source_entries
            and book.answer_for(question) == answer)


@pytest.mark.parametrize("text", [
    "Q: %s\nA:\n\nQ: %s\nA:\n" % (LEARNED, COVER),  # the injected block is a blank, last in the file
    "Q: %s\nA:\n\nQ: %s\nA: line one\nline two\n# inside\n" % (LEARNED, COVER),  # a multi-line one, last
    "Q: %s\nA:\n" % LEARNED,  # no block: the injection appends one, last
])
def test_a_learned_marker_written_during_the_run_survives_the_restore(tmp_path, text):
    book = make_book(tmp_path, text)
    [record] = _inject_for(book, COVER, "A builds X.", JOB_A["url"])
    _learn_during_the_run(book.path)
    assert _is_learned(book.path)
    assert _restore(record)
    assert _is_learned(book.path)  # still an AI answer, never a user-written fact
    after = open(book.path).read()
    assert "A builds X." not in after and "Put in by morrow-mcp" not in after
    assert AnswerBook(book.path).answer_for(COVER) == (None if "line one" not in text else "line one line two")
    if "line one" in text:
        assert "A: line one\nline two\n# inside\n" in after


def test_the_bank_view_keeps_a_learned_marker_too(tmp_path):
    from morrow_mcp.questions import _undone
    book = make_book(tmp_path, "Q: %s\nA:\n\nQ: %s\nA:\n" % (LEARNED, COVER))
    injected = _inject_for(book, COVER, "A builds X.", JOB_A["url"])
    _learn_during_the_run(book.path)
    view = tmp_path / "view.txt"
    view.write_text(_undone(open(book.path).read(), injected), encoding="utf-8")
    assert _is_learned(str(view))
