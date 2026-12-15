"""GitHub account activity for the current Cursor billing period.

Uses the locally authenticated ``gh`` CLI (same account as ``gh auth login``).

For each repository the user touched this period, commit / line totals sum your
**authored non-merge commits** reachable from the selected branch (``main`` /
``dev``) in the billing window — per-commit additions/deletions, not a tree
diff. PR counts stay period-wide (authored PRs you opened).
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, time as time_of_day, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .billing import (
    period_end_for,
    period_end_instant,
    period_label,
    period_range_label,
    period_start_for,
    period_start_instant,
    short_period_label,
)
from .config import data_dir

log = logging.getLogger(__name__)

CACHE_VERSION = 10
# Soft TTL for the *current* billing period on collect(..., use_cache=True).
# Peek hydrate ignores this so the UI can paint instantly; historical periods
# stay cached until prefs / renewal fingerprint change (or the file is cleared).
_CACHE_MAX_AGE_S = 5 * 60
_GH_TIMEOUT_S = 90
_COMMIT_PAGE_SIZE = 100
_COMMIT_SOFT_CAP = 400
_STATS_BATCH = 25
_BRANCH_COMMITS_PAGE = 100
_BRANCH_COMMITS_CAP = 300

BRANCH_PREF_MAIN = "main"
BRANCH_PREF_DEV = "dev"
BRANCH_PREF_STAGING = "staging"
BRANCH_PREFS: tuple[str, ...] = (
    BRANCH_PREF_MAIN,
    BRANCH_PREF_DEV,
    BRANCH_PREF_STAGING,
)

_REPO_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")
_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}")

_PR_SEARCH_QUERY = """
query($q: String!, $after: String) {
  viewer { login }
  search(query: $q, type: ISSUE, first: 50, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        createdAt
        repository { name nameWithOwner }
      }
    }
  }
}
"""

_VIEWER_QUERY = """
query {
  viewer { login }
}
"""

_BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]+")


@dataclass(frozen=True)
class GithubDayStat:
    """Per-calendar-day authored commit totals for one repository."""

    day: str  # ISO date
    commit_count: int = 0
    additions: int = 0
    deletions: int = 0


@dataclass(frozen=True)
class GithubProjectRow:
    """One repository's authored activity for the billing period."""

    name: str
    full_name: str
    commit_count: int = 0
    pr_count: int = 0
    additions: int = 0
    deletions: int = 0
    branch_preference: str = BRANCH_PREF_MAIN
    default_branch: str = "main"
    track_branch: str = "main"
    # Sparse per-day commit breakdown (ISO day → totals) for month drill-down.
    day_stats: tuple[GithubDayStat, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class GithubHabitsPreview:
    available: bool
    login: str = ""
    period_label: str = ""
    period_start: str = ""
    period_end: str = ""
    projects: tuple[GithubProjectRow, ...] = field(default_factory=tuple)
    total_commits: int = 0
    total_prs: int = 0
    total_additions: int = 0
    total_deletions: int = 0
    # Contiguous billing-period day axis (same shape as Habits Month tokens).
    day_labels: tuple[str, ...] = field(default_factory=tuple)
    daily_commits: tuple[float, ...] = field(default_factory=tuple)
    cumulative_commits: tuple[float, ...] = field(default_factory=tuple)
    error_message: str = ""
    cache_hit: bool = False
    elapsed_ms: int = 0

    @staticmethod
    def unavailable(message: str) -> GithubHabitsPreview:
        return GithubHabitsPreview(available=False, error_message=message)

    def has_day_stats(self) -> bool:
        """True when day drill-down data is present (or there is nothing to break down)."""
        if not self.available:
            return False
        if self.total_commits <= 0:
            return True
        return any(p.day_stats for p in self.projects)


def _cache_path() -> Path:
    return data_dir() / "github-habits-cache.json"


def _branch_prefs_path() -> Path:
    return data_dir() / "github-branch-prefs.json"


def invalidate_github_habits_cache() -> None:
    """Drop the on-disk GitHub summary cache (e.g. after a manual reset-day change)."""
    path = _cache_path()
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.debug("Could not remove github cache: %s", exc)


def normalize_branch_preference(value: object, *, default_branch: str = "main") -> str:
    """Return ``main``, ``dev``, or ``staging``. Unknown / ``auto`` fall back to the repo default."""
    text = str(value or "").strip().lower()
    if text in BRANCH_PREFS:
        return text
    # Legacy "auto" and missing prefs → whichever tracked branch matches the default.
    return default_branch_preference(default_branch)


def default_branch_preference(default_branch: str) -> str:
    """Initial selection: match a known tracked branch when that is the repo default."""
    default = (default_branch or "main").strip().lower() or "main"
    if default in BRANCH_PREFS:
        return default
    return BRANCH_PREF_MAIN


def resolve_track_branch(preference: str, default_branch: str = "main") -> str:
    return normalize_branch_preference(preference, default_branch=default_branch)


def load_github_branch_prefs() -> dict[str, str]:
    """Map ``owner/repo`` → ``main`` | ``dev`` | ``staging``."""
    path = _branch_prefs_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        full = str(key).strip()
        if not full or "/" not in full:
            continue
        text = str(value or "").strip().lower()
        if text in BRANCH_PREFS:
            out[full] = text
    return out


def save_github_branch_pref(full_name: str, preference: str) -> None:
    """Persist one repo's ``main`` / ``dev`` / ``staging`` choice.

    Does not wipe the multi-period habits cache — callers refresh the affected
    project and rewrite that period (and the prefs fingerprint) in place.
    """
    full = str(full_name).strip()
    if not full or "/" not in full:
        return
    prefs = load_github_branch_prefs()
    pref = normalize_branch_preference(preference)
    prefs[full] = pref
    try:
        data_dir().mkdir(parents=True, exist_ok=True)
        _branch_prefs_path().write_text(
            json.dumps(prefs, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        log.debug("Could not write github branch prefs: %s", exc)


def _prefs_fingerprint(prefs: dict[str, str]) -> str:
    items = sorted((k, v) for k, v in prefs.items() if v in BRANCH_PREFS)
    return json.dumps(items, separators=(",", ":"))


def _renewal_time_key(renewal_time: time_of_day | None) -> str:
    tod = renewal_time or time_of_day(0, 0)
    return tod.strftime("%H:%M:%S")


def _tuple_floats(raw: object) -> tuple[float, ...]:
    if not isinstance(raw, list):
        return ()
    out: list[float] = []
    for item in raw:
        try:
            out.append(float(item))
        except (TypeError, ValueError):
            return ()
    return tuple(out)


def _tuple_strs(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(str(item) for item in raw)


def _day_stats_from_cache(raw: object) -> tuple[GithubDayStat, ...]:
    if not isinstance(raw, list):
        return ()
    out: list[GithubDayStat] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        day = str(item.get("day") or "").strip()
        if not day:
            continue
        try:
            out.append(
                GithubDayStat(
                    day=day,
                    commit_count=int(item.get("commit_count") or 0),
                    additions=int(item.get("additions") or 0),
                    deletions=int(item.get("deletions") or 0),
                )
            )
        except (TypeError, ValueError):
            continue
    return tuple(out)


def _project_from_cache_row(row: object) -> GithubProjectRow | None:
    if not isinstance(row, dict):
        return None
    full_name = str(row.get("full_name") or "").strip()
    name = str(row.get("name") or "").strip() or full_name
    if not full_name and not name:
        return None
    try:
        return GithubProjectRow(
            name=name,
            full_name=full_name or name,
            commit_count=int(row.get("commit_count") or 0),
            pr_count=int(row.get("pr_count") or 0),
            additions=int(row.get("additions") or 0),
            deletions=int(row.get("deletions") or 0),
            branch_preference=normalize_branch_preference(
                row.get("branch_preference"),
                default_branch=str(row.get("default_branch") or "main"),
            ),
            default_branch=str(row.get("default_branch") or "main"),
            track_branch=str(row.get("track_branch") or "main"),
            day_stats=_day_stats_from_cache(row.get("day_stats")),
        )
    except (TypeError, ValueError):
        return None


def _preview_from_period_entry(entry: dict) -> GithubHabitsPreview | None:
    try:
        projects = tuple(
            p
            for p in (
                _project_from_cache_row(row) for row in entry.get("projects") or []
            )
            if p is not None
        )
        return GithubHabitsPreview(
            available=True,
            login=str(entry.get("login") or ""),
            period_label=str(entry.get("period_label") or ""),
            period_start=str(entry.get("period_start") or ""),
            period_end=str(entry.get("period_end") or ""),
            projects=projects,
            total_commits=int(entry.get("total_commits") or 0),
            total_prs=int(entry.get("total_prs") or 0),
            total_additions=int(entry.get("total_additions") or 0),
            total_deletions=int(entry.get("total_deletions") or 0),
            day_labels=_tuple_strs(entry.get("day_labels")),
            daily_commits=_tuple_floats(entry.get("daily_commits")),
            cumulative_commits=_tuple_floats(entry.get("cumulative_commits")),
            cache_hit=True,
            elapsed_ms=0,
        )
    except (TypeError, ValueError, KeyError):
        return None


def _legacy_v7_period_entry(payload: dict) -> dict | None:
    """Lift a single-period v7 cache file into one ``periods`` map entry."""
    start = str(payload.get("period_start") or "").strip()
    if not start:
        return None
    return {
        "renewal_day": payload.get("renewal_day"),
        "renewal_time": payload.get("renewal_time"),
        "fetched_at": payload.get("fetched_at"),
        "login": payload.get("login"),
        "period_label": payload.get("period_label"),
        "period_start": start,
        "period_end": payload.get("period_end"),
        "total_commits": payload.get("total_commits"),
        "total_prs": payload.get("total_prs"),
        "total_additions": payload.get("total_additions"),
        "total_deletions": payload.get("total_deletions"),
        "day_labels": payload.get("day_labels"),
        "daily_commits": payload.get("daily_commits"),
        "cumulative_commits": payload.get("cumulative_commits"),
        "projects": payload.get("projects"),
    }


def _normalize_cache_payload(raw: dict) -> dict | None:
    """Return a v9 multi-period payload, migrating older single/multi-period files."""
    version = raw.get("version")
    if version == CACHE_VERSION:
        periods = raw.get("periods")
        if not isinstance(periods, dict):
            return None
        return raw
    if version == 8:
        periods = raw.get("periods")
        if not isinstance(periods, dict):
            return None
        return {
            "version": CACHE_VERSION,
            "prefs_fingerprint": raw.get("prefs_fingerprint"),
            "periods": periods,
        }
    if version == 7:
        entry = _legacy_v7_period_entry(raw)
        if entry is None:
            return None
        start = str(entry["period_start"])
        return {
            "version": CACHE_VERSION,
            "prefs_fingerprint": raw.get("prefs_fingerprint"),
            "periods": {start: entry},
        }
    return None


def _read_cache_payload() -> dict | None:
    path = _cache_path()
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    return _normalize_cache_payload(raw)


def _cache_age_s(entry: dict, *, now: float | None = None) -> float | None:
    """Seconds since ``fetched_at``, or ``None`` when the stamp is missing/invalid."""
    fetched_at = entry.get("fetched_at")
    if not isinstance(fetched_at, (int, float)):
        return None
    return max(0.0, float(now if now is not None else time.time()) - float(fetched_at))


def _period_entry_from_payload(payload: dict, period_start: date | str) -> dict | None:
    key = period_start if isinstance(period_start, str) else period_start.isoformat()
    periods = payload.get("periods")
    if not isinstance(periods, dict):
        return None
    entry = periods.get(key)
    return entry if isinstance(entry, dict) else None


def _load_cache(
    *,
    renewal_day: int,
    renewal_time: time_of_day | None,
    period_start: date,
    prefs_fingerprint: str,
    max_age_s: float | None = _CACHE_MAX_AGE_S,
    now: float | None = None,
    expected_period_end: date | None = None,
) -> GithubHabitsPreview | None:
    payload = _read_cache_payload()
    if payload is None:
        return None
    if payload.get("prefs_fingerprint") != prefs_fingerprint:
        return None
    entry = _period_entry_from_payload(payload, period_start)
    if entry is None:
        return None
    if entry.get("renewal_day") != renewal_day:
        return None
    if entry.get("renewal_time") != _renewal_time_key(renewal_time):
        return None
    if expected_period_end is not None:
        cached_end = str(entry.get("period_end") or "").strip()
        if cached_end and cached_end != expected_period_end.isoformat():
            # Truncated vs natural window (plan-change stub) must not reuse.
            return None
    if max_age_s is not None:
        age = _cache_age_s(entry, now=now)
        # Missing stamp or aged-out → miss so the worker revalidates.
        if age is None or age > max_age_s:
            return None
    return _preview_from_period_entry(entry)


def peek_cached_github_habits_preview(
    period_start: date | str | None = None,
) -> GithubHabitsPreview | None:
    """On-disk GitHub summary for instant UI hydrate (may be slightly stale).

    When ``period_start`` is set, return that billing period only. Otherwise
    return the chronologically latest cached period (startup hydrate).
    """
    payload = _read_cache_payload()
    if payload is None:
        return None
    periods = payload.get("periods")
    if not isinstance(periods, dict) or not periods:
        return None
    if period_start is not None:
        entry = _period_entry_from_payload(payload, period_start)
        return _preview_from_period_entry(entry) if entry is not None else None
    keys = sorted(str(k) for k in periods.keys() if str(k).strip())
    if not keys:
        return None
    entry = periods.get(keys[-1])
    return _preview_from_period_entry(entry) if isinstance(entry, dict) else None


def _period_cache_dict(
    preview: GithubHabitsPreview,
    *,
    renewal_day: int,
    renewal_time: time_of_day | None,
    fetched_at: float,
) -> dict:
    return {
        "renewal_day": renewal_day,
        "renewal_time": _renewal_time_key(renewal_time),
        "fetched_at": fetched_at,
        "login": preview.login,
        "period_label": preview.period_label,
        "period_start": preview.period_start,
        "period_end": preview.period_end,
        "total_commits": preview.total_commits,
        "total_prs": preview.total_prs,
        "total_additions": preview.total_additions,
        "total_deletions": preview.total_deletions,
        "day_labels": list(preview.day_labels),
        "daily_commits": list(preview.daily_commits),
        "cumulative_commits": list(preview.cumulative_commits),
        "projects": [asdict(p) for p in preview.projects],
    }


def _save_cache(
    preview: GithubHabitsPreview,
    *,
    renewal_day: int,
    renewal_time: time_of_day | None,
    prefs_fingerprint: str,
    fetched_at: float | None = None,
    keep_sibling_periods: bool = False,
) -> None:
    """Merge one period into the on-disk multi-period cache (keeps siblings)."""
    if not preview.available or not preview.period_start:
        return
    try:
        data_dir().mkdir(parents=True, exist_ok=True)
        stamp = float(time.time() if fetched_at is None else fetched_at)
        existing = _read_cache_payload()
        periods: dict[str, Any] = {}
        if existing is not None and (
            keep_sibling_periods
            or existing.get("prefs_fingerprint") == prefs_fingerprint
        ):
            raw_periods = existing.get("periods")
            if isinstance(raw_periods, dict):
                periods = {
                    str(k): v for k, v in raw_periods.items() if isinstance(v, dict)
                }
        periods[preview.period_start] = _period_cache_dict(
            preview,
            renewal_day=renewal_day,
            renewal_time=renewal_time,
            fetched_at=stamp,
        )
        payload = {
            "version": CACHE_VERSION,
            "prefs_fingerprint": prefs_fingerprint,
            "periods": periods,
        }
        _cache_path().write_text(json.dumps(payload), encoding="utf-8")
    except OSError as exc:
        log.debug("Could not write github cache: %s", exc)


def _ensure_gh() -> None:
    if shutil.which("gh") is None:
        raise RuntimeError(
            "gh CLI not found — install GitHub CLI and run gh auth login"
        )


def _auth_hint(stderr: str, code: int) -> RuntimeError:
    lower = stderr.lower()
    if "not logged" in lower or "auth" in lower or "401" in lower:
        return RuntimeError("Not logged in to GitHub — run gh auth login")
    return RuntimeError(stderr.strip() or f"gh exited {code}")


def _run_gh(args: list[str], *, timeout: float = _GH_TIMEOUT_S) -> str:
    _ensure_gh()
    try:
        proc = subprocess.run(
            ["gh", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("GitHub query timed out") from exc
    if proc.returncode != 0:
        raise _auth_hint((proc.stderr or proc.stdout or ""), proc.returncode)
    return proc.stdout


def _run_gh_graphql(
    query: str, variables: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Run ``gh api graphql`` with the locally logged-in account."""
    cmd = ["api", "graphql", "--raw-field", f"query={query}"]
    for key, value in (variables or {}).items():
        if value is None:
            continue
        cmd.extend(["-F", f"{key}={value}"])
    raw = _run_gh(cmd)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Invalid response from gh api graphql") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("Unexpected GraphQL payload")
    if payload.get("errors"):
        messages = "; ".join(
            str(e.get("message") or e) for e in payload["errors"] if isinstance(e, dict)
        )
        raise RuntimeError(messages or "GraphQL error")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("Missing GraphQL data")
    return data


def _run_gh_rest(
    path: str,
    *,
    headers: list[str] | None = None,
    allow_404: bool = False,
) -> Any:
    cmd = ["api", path]
    for header in headers or []:
        cmd.extend(["-H", header])
    _ensure_gh()
    try:
        proc = subprocess.run(
            ["gh", *cmd],
            check=False,
            capture_output=True,
            text=True,
            timeout=_GH_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("GitHub query timed out") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        if allow_404 and ("404" in err or "Not Found" in err):
            return None
        raise _auth_hint(err, proc.returncode)
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Invalid response from gh api") from exc


def _viewer_login() -> str:
    data = _run_gh_graphql(_VIEWER_QUERY)
    viewer = data.get("viewer") or {}
    login = str(viewer.get("login") or "").strip()
    if not login:
        raise RuntimeError("Could not resolve GitHub login")
    return login


def _parse_gh_datetime(raw: object) -> datetime | None:
    """Parse a GitHub ISO timestamp into an aware UTC datetime."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _github_period_window(
    start: date,
    *,
    renewal_day: int,
    renewal_time: time_of_day | None,
    inclusive_end: date | None = None,
) -> tuple[datetime, datetime, date]:
    """Inclusive start / exclusive end instants + last calendar day on the axis.

    Matches Cursor usage bucketing: events on the renewal day before the reset
    clock belong to the period that is ending.
    """
    start_dt = period_start_instant(start, renewal_time=renewal_time)
    natural_end_d = period_end_for(
        start, renewal_day=renewal_day, renewal_time=renewal_time
    )
    natural_end_dt = period_end_instant(
        start, renewal_day=renewal_day, renewal_time=renewal_time
    )
    if inclusive_end is not None and inclusive_end < natural_end_d:
        # Plan-change stub: cut at this period's renewal clock on the cut day.
        end_dt = period_start_instant(inclusive_end, renewal_time=renewal_time)
        if end_dt <= start_dt:
            end_dt = start_dt + timedelta(seconds=1)
        axis_end = inclusive_end
    else:
        end_dt = natural_end_dt
        axis_end = (
            (end_dt - timedelta(milliseconds=1)).astimezone(start_dt.tzinfo).date()
        )
    return start_dt, end_dt, axis_end


def _in_period_window(
    when: datetime | None, *, start_dt: datetime, end_dt: datetime
) -> bool:
    if when is None:
        return False
    ts = when.astimezone(timezone.utc)
    start_u = start_dt.astimezone(timezone.utc)
    end_u = end_dt.astimezone(timezone.utc)
    return start_u <= ts < end_u


def _search_authored_commits(
    login: str,
    *,
    start_dt: datetime,
    end_dt: datetime,
) -> list[dict[str, Any]]:
    """Authored commits in ``[start_dt, end_dt)`` — discover repos for the period."""
    cal_start = start_dt.astimezone().date()
    cal_end = (end_dt - timedelta(milliseconds=1)).astimezone().date()
    if cal_end < cal_start:
        cal_end = cal_start
    q = f"author:{login} author-date:{cal_start.isoformat()}..{cal_end.isoformat()}"
    items: list[dict[str, Any]] = []
    page = 1
    while len(items) < _COMMIT_SOFT_CAP:
        path = f"search/commits?q={quote(q)}&per_page={_COMMIT_PAGE_SIZE}&page={page}"
        payload = _run_gh_rest(
            path,
            headers=["Accept: application/vnd.github+json"],
        )
        if not isinstance(payload, dict):
            break
        batch = payload.get("items") or []
        if not isinstance(batch, list) or not batch:
            break
        items.extend(n for n in batch if isinstance(n, dict))
        total = int(payload.get("total_count") or 0)
        if page * _COMMIT_PAGE_SIZE >= total or len(batch) < _COMMIT_PAGE_SIZE:
            break
        page += 1
    # Search is day-granular; keep only commits inside the renewal clock window.
    return [
        item
        for item in items[:_COMMIT_SOFT_CAP]
        if _in_period_window(_commit_datetime(item), start_dt=start_dt, end_dt=end_dt)
    ]


def _commit_datetime(item: dict[str, Any]) -> datetime | None:
    """Author (else committer) timestamp of a commits-API item."""
    commit = item.get("commit")
    if not isinstance(commit, dict):
        return None
    for key in ("author", "committer"):
        who = commit.get(key)
        if not isinstance(who, dict):
            continue
        dt = _parse_gh_datetime(who.get("date"))
        if dt is not None:
            return dt
    return None


def _commit_day(item: dict[str, Any]) -> date | None:
    """Local calendar day of a commits-API item, preferring author date."""
    dt = _commit_datetime(item)
    if dt is None:
        return None
    return dt.astimezone().date()


def _build_daily_commit_series(
    by_day: dict[date, int],
    *,
    period_start: date,
    period_end: date,
    as_of: date,
) -> tuple[tuple[str, ...], tuple[float, ...], tuple[float, ...]]:
    """Contiguous day / daily / cumulative series for the visible billing window."""
    axis_end = min(period_end, as_of)
    if axis_end < period_start:
        return (), (), ()
    labels: list[str] = []
    daily: list[float] = []
    cumulative: list[float] = []
    running = 0
    cursor = period_start
    while cursor <= axis_end:
        count = int(by_day.get(cursor, 0))
        running += count
        labels.append(short_period_label(cursor))
        daily.append(float(count))
        cumulative.append(float(running))
        cursor += timedelta(days=1)
    return tuple(labels), tuple(daily), tuple(cumulative)


def _is_merge_commit(item: dict[str, Any]) -> bool:
    parents = item.get("parents")
    if isinstance(parents, list) and len(parents) > 1:
        return True
    message = ""
    commit = item.get("commit")
    if isinstance(commit, dict):
        message = str(commit.get("message") or "")
    return message.startswith("Merge ")


def _fetch_pr_counts(
    *,
    start_dt: datetime,
    end_dt: datetime,
) -> tuple[str, dict[str, int]]:
    """Return (login, full_name → authored PR count created in ``[start_dt, end_dt)``).

    GitHub search is day-granular (``created:YYYY-MM-DD``), so we pull the
    calendar span then drop PRs whose ``createdAt`` falls outside the renewal
    clock window.
    """
    cal_start = start_dt.astimezone().date()
    cal_end = (end_dt - timedelta(milliseconds=1)).astimezone().date()
    if cal_end < cal_start:
        cal_end = cal_start
    search_q = (
        f"author:@me type:pr created:{cal_start.isoformat()}..{cal_end.isoformat()}"
    )
    counts: dict[str, int] = {}
    login = ""
    after: str | None = None
    seen = 0
    while True:
        data = _run_gh_graphql(_PR_SEARCH_QUERY, {"q": search_q, "after": after})
        viewer = data.get("viewer") or {}
        if isinstance(viewer, dict) and viewer.get("login"):
            login = str(viewer["login"])
        search = data.get("search") or {}
        if not isinstance(search, dict):
            break
        batch = search.get("nodes") or []
        if isinstance(batch, list):
            for node in batch:
                if not isinstance(node, dict):
                    continue
                created = _parse_gh_datetime(node.get("createdAt"))
                if not _in_period_window(created, start_dt=start_dt, end_dt=end_dt):
                    continue
                repo = node.get("repository") or {}
                if not isinstance(repo, dict):
                    continue
                full = str(repo.get("nameWithOwner") or "").strip()
                if not full:
                    continue
                counts[full] = counts.get(full, 0) + 1
                seen += 1
        page = search.get("pageInfo") or {}
        if not isinstance(page, dict) or not page.get("hasNextPage"):
            break
        after = page.get("endCursor")
        if not after or seen >= 500:
            break
    return login, counts


def _period_since_until(start_dt: datetime, end_dt: datetime) -> tuple[str, str]:
    """GitHub commits API bounds: ``since`` inclusive, ``until`` exclusive (UTC Z)."""
    since = start_dt.astimezone(timezone.utc)
    until = end_dt.astimezone(timezone.utc)
    return since.strftime("%Y-%m-%dT%H:%M:%SZ"), until.strftime("%Y-%m-%dT%H:%M:%SZ")


def _repo_default_branch(full_name: str) -> str:
    payload = _run_gh_rest(f"repos/{full_name}", allow_404=True)
    if not isinstance(payload, dict):
        return "main"
    return str(payload.get("default_branch") or "main").strip() or "main"


def _alias(index: int) -> str:
    return f"c{index}"


def _split_full_name(full_name: str) -> tuple[str, str] | None:
    if "/" not in full_name:
        return None
    owner, name = full_name.split("/", 1)
    owner, name = owner.strip(), name.strip()
    if not owner or not name:
        return None
    return owner, name


def _fetch_commit_stats(
    commits: list[tuple[str, str]],
) -> dict[str, tuple[int, int]]:
    """Map ``owner/repo#sha`` → (additions, deletions) via batched GraphQL."""
    out: dict[str, tuple[int, int]] = {}
    for start in range(0, len(commits), _STATS_BATCH):
        batch = commits[start : start + _STATS_BATCH]
        fields: list[str] = []
        meta: list[tuple[str, str]] = []
        for i, (full_name, sha) in enumerate(batch):
            split = _split_full_name(full_name)
            if split is None:
                continue
            owner, name = split
            if not _SHA_RE.fullmatch(sha):
                continue
            if not _REPO_NAME_RE.fullmatch(owner) or not _REPO_NAME_RE.fullmatch(name):
                continue
            alias = _alias(start + i)
            fields.append(
                f'{alias}: repository(owner: "{owner}", name: "{name}") {{'
                f' object(oid: "{sha}") {{'
                f" ... on Commit {{ additions deletions }}"
                f" }} }}"
            )
            meta.append((alias, f"{full_name}#{sha}"))
        if not fields:
            continue
        query = "query {\n" + "\n".join(fields) + "\n}"
        try:
            data = _run_gh_graphql(query)
        except RuntimeError as exc:
            log.debug("Commit stats batch failed: %s", exc)
            continue
        for alias, key in meta:
            node = data.get(alias)
            if not isinstance(node, dict):
                continue
            obj = node.get("object")
            if not isinstance(obj, dict):
                continue
            out[key] = (int(obj.get("additions") or 0), int(obj.get("deletions") or 0))
    return out


def _list_branch_commits(
    full_name: str,
    *,
    branch: str,
    author: str,
    start_dt: datetime,
    end_dt: datetime,
) -> list[dict[str, Any]]:
    """Authored commits reachable from ``branch`` in ``[start_dt, end_dt)``."""
    if not _BRANCH_RE.fullmatch(branch):
        return []
    since, until = _period_since_until(start_dt, end_dt)
    items: list[dict[str, Any]] = []
    page = 1
    while len(items) < _BRANCH_COMMITS_CAP:
        path = (
            f"repos/{full_name}/commits"
            f"?sha={quote(branch, safe='')}"
            f"&author={quote(author)}"
            f"&since={quote(since)}"
            f"&until={quote(until)}"
            f"&per_page={_BRANCH_COMMITS_PAGE}"
            f"&page={page}"
        )
        payload = _run_gh_rest(path, allow_404=True)
        if payload is None:
            return []
        if not isinstance(payload, list):
            break
        if not payload:
            break
        items.extend(n for n in payload if isinstance(n, dict))
        if len(payload) < _BRANCH_COMMITS_PAGE:
            break
        page += 1
    # ``until`` is exclusive in our window; still filter in case GH is inclusive.
    return [
        item
        for item in items[:_BRANCH_COMMITS_CAP]
        if _in_period_window(_commit_datetime(item), start_dt=start_dt, end_dt=end_dt)
    ]


def _branch_period_activity(
    full_name: str,
    *,
    branch: str,
    author: str,
    start_dt: datetime,
    end_dt: datetime,
) -> tuple[int, int, int, dict[date, tuple[int, int, int]]]:
    """Return ``(commit_count, additions, deletions, by_day)`` on branch.

    ``by_day`` maps calendar day → ``(commits, additions, deletions)``.
    Sums each non-merge commit’s additions/deletions (no tree diff / compare).
    Missing branch → zeros.
    """
    commits = _list_branch_commits(
        full_name,
        branch=branch,
        author=author,
        start_dt=start_dt,
        end_dt=end_dt,
    )
    non_merge_items = [c for c in commits if not _is_merge_commit(c) and c.get("sha")]
    non_merge = [(full_name, str(c.get("sha") or "")) for c in non_merge_items]
    stats = _fetch_commit_stats(non_merge)
    additions = 0
    deletions = 0
    by_day: dict[date, list[int]] = {}
    for item in non_merge_items:
        sha = str(item.get("sha") or "")
        add, dele = stats.get(f"{full_name}#{sha}", (0, 0))
        additions += add
        deletions += dele
        day = _commit_day(item)
        if day is None:
            continue
        bucket = by_day.setdefault(day, [0, 0, 0])
        bucket[0] += 1
        bucket[1] += add
        bucket[2] += dele
    return (
        len(non_merge),
        additions,
        deletions,
        {day: (vals[0], vals[1], vals[2]) for day, vals in by_day.items()},
    )


def _display_name(short: str, full: str, short_counts: dict[str, int]) -> str:
    if short_counts.get(short, 0) > 1:
        return full
    return short or full


def _discover_repos(
    commits: list[dict[str, Any]],
    pr_counts: dict[str, int],
) -> dict[str, str]:
    """Map full_name → short name for repos seen in commits or PRs."""
    repos: dict[str, str] = {}
    for item in commits:
        repo = item.get("repository") or {}
        if not isinstance(repo, dict):
            continue
        full = str(repo.get("full_name") or "").strip()
        short = str(repo.get("name") or "").strip() or full.split("/")[-1]
        if full:
            repos[full] = short or full
    for full in pr_counts:
        short = full.split("/")[-1] if "/" in full else full
        repos.setdefault(full, short)
    return repos


def _day_stats_from_by_day(
    by_day: dict[date, tuple[int, int, int]],
) -> tuple[GithubDayStat, ...]:
    return tuple(
        GithubDayStat(
            day=day.isoformat(),
            commit_count=counts[0],
            additions=counts[1],
            deletions=counts[2],
        )
        for day, counts in sorted(by_day.items())
        if counts[0] > 0
    )


def _project_from_branch(
    *,
    full_name: str,
    short_name: str,
    login: str,
    preference: str,
    default_branch: str,
    pr_count: int,
    start_dt: datetime,
    end_dt: datetime,
) -> tuple[GithubProjectRow, dict[date, tuple[int, int, int]]]:
    pref = normalize_branch_preference(preference, default_branch=default_branch)
    track = resolve_track_branch(pref, default_branch)
    commit_count, additions, deletions, by_day = _branch_period_activity(
        full_name,
        branch=track,
        author=login,
        start_dt=start_dt,
        end_dt=end_dt,
    )
    return (
        GithubProjectRow(
            name=short_name,
            full_name=full_name,
            commit_count=commit_count,
            pr_count=pr_count,
            additions=additions,
            deletions=deletions,
            branch_preference=pref,
            default_branch=default_branch,
            track_branch=track,
            day_stats=_day_stats_from_by_day(by_day),
        ),
        by_day,
    )


def github_preview_for_day(
    preview: GithubHabitsPreview,
    day: date | str,
) -> GithubHabitsPreview:
    """Filter a period preview down to authored commits on one calendar day."""
    if not preview.available:
        return preview
    if isinstance(day, date) and not isinstance(day, datetime):
        day_iso = day.isoformat()
    else:
        day_iso = str(day).strip()
    if not day_iso:
        return preview
    try:
        label = short_period_label(date.fromisoformat(day_iso))
    except ValueError:
        label = day_iso

    rows: list[GithubProjectRow] = []
    for project in preview.projects:
        stat = next((s for s in project.day_stats if s.day == day_iso), None)
        if stat is None or stat.commit_count <= 0:
            continue
        rows.append(
            GithubProjectRow(
                name=project.name,
                full_name=project.full_name,
                commit_count=stat.commit_count,
                pr_count=0,
                additions=stat.additions,
                deletions=stat.deletions,
                branch_preference=project.branch_preference,
                default_branch=project.default_branch,
                track_branch=project.track_branch,
                day_stats=(stat,),
            )
        )
    rows.sort(key=lambda r: (-r.commit_count, -r.additions, r.name.lower()))
    return GithubHabitsPreview(
        available=True,
        login=preview.login,
        period_label=label,
        period_start=preview.period_start,
        period_end=preview.period_end,
        projects=tuple(rows),
        total_commits=sum(p.commit_count for p in rows),
        total_prs=0,
        total_additions=sum(p.additions for p in rows),
        total_deletions=sum(p.deletions for p in rows),
        day_labels=preview.day_labels,
        daily_commits=preview.daily_commits,
        cumulative_commits=preview.cumulative_commits,
        cache_hit=preview.cache_hit,
        elapsed_ms=preview.elapsed_ms,
    )


def _coerce_period_start(value: date | str) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value).strip()
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"Invalid period start: {value}") from exc


def _prefs_fingerprint_from_disk() -> str:
    raw = load_github_branch_prefs()
    prefs = {
        k: v
        for k, v in (
            (str(key).strip(), str(val).strip().lower()) for key, val in raw.items()
        )
        if k and "/" in k and v in BRANCH_PREFS
    }
    return _prefs_fingerprint(prefs)


def _daily_commits_from_projects(
    projects: list[GithubProjectRow] | tuple[GithubProjectRow, ...],
) -> dict[date, int]:
    by_day: dict[date, int] = {}
    for project in projects:
        for stat in project.day_stats:
            try:
                day = date.fromisoformat(stat.day)
            except ValueError:
                continue
            by_day[day] = by_day.get(day, 0) + int(stat.commit_count)
    return by_day


def refresh_github_project_branch(
    *,
    base: GithubHabitsPreview,
    full_name: str,
    preference: str,
    renewal_day: int,
    renewal_time: time_of_day | None = None,
    now: datetime | None = None,
) -> GithubHabitsPreview:
    """Re-count one repo on a new branch; leave sibling projects untouched.

    Updates the on-disk period entry (and prefs fingerprint) without a full
    habits recollect.
    """
    if not base.available or not base.period_start:
        return GithubHabitsPreview.unavailable("No GitHub period to refresh")
    full = str(full_name or "").strip()
    if not full or "/" not in full:
        return GithubHabitsPreview.unavailable("Invalid repository")

    projects = list(base.projects)
    idx = next((i for i, p in enumerate(projects) if p.full_name == full), None)
    if idx is None:
        return GithubHabitsPreview.unavailable(f"Project not in period: {full}")

    existing = projects[idx]
    try:
        start = date.fromisoformat(base.period_start)
    except ValueError:
        return GithubHabitsPreview.unavailable(
            f"Invalid period start: {base.period_start}"
        )
    inclusive_end: date | None = None
    if base.period_end:
        try:
            inclusive_end = date.fromisoformat(base.period_end)
        except ValueError:
            inclusive_end = None
    start_dt, end_dt, axis_end = _github_period_window(
        start,
        renewal_day=renewal_day,
        renewal_time=renewal_time,
        inclusive_end=inclusive_end,
    )
    label_end = inclusive_end or period_end_for(
        start, renewal_day=renewal_day, renewal_time=renewal_time
    )

    when = now or datetime.now().astimezone()
    today = when.astimezone().date()
    t0 = time.perf_counter()
    try:
        login = (base.login or "").strip() or _viewer_login()
        default_branch = (
            existing.default_branch or ""
        ).strip() or _repo_default_branch(full)
        short = full.split("/")[-1]
        row, _by_day = _project_from_branch(
            full_name=full,
            short_name=short,
            login=login,
            preference=preference,
            default_branch=default_branch,
            pr_count=existing.pr_count,
            start_dt=start_dt,
            end_dt=end_dt,
        )
        projects[idx] = GithubProjectRow(
            name=existing.name,
            full_name=row.full_name,
            commit_count=row.commit_count,
            pr_count=row.pr_count,
            additions=row.additions,
            deletions=row.deletions,
            branch_preference=row.branch_preference,
            default_branch=row.default_branch,
            track_branch=row.track_branch,
            day_stats=row.day_stats,
        )
        projects.sort(
            key=lambda r: (-r.commit_count, -r.pr_count, -r.additions, r.name.lower())
        )
        day_labels, daily_commits, cumulative_commits = _build_daily_commit_series(
            _daily_commits_from_projects(projects),
            period_start=start,
            period_end=axis_end,
            as_of=today,
        )
    except RuntimeError as exc:
        return GithubHabitsPreview.unavailable(str(exc))
    except Exception as exc:  # noqa: BLE001 — surfaced in popup
        log.debug("GitHub project branch refresh failed", exc_info=True)
        return GithubHabitsPreview.unavailable(str(exc))

    preview = GithubHabitsPreview(
        available=True,
        login=login,
        period_label=base.period_label
        or period_label(start, renewal_day=renewal_day, renewal_time=renewal_time),
        period_start=start.isoformat(),
        period_end=label_end.isoformat(),
        projects=tuple(projects),
        total_commits=sum(p.commit_count for p in projects),
        total_prs=sum(p.pr_count for p in projects),
        total_additions=sum(p.additions for p in projects),
        total_deletions=sum(p.deletions for p in projects),
        day_labels=day_labels,
        daily_commits=daily_commits,
        cumulative_commits=cumulative_commits,
        elapsed_ms=int((time.perf_counter() - t0) * 1000),
    )
    _save_cache(
        preview,
        renewal_day=renewal_day,
        renewal_time=renewal_time,
        prefs_fingerprint=_prefs_fingerprint_from_disk(),
        keep_sibling_periods=True,
    )
    return preview


def collect_github_habits_preview(
    *,
    renewal_day: int,
    renewal_time: time_of_day | None = None,
    use_cache: bool = True,
    now: datetime | None = None,
    branch_prefs: dict[str, str] | None = None,
    period_start: date | str | None = None,
    period_end: date | str | None = None,
) -> GithubHabitsPreview:
    """Aggregate authored commits (per tracking branch) + PRs for a billing period.

    ``period_start`` selects a historical Cursor billing window; omit it for the
    period containing ``now``. ``period_end`` overrides the natural inclusive
    end (used when a plan change truncates the prior cycle). Results merge into
    the multi-period on-disk cache.
    """
    t0 = time.perf_counter()
    when = now or datetime.now().astimezone()
    today = when.astimezone().date()
    current_start = period_start_for(
        when, renewal_day=renewal_day, renewal_time=renewal_time
    )
    try:
        start = (
            current_start
            if period_start is None
            else _coerce_period_start(period_start)
        )
    except ValueError as exc:
        return GithubHabitsPreview.unavailable(str(exc))
    natural_end = period_end_for(
        start, renewal_day=renewal_day, renewal_time=renewal_time
    )
    inclusive_end: date | None = None
    if period_end is not None and str(period_end).strip():
        try:
            inclusive_end = _coerce_period_start(period_end)
        except ValueError as exc:
            return GithubHabitsPreview.unavailable(str(exc))
        if inclusive_end < start:
            inclusive_end = start
    start_dt, end_dt, axis_end = _github_period_window(
        start,
        renewal_day=renewal_day,
        renewal_time=renewal_time,
        inclusive_end=inclusive_end,
    )
    # ``period_end`` stays the habits-aligned inclusive end (cache / focus key).
    # The display label may extend onto the renewal day when the clock window does.
    if inclusive_end is not None and inclusive_end < natural_end:
        label_end = inclusive_end
        label = period_range_label(start, label_end)
    else:
        label_end = natural_end
        label = (
            period_range_label(start, axis_end)
            if axis_end != natural_end
            else period_label(start, renewal_day=renewal_day, renewal_time=renewal_time)
        )
    raw_prefs = branch_prefs if branch_prefs is not None else load_github_branch_prefs()
    prefs = {
        k: v
        for k, v in (
            (str(key).strip(), str(val).strip().lower())
            for key, val in raw_prefs.items()
        )
        if k and "/" in k and v in BRANCH_PREFS
    }
    fingerprint = _prefs_fingerprint(prefs)
    is_current_period = start == current_start and label_end == natural_end

    if use_cache:
        # Soft TTL only for the live period; historical months stay until prefs change.
        cached = _load_cache(
            renewal_day=renewal_day,
            renewal_time=renewal_time,
            period_start=start,
            prefs_fingerprint=fingerprint,
            max_age_s=_CACHE_MAX_AGE_S if is_current_period else None,
            expected_period_end=label_end,
        )
        # Return whatever we have — even pre-day-stats entries — so graph clicks /
        # habits polls do not re-hammer gh. Callers that need day_stats can pass
        # use_cache=False once to upgrade a period.
        if cached is not None:
            return cached

    try:
        login = _viewer_login()
        discovered_commits = _search_authored_commits(
            login, start_dt=start_dt, end_dt=end_dt
        )
        pr_login, pr_counts = _fetch_pr_counts(start_dt=start_dt, end_dt=end_dt)
        if pr_login:
            login = pr_login
        repos = _discover_repos(discovered_commits, pr_counts)
        rows: list[GithubProjectRow] = []
        commits_by_day: dict[date, int] = {}
        for full_name, short in repos.items():
            default_branch = _repo_default_branch(full_name)
            preference = prefs.get(full_name, default_branch_preference(default_branch))
            row, by_day = _project_from_branch(
                full_name=full_name,
                short_name=short,
                login=login,
                preference=preference,
                default_branch=default_branch,
                pr_count=int(pr_counts.get(full_name, 0)),
                start_dt=start_dt,
                end_dt=end_dt,
            )
            rows.append(row)
            for day, (count, _add, _dele) in by_day.items():
                commits_by_day[day] = commits_by_day.get(day, 0) + count
        short_counts: dict[str, int] = {}
        for row in rows:
            short_counts[row.name] = short_counts.get(row.name, 0) + 1
        projects = [
            GithubProjectRow(
                name=_display_name(row.name, row.full_name, short_counts),
                full_name=row.full_name,
                commit_count=row.commit_count,
                pr_count=row.pr_count,
                additions=row.additions,
                deletions=row.deletions,
                branch_preference=row.branch_preference,
                default_branch=row.default_branch,
                track_branch=row.track_branch,
                day_stats=row.day_stats,
            )
            for row in rows
        ]
        projects.sort(
            key=lambda r: (-r.commit_count, -r.pr_count, -r.additions, r.name.lower())
        )
        day_labels, daily_commits, cumulative_commits = _build_daily_commit_series(
            commits_by_day,
            period_start=start,
            period_end=axis_end,
            as_of=today,
        )
    except RuntimeError as exc:
        return GithubHabitsPreview.unavailable(str(exc))
    except Exception as exc:  # noqa: BLE001 — surfaced in popup
        log.debug("GitHub summary failed", exc_info=True)
        return GithubHabitsPreview.unavailable(str(exc))

    preview = GithubHabitsPreview(
        available=True,
        login=login,
        period_label=label,
        period_start=start.isoformat(),
        period_end=label_end.isoformat(),
        projects=tuple(projects),
        total_commits=sum(p.commit_count for p in projects),
        total_prs=sum(p.pr_count for p in projects),
        total_additions=sum(p.additions for p in projects),
        total_deletions=sum(p.deletions for p in projects),
        day_labels=day_labels,
        daily_commits=daily_commits,
        cumulative_commits=cumulative_commits,
        elapsed_ms=int((time.perf_counter() - t0) * 1000),
    )
    _save_cache(
        preview,
        renewal_day=renewal_day,
        renewal_time=renewal_time,
        prefs_fingerprint=fingerprint,
    )
    return preview
