"""Checks the real Morrow config (.env, profile.yaml, answers.txt) the server applies with.

Skipped unless MORROW_LIVE_CONFIG=1. Holds no personal data: personal fields are checked
for shape only (an email is set, the resume sits in user/resume), never for their value.
Run it the way the app registrations run Morrow, with LLM_BACKEND set in the environment:

    MORROW_LIVE_CONFIG=1 LLM_BACKEND=claude-cli python -m pytest tests/test_live_config.py -q
"""
import os
import re
import shutil
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("MORROW_LIVE_CONFIG") != "1",
    reason="checks the real Morrow config; set MORROW_LIVE_CONFIG=1",
)

import morrow_mcp  # noqa: E402  (puts Morrow on sys.path)
from common import config, guardrails, profile as profile_module  # noqa: E402
from common.answers import PER_JOB, AnswerBook, answers_file_path, match_option  # noqa: E402

ROOT = morrow_mcp.MORROW_ROOT
USER = ROOT / "user"

EXCLUDE_TITLES = ["Senior", "Sr", "Lead", "Staff", "Principal", "Head", "Architect"]

# Generic screening wording that must be answered from answers.txt before any AI step.
PHRASINGS = [
    "Notice period",
    "How soon can you join?",
    "Are you an immediate joiner?",
    "Expected CTC (in LPA)",
    "Expected salary",
    "Current CTC",
    "Total years of experience",
    "Years of experience in Python",
    "Are you willing to relocate?",
    "Are you comfortable with night shifts?",
    "Do you have a valid passport?",
    "Highest qualification",
    "10th percentage",
    "12th percentage",
    "Graduation CGPA",
    "Any backlogs?",
    "Willing to sign a bond?",
    "LinkedIn profile URL",
    "GitHub URL",
    "Portfolio",
    "How did you hear about us?",
    "Gender",
    "Date of birth",
    "Marital status",
    "Do you have a disability?",
    "Are you a veteran?",
    "Race/Ethnicity",
]

# Morrow's "are you based in <place>?" rule compares the place with current_location (a city) and
# answers No for the country and the state, so answers.txt must say Yes to these first.
_VERBS = ["based in", "based out of", "living in", "located in", "residing in", "staying in"]


def _home_state() -> str:
    """current_state from the private profile.yaml; a stand-in when it is missing (the module is skipped then)."""
    try:
        text = (USER / "inputs" / "profile.yaml").read_text(encoding="utf-8")
    except OSError:
        return "Home State"
    found = re.search(r'^\s*current_state:\s*"?([^"\n#]+?)"?\s*$', text, re.M)
    return found.group(1).strip() if found else "Home State"


HOME_STATE = _home_state()
LOCATED_YES = (
    ["Are you currently %s %s?" % (verb, place) for verb in _VERBS for place in ("India", HOME_STATE)]
    + ["Are you located in India?", "Do you live in India?", "Do you live in %s?" % HOME_STATE]
)
PHRASINGS += LOCATED_YES

# Negated wordings of the relocation question. A semantic match to "Are you willing to relocate?"
# would answer Yes to them, which says the opposite of the truth, so answers.txt answers them itself.
NOT_WILLING_TO_RELOCATE = [
    "Are you not willing to relocate?",
    "Are you unwilling to relocate?",
    "Not willing to relocate?",
    "Unwilling to relocate?",
    "Are you not open to relocation?",
    "Are you not open to relocate?",
    "Are you not willing to relocate anywhere in India?",
    "Are you unwilling to relocate anywhere in India?",
]
SERVING_NOTICE = [
    "Are you serving notice period?",
    "Are you currently serving your notice period?",
    "Are you currently serving notice period?",
    "Are you currently serving your notice?",
    "Are you currently serving notice?",
    "Currently serving notice period?",
    "Are you serving notice?",
    "Serving notice period?",
    "Are you on notice period?",
    "Are you currently on notice period?",
    "Are you in your notice period?",
    "Are you currently in your notice period?",
]
PHRASINGS += NOT_WILLING_TO_RELOCATE + SERVING_NOTICE

# Fields a number box takes: the answer must be a bare number, so nothing is lost when typed.
NUMERIC = [
    "Expected CTC (in LPA)",
    "Years of experience in Python",
    "Graduation CGPA",
]

_NAUKRI_SIGN_IN = "no saved Naukri sign-in"


@pytest.fixture(scope="module")
def settings():
    saved = dict(os.environ)
    try:
        yield config.load_settings(str(ROOT / ".env"))
    finally:
        # load_dotenv writes the real .env into os.environ; leave the next tests as they were.
        os.environ.clear()
        os.environ.update(saved)


@pytest.fixture(scope="module")
def book(settings):
    return AnswerBook(answers_file_path(settings))


