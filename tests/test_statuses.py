import pytest

import morrow_mcp  # noqa: F401  (puts Morrow on sys.path)
from common.models import ApplyResult, ApplyStatus
from sites_bot import external, platforms

from morrow_mcp.routing import Route
from morrow_mcp.statuses import to_result

ROUTE = Route("company", "company", "startups", "https://acme.example/jobs/1")
BRAIN = "https://x | the site says (read by the page brain): Thanks"

# (raw status, detail, expected with no parked, expected with parked)
ROWS = [
    (ApplyStatus.APPLIED_PLATFORM, "", "applied", "applied"),
    (ApplyStatus.APPLIED_EXTERNAL, BRAIN, "likely_applied", "likely_applied"),
    (ApplyStatus.APPLIED_EXTERNAL, "https://x | done", "applied", "applied"),
    (ApplyStatus.ALREADY_APPLIED, "", "already_applied", "already_applied"),
    ("dry_run", "", "preview_ok", "needs_answers"),
    (ApplyStatus.EXTERNAL_MANUAL, "", "needs_you", "needs_answers"),
    (ApplyStatus.SESSION_EXPIRED, "", "session_expired", "session_expired"),
    (ApplyStatus.OWN_COMPANY, "", "skipped", "skipped"),
    (ApplyStatus.NO_APPLY_BUTTON, "", "skipped", "skipped"),
    (ApplyStatus.ABSTAINED, "", "skipped", "skipped"),
    (ApplyStatus.EXTERNAL_SKIPPED, "", "skipped", "skipped"),
    ("gone", "", "skipped", "skipped"),
    (ApplyStatus.ERROR, "", "error", "error"),
    (ApplyStatus.QUOTA_EXPIRED, "", "error", "error"),
    ("something_new", "", "error", "error"),
]


def _apply(status, detail=""):
    return ApplyResult(job_id="x", url="u", status=status, detail=detail)


def _external(status, detail=""):
    return external.ExternalResult(status=status, detail=detail, filled=["Name"], missing=["Notice"])


def _map(raw, parked):
    return to_result(raw, route=ROUTE, url=ROUTE.url, title="T", company="C", parked=parked)


def test_constants_match_morrow():
    assert external.DRY_RUN == platforms.DRY_RUN == "dry_run"
    assert external.GONE == "gone"


@pytest.mark.parametrize("status,detail,plain,parked", ROWS)
@pytest.mark.parametrize("build", [_apply, _external])
def test_mapping(build, status, detail, plain, parked):
    assert _map(build(status, detail), [])["status"] == plain
    assert _map(build(status, detail), ["Q?"])["status"] == parked


def test_external_lists_carried():
    out = _map(_external("dry_run"), ["Q?"])
    assert out["filled"] == ["Name"]
    assert out["missing"] == ["Notice"]
    assert out["parked_questions"] == ["Q?"]


def test_board_result_has_empty_lists_and_fields():
    out = _map(_apply(ApplyStatus.APPLIED_PLATFORM, "ok"), [])
    assert out == {
        "status": "applied", "site": "company", "url": ROUTE.url, "title": "T", "company": "C",
        "detail": "ok", "filled": [], "missing": [], "parked_questions": [],
    }


def test_board_followed_brain_detail():
    assert _map(_apply(ApplyStatus.APPLIED_EXTERNAL, BRAIN), [])["status"] == "likely_applied"
