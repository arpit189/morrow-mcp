import pytest

import morrow_mcp  # noqa: F401
from common.answers import AnswerEngine
from common.models import Profile, Settings

from morrow_mcp import patches


class Ledger:
    def get_answer(self, *args, **kwargs):
        return None


@pytest.fixture
def unpatched(monkeypatch):
    """Morrow's own method, restored after the test whatever an earlier test installed."""
    method = AnswerEngine._located_in_answer
    monkeypatch.setattr(AnswerEngine, "_located_in_answer", getattr(method, "__wrapped__", method))


@pytest.fixture
def engine(tmp_path, unpatched):
    profile = Profile(full_name="Test Person", current_location="Pune")
    return AnswerEngine(Ledger(), None, profile, Settings(data_dir=str(tmp_path)))


def _profile(engine, question, options=None):
    resolution = engine._profile_answer(question, options)
    return None if resolution is None or resolution.answer is None else resolution.answer.text


def test_unpatched_morrow_says_no_for_the_country(engine):
    # The bug being corrected: the country is compared with a city.
    assert _profile(engine, "Do you currently reside in India?") == "No"


@pytest.mark.parametrize("question", [
    "Do you currently reside in India?",
    "Do you currently reside in Maharashtra?",
    "Are you presently based in India?",
    "Are you currently residing in Maharashtra, India?",
    "Are you based in Gurgaon?",
])
@pytest.mark.parametrize("options", [None, ["Yes", "No"]])
def test_a_located_in_no_is_dropped(engine, question, options):
    patches.apply()
    assert engine._located_in_answer(question.casefold(), options) is None
    assert _profile(engine, question, options) is None  # falls through; nothing says No


@pytest.mark.parametrize("question", ["Are you based in Pune?", "Are you currently living in Pune?"])
@pytest.mark.parametrize("options, expected", [(None, "Yes"), (["Yes", "No"], "Yes")])
def test_a_located_in_yes_is_kept(engine, question, options, expected):
    patches.apply()
    assert _profile(engine, question, options) == expected


def test_a_missing_location_still_abstains(tmp_path, unpatched):
    patches.apply()
    engine = AnswerEngine(Ledger(), None, Profile(full_name="Test Person"), Settings(data_dir=str(tmp_path)))
    resolution = engine._located_in_answer("are you based in pune?", None)
    assert resolution.abstained and "current_location" in resolution.reason


def test_apply_is_idempotent(unpatched):
    original = AnswerEngine._located_in_answer
    patches.apply()
    once = AnswerEngine._located_in_answer
    patches.apply()
    assert AnswerEngine._located_in_answer is once
    assert once is not original and once.__wrapped__ is original
