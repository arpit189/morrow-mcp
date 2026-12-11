"""Route a job URL to a board lane or the company (startups) lane."""
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import morrow_mcp  # noqa: F401  (puts Morrow on sys.path)
from sites_bot import platforms

# Extra domains a board serves jobs on, beyond its Board.home host (Hirist's regex allows both).
_ALIASES = {"hirist": ("hirist.tech",)}
_WELLFOUND_COMPANY = re.compile(r"^/company/[^/]+/jobs/(\d+-.*)$")
# Query params that only say where a click came from. A company URL drops them (and its fragment), so
# one job keeps one job id; every other param stays, since some ATSs put the job id in the query.
_TRACKING = frozenset(("gh_src", "source", "ref", "lever-source", "src", "gclid", "fbclid"))


@dataclass(frozen=True)
class Route:
    kind: Literal["board", "company"]
    site: str
    lane: str
    url: str


def _bare(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


def _domains(board) -> tuple:
    return (_bare(urlsplit(board.home).hostname or ""),) + _ALIASES.get(board.name, ())


def _owner(host: str):
    """The board whose domain (or a subdomain of it) this host is, else None."""
    for board in platforms.BOARDS.values():
        for domain in _domains(board):
            if host == domain or host.endswith("." + domain):
                return board
    return None


def _paths(board, path: str):
    paths = [path]
    m = _WELLFOUND_COMPANY.match(path)
    if m:
        paths.append("/jobs/" + m.group(1))
    paths += [p.rstrip("/") for p in paths]
    if board.name == "hirist":
        paths += [p.lower() for p in paths]
    return paths


def _tracking(pair: str) -> bool:
    name = pair.split("=", 1)[0].strip().lower()
    return name.startswith("utm_") or name in _TRACKING


def _company_query(query: str) -> str:
    """The query with tracking params dropped; the rest kept as written, in order."""
    return "&".join(pair for pair in query.split("&") if pair and not _tracking(pair))


def detect(url: str) -> Route:
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ValueError(f"not an http(s) URL: {url!r}")
    host = parts.hostname.lower()
    board = _owner(host)
    if board is None:
        clean = urlunsplit(("https", parts.netloc, parts.path, _company_query(parts.query), ""))
        return Route("company", "company", "startups", clean)
    bare = _bare(host)
    for netloc in (bare, "www." + bare):
        for path in _paths(board, parts.path):
            candidate = f"https://{netloc}{path}"
            if re.search(board.job_link, candidate):
                return Route("board", board.name, board.name, candidate)
    raise ValueError(f"not a job page on {board.label}")