def _inside(path, folder):
    return Path(path).resolve().is_relative_to(folder.resolve())


def test_settings_validate(settings):
    # Naukri is outside this server (it applies on Hirist, Instahyre, Cutshort, Wellfound and
    # company sites), so a missing Naukri sign-in is the one problem allowed.
    problems = [p for p in settings.validate() if not p.startswith(_NAUKRI_SIGN_IN)]
    assert problems == []


def test_apply_settings(settings):
    assert settings.answer_mode == "ask"
    assert settings.judge_answers is True
    assert settings.external_apply is True
    assert settings.browser_agent is False
    assert settings.run_window == ""
    assert settings.max_per_company == 2
    assert settings.apply_delay_min_s == 10
    assert settings.apply_delay_max_s == 30
    assert settings.headless is False
    assert settings.default_skill_experience_years == 1
    assert settings.exclude_titles == EXCLUDE_TITLES


def test_paths(settings):
    assert Path(settings.resume_path).is_file()
    assert Path(settings.resume_path).suffix == ".pdf"
    assert _inside(settings.resume_path, USER / "resume")
    assert Path(settings.profile_path) == (USER / "inputs" / "profile.yaml").resolve()
    assert Path(settings.browser_profile_dir) == (USER / "browser" / "naukri").resolve()


def test_accounts(settings):
    assert re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]+", settings.google_email)
    assert settings.google_email == settings.company_site_email
    assert settings.google_password == ""


def test_private_files_are_owner_only(settings):
    for path in (ROOT / ".env", Path(settings.profile_path), Path(answers_file_path(settings))):
        assert path.is_file(), path
        assert path.stat().st_mode & 0o077 == 0, "%s must be chmod 600" % path


def test_pdftotext_installed():
    assert shutil.which("pdftotext"), "install Poppler: brew install poppler"


def test_profile_loads(settings):
    profile = profile_module.load_profile(settings)
    assert profile.full_name and profile.first_name and profile.last_name
    assert profile.email == settings.google_email
    assert profile.phone
    assert profile.resume_text.strip()
    assert profile.total_experience_years is not None
    assert profile.notice_period_days is not None
    assert profile.expected_ctc_lpa is not None
    assert profile.current_ctc_lpa is not None
    for key in ("linkedin_url", "github_url", "portfolio_url"):
        assert str(profile.extra_facts.get(key, "")).startswith("https://"), key
    assert not any("pan" in key.casefold().split("_") for key in profile.extra_facts)


def test_current_employer_is_never_applied_to(settings):
    profile = profile_module.load_profile(settings)
    protected = guardrails.protected_companies(profile)
    assert len(protected) >= 2  # the employer and its other name
    for name in protected:  # own_company returns the matched label, e.g. the short name for "A (B)"
        assert guardrails.own_company(profile, company=name), name
    assert not guardrails.own_company(profile, company="Example Unrelated Company Ltd")


def test_answer_book_has_no_blank_or_per_job_answers(book):
    assert book.entries
    for questions, answer in book.entries:
        assert answer.strip(), "blank answer for %s" % questions
        assert not answer.startswith("[") and answer != PER_JOB, questions
        assert not any(re.search(r"\bpan\b", q, re.I) for q in questions), questions


@pytest.mark.parametrize("question", PHRASINGS)
def test_common_phrasings_hit_the_answer_book(book, question):
    assert book.answer_for(question) is not None


@pytest.mark.parametrize("question", LOCATED_YES)
def test_located_in_country_and_state_answers_yes(book, question):
    answer = book.answer_for(question) or ""
    assert answer.startswith("Yes"), (question, answer)
    assert match_option(answer, ["Yes", "No"]) == "Yes"


@pytest.mark.parametrize("question", NUMERIC)
def test_numeric_phrasings_are_bare_numbers(book, question):
    assert re.fullmatch(r"\d+(?:\.\d+)?", book.answer_for(question) or "")


@pytest.mark.parametrize("question", NOT_WILLING_TO_RELOCATE)
def test_negated_relocation_answers_agree_with_the_plain_one(book, question):
    plain = book.answer_for("Are you willing to relocate?") or ""
    answer = book.answer_for(question) or ""
    assert match_option(plain, ["Yes", "No"]) == "Yes"  # the fact the negated answers must agree with
    assert match_option(answer, ["Yes", "No"]) == "No", (question, answer)
    assert match_option(answer, ["No, I am willing to relocate", "Yes, I am not willing"]) == \
        "No, I am willing to relocate", (question, answer)


@pytest.mark.parametrize("question", SERVING_NOTICE)
def test_serving_notice_wordings_answer_no(book, question):
    answer = book.answer_for(question) or ""
    assert match_option(answer, ["Yes", "No"]) == "No", (question, answer)
