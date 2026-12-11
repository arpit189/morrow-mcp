"""Map Morrow's apply outcomes to the statuses this server reports."""
import morrow_mcp  # noqa: F401  (puts Morrow on sys.path)
from common.models import ApplyStatus
from sites_bot import external, platforms

from morrow_mcp.routing import Route

_BRAIN = "(read by the page brain)"
_SKIPPED = (
    ApplyStatus.OWN_COMPANY,
    ApplyStatus.NO_APPLY_BUTTON,
    ApplyStatus.ABSTAINED,
    ApplyStatus.EXTERNAL_SKIPPED,
    external.GONE,
)


def _status(raw_status: str, detail: str, parked: list) -> str:
    if raw_status == ApplyStatus.APPLIED_PLATFORM:
        return "applied"
    if raw_status == ApplyStatus.APPLIED_EXTERNAL:
        return "likely_applied" if _BRAIN in detail else "applied"
    if raw_status == ApplyStatus.ALREADY_APPLIED:
        return "already_applied"
    if raw_status in (external.DRY_RUN, platforms.DRY_RUN):
        return "needs_answers" if parked else "preview_ok"
    if raw_status == ApplyStatus.EXTERNAL_MANUAL:
        return "needs_answers" if parked else "needs_you"
    if raw_status == ApplyStatus.SESSION_EXPIRED:
        return "session_expired"
    if raw_status in _SKIPPED:
        return "skipped"
    return "error"


def to_result(raw, *, route: Route, url: str, title: str, company: str, parked: list) -> dict:
    detail = raw.detail or ""
    return {
        "status": _status(raw.status, detail, parked),
        "site": route.site,
        "url": url,
        "title": title,
        "company": company,
        "detail": detail,
        "filled": list(getattr(raw, "filled", [])),
        "missing": list(getattr(raw, "missing", [])),
        "parked_questions": list(parked),
    }
