"""Runtime corrections to Morrow, applied once when the server loads it (Morrow's files are never edited).

Morrow's "are you currently living in <place>?" rule (AnswerEngine._located_in_answer) compares the
place with current_location alone. With current_location a city ("Pune"), it answers No to "Are you
currently based in India?" or "...in <the state>?", and that No would be submitted. A No from that
rule is therefore dropped here: the method returns None, its own "this rule does not apply" value,
and the question goes on through the rest of Morrow's chain (other profile facts, then the model;
in ask mode a model answer abstains, so the question is parked for the person). A Yes is kept.
"""
import functools

import morrow_mcp  # noqa: F401  (puts Morrow on sys.path)
from common.answers import AnswerEngine

_MARK = "_morrow_mcp_no_located_no"


def _says_no(resolution) -> bool:
    answer = getattr(resolution, "answer", None)
    if resolution is None or getattr(resolution, "abstained", False) or answer is None:
        return False
    return " ".join((answer.text or "").casefold().split()) == "no"


def apply() -> None:
    """Install the corrections. Safe to call any number of times: the method is wrapped once."""
    original = AnswerEngine._located_in_answer
    if getattr(original, _MARK, False):
        return

    @functools.wraps(original)
    def located_in_answer(self, normalised_question, options):
        resolution = original(self, normalised_question, options)
        return None if _says_no(resolution) else resolution

    setattr(located_in_answer, _MARK, True)
    AnswerEngine._located_in_answer = located_in_answer
