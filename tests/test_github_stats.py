"""Unit tests for GitHub billing-period activity aggregation."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, time, timezone
from pathlib import Path
from unittest.mock import patch

from cursor_spend_tray.github_stats import (
    BRANCH_PREF_DEV,
    BRANCH_PREF_MAIN,
    BRANCH_PREF_STAGING,
    CACHE_VERSION,
    GithubDayStat,
    GithubHabitsPreview,
    GithubProjectRow,
    _CACHE_MAX_AGE_S,
    _build_daily_commit_series,
    _commit_day,
    _is_merge_commit,
    _load_cache,
    _prefs_fingerprint,
    _save_cache,
    collect_github_habits_preview,
    default_branch_preference,
    github_preview_for_day,
    normalize_branch_preference,
    peek_cached_github_habits_preview,
    refresh_github_project_branch,
    resolve_track_branch,
)


class BranchPreferenceTests(unittest.TestCase):
    def test_default_pref_follows_repo_default(self) -> None:
        self.assertEqual(default_branch_preference("main"), BRANCH_PREF_MAIN)
        self.assertEqual(default_branch_preference("dev"), BRANCH_PREF_DEV)
        self.assertEqual(default_branch_preference("staging"), BRANCH_PREF_STAGING)
        self.assertEqual(default_branch_preference("master"), BRANCH_PREF_MAIN)

    def test_normalize_maps_auto_to_default(self) -> None:
        self.assertEqual(
            normalize_branch_preference("auto", default_branch="dev"),
            BRANCH_PREF_DEV,
        )
        self.assertEqual(
            normalize_branch_preference("main", default_branch="dev"),
            BRANCH_PREF_MAIN,
        )
        self.assertEqual(
            normalize_branch_preference("staging", default_branch="main"),
            BRANCH_PREF_STAGING,
        )
        self.assertEqual(
            normalize_branch_preference("auto", default_branch="staging"),
            BRANCH_PREF_STAGING,
        )
        self.assertEqual(resolve_track_branch(BRANCH_PREF_DEV), "dev")
        self.assertEqual(resolve_track_branch(BRANCH_PREF_STAGING), "staging")


class MergeCommitTests(unittest.TestCase):
    def test_parents_mark_merge(self) -> None:
        self.assertTrue(
            _is_merge_commit({"parents": [{}, {}], "commit": {"message": "x"}})
        )
        self.assertFalse(
            _is_merge_commit({"parents": [{}], "commit": {"message": "feat: x"}})
        )


class CommitDaySeriesTests(unittest.TestCase):
    def test_commit_day_prefers_author_local_calendar(self) -> None:
        day = _commit_day(
            {
                "commit": {
                    "author": {"date": "2026-10-20T12:30:00Z"},
                    "committer": {"date": "2026-10-21T01:00:00Z"},
                }
            }
        )
        expected = (
            datetime(2026, 10, 20, 12, 30, tzinfo=timezone.utc).astimezone().date()
        )
        self.assertEqual(day, expected)

    def test_build_daily_series_fills_gaps_and_cumulative(self) -> None:
        labels, daily, cumulative = _build_daily_commit_series(
            {date(2026, 10, 19): 2, date(2026, 10, 21): 3},
            period_start=date(2026, 10, 19),
            period_end=date(2026, 11, 18),
            as_of=date(2026, 10, 21),
        )
        self.assertEqual(labels, ("Oct 19", "Oct 20", "Oct 21"))
        self.assertEqual(daily, (2.0, 0.0, 3.0))
        self.assertEqual(cumulative, (2.0, 2.0, 5.0))


class CollectGithubHabitsPreviewTests(unittest.TestCase):
    def test_unavailable_when_gh_missing(self) -> None:
        with patch("cursor_spend_tray.github_stats.shutil.which", return_value=None):
            preview = collect_github_habits_preview(
                renewal_day=19,
                renewal_time=time(20, 0),
                use_cache=False,
                now=datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc),
            )
        self.assertFalse(preview.available)
        self.assertIn("gh CLI", preview.error_message)

    def test_period_end_override_truncates_window(self) -> None:
        """Plan-change stubs must not query through the natural period end."""
        with (
            patch(
                "cursor_spend_tray.github_stats._viewer_login",
                return_value="dev",
            ),
            patch(
                "cursor_spend_tray.github_stats._search_authored_commits",
                return_value=[],
            ) as search,
            patch(
                "cursor_spend_tray.github_stats._fetch_pr_counts",
                return_value=("dev", {}),
            ) as prs,
            patch("cursor_spend_tray.github_stats._save_cache"),
            patch(
                "cursor_spend_tray.github_stats._load_cache",
                return_value=None,
            ),
        ):
            preview = collect_github_habits_preview(
                renewal_day=19,
                renewal_time=time(20, 0),
                use_cache=False,
                now=datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc),
                period_start=date(2026, 10, 19),
                period_end=date(2026, 11, 14),
            )

        self.assertTrue(preview.available)
        self.assertEqual(preview.period_start, "2026-10-19")
        self.assertEqual(preview.period_end, "2026-11-14")
        self.assertEqual(preview.period_label, "Oct 19–Nov 14, 2026")
        search.assert_called_once()
        # Truncated cut is renewal clock on the cut day (exclusive).
        end_dt = search.call_args.kwargs["end_dt"]
        self.assertEqual(end_dt.date(), date(2026, 11, 14))
        self.assertEqual(end_dt.hour, 20)
        prs.assert_called_once()
        self.assertEqual(prs.call_args.kwargs["end_dt"], end_dt)

    def test_renewal_clock_extends_natural_window_onto_reset_day(self) -> None:
        """Events before the reset clock on renewal day stay in the ending period."""
        from cursor_spend_tray.github_stats import _github_period_window

        local = datetime.now().astimezone().tzinfo or timezone.utc
        start_dt, end_dt, axis_end = _github_period_window(
            date(2026, 11, 14),
            renewal_day=14,
            renewal_time=time(17, 30),
            inclusive_end=None,
        )
        self.assertEqual(start_dt, datetime(2026, 11, 14, 17, 30, tzinfo=local))
        self.assertEqual(end_dt, datetime(2026, 12, 14, 17, 30, tzinfo=local))
        self.assertEqual(axis_end, date(2026, 12, 14))

    def test_pr_counts_drop_created_after_renewal_clock(self) -> None:
        from cursor_spend_tray.github_stats import _fetch_pr_counts

        local = datetime.now().astimezone().tzinfo or timezone.utc
        start_dt = datetime(2026, 11, 14, 17, 30, tzinfo=local)
        end_dt = datetime(2026, 12, 14, 17, 30, tzinfo=local)
        nodes = [
            {
                "createdAt": "2026-12-14T14:00:00+02:00",  # before 17:30
                "repository": {"nameWithOwner": "acme/before"},
            },
            {
                "createdAt": "2026-12-14T18:00:00+02:00",  # after 17:30
                "repository": {"nameWithOwner": "acme/after"},
            },
        ]

        def fake_graphql(query: str, variables: dict | None = None) -> dict:
            del query, variables
            return {
                "viewer": {"login": "dev"},
                "search": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": nodes,
                },
            }

        with patch(
            "cursor_spend_tray.github_stats._run_gh_graphql",
            side_effect=fake_graphql,
        ):
            login, counts = _fetch_pr_counts(start_dt=start_dt, end_dt=end_dt)

        self.assertEqual(login, "dev")
        self.assertEqual(counts, {"acme/before": 1})

    def test_sums_authored_commit_stats_on_selected_branch(self) -> None:
        discovered = [
            {
                "sha": "ignore",
                "parents": [{}],
                "commit": {"message": "other"},
                "repository": {
                    "full_name": "acme/frontend",
                    "name": "frontend",
                },
            }
        ]

        with (
            patch(
                "cursor_spend_tray.github_stats._viewer_login",
                return_value="dev",
            ),
            patch(
                "cursor_spend_tray.github_stats._search_authored_commits",
                return_value=discovered,
            ),
            patch(
                "cursor_spend_tray.github_stats._fetch_pr_counts",
                return_value=("dev", {"acme/frontend": 2}),
            ),
            patch(
                "cursor_spend_tray.github_stats._repo_default_branch",
                return_value="main",
            ),
            patch(
                "cursor_spend_tray.github_stats._branch_period_activity",
                return_value=(7, 1004, 261, {date(2026, 10, 20): (7, 1004, 261)}),
            ) as activity,
            patch("cursor_spend_tray.github_stats._save_cache"),
            patch(
                "cursor_spend_tray.github_stats._load_cache",
                return_value=None,
            ),
        ):
            preview = collect_github_habits_preview(
                renewal_day=19,
                renewal_time=time(20, 0),
                use_cache=False,
                now=datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc),
                branch_prefs={"acme/frontend": BRANCH_PREF_DEV},
            )

        self.assertTrue(preview.available)
        self.assertEqual(preview.period_start, date(2026, 10, 19).isoformat())
        self.assertEqual(preview.total_commits, 7)
        self.assertEqual(preview.total_prs, 2)
        self.assertEqual(preview.total_additions, 1004)
        self.assertEqual(preview.total_deletions, 261)
        self.assertGreaterEqual(len(preview.day_labels), 2)
        self.assertEqual(len(preview.day_labels), len(preview.daily_commits))
        self.assertEqual(sum(preview.daily_commits), 7.0)
        self.assertEqual(preview.cumulative_commits[-1], 7.0)
        row = preview.projects[0]
        self.assertIsInstance(row, GithubProjectRow)
        self.assertEqual(row.branch_preference, BRANCH_PREF_DEV)
        self.assertEqual(row.track_branch, "dev")
        activity.assert_called_once()
        self.assertEqual(activity.call_args.kwargs["branch"], "dev")
        self.assertEqual(activity.call_args.kwargs["author"], "dev")
        self.assertIsInstance(preview, GithubHabitsPreview)


class GithubHabitsCacheTtlTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self._data_dir = patch(
            "cursor_spend_tray.github_stats.data_dir", return_value=self.root
        )
        self._data_dir.start()
        self.preview = GithubHabitsPreview(
            available=True,
            login="dev",
            period_label="Oct 19 – Nov 18",
            period_start=date(2026, 10, 19).isoformat(),
            period_end=date(2026, 11, 18).isoformat(),
            projects=(
                GithubProjectRow(
                    name="cursor-spend-tray",
                    full_name="its-tech-nik/cursor-spend-tray",
                    commit_count=6,
                    pr_count=1,
                    additions=10,
                    deletions=2,
                ),
            ),
            total_commits=6,
            total_prs=1,
            total_additions=10,
            total_deletions=2,
        )
        self.prefs_fp = _prefs_fingerprint({})
        self.fetched_at = 1_700_000_000.0

    def tearDown(self) -> None:
        self._data_dir.stop()
        self._tmpdir.cleanup()

    def _write_cache(self, *, fetched_at: float | None) -> None:
        _save_cache(
            self.preview,
            renewal_day=19,
            renewal_time=time(20, 0),
            prefs_fingerprint=self.prefs_fp,
            fetched_at=fetched_at if fetched_at is not None else self.fetched_at,
        )
        if fetched_at is None:
            # Simulate a pre-TTL cache file with no stamp.
            path = self.root / "github-habits-cache.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            periods = payload.get("periods") or {}
            entry = periods.get(self.preview.period_start)
            if isinstance(entry, dict):
                entry.pop("fetched_at", None)
            path.write_text(json.dumps(payload), encoding="utf-8")

    def test_fresh_cache_is_a_hit(self) -> None:
        self._write_cache(fetched_at=self.fetched_at)
        cached = _load_cache(
            renewal_day=19,
            renewal_time=time(20, 0),
            period_start=date(2026, 10, 19),
            prefs_fingerprint=self.prefs_fp,
            now=self.fetched_at + 30,
        )
        self.assertIsNotNone(cached)
        assert cached is not None
        self.assertEqual(cached.total_commits, 6)
        self.assertTrue(cached.cache_hit)

    def test_aged_cache_misses_so_worker_revalidates(self) -> None:
        self._write_cache(fetched_at=self.fetched_at)
        cached = _load_cache(
            renewal_day=19,
            renewal_time=time(20, 0),
            period_start=date(2026, 10, 19),
            prefs_fingerprint=self.prefs_fp,
            now=self.fetched_at + _CACHE_MAX_AGE_S + 1,
        )
        self.assertIsNone(cached)

    def test_missing_fetched_at_misses(self) -> None:
        self._write_cache(fetched_at=None)
        cached = _load_cache(
            renewal_day=19,
            renewal_time=time(20, 0),
            period_start=date(2026, 10, 19),
            prefs_fingerprint=self.prefs_fp,
            now=self.fetched_at,
        )
        self.assertIsNone(cached)

    def test_peek_returns_stale_cache_for_hydrate(self) -> None:
        self._write_cache(fetched_at=self.fetched_at)
        # Age past TTL — collect would miss, but hydrate still paints.
        peeked = peek_cached_github_habits_preview()
        self.assertIsNotNone(peeked)
        assert peeked is not None
        self.assertEqual(peeked.total_commits, 6)
        self.assertEqual(peeked.projects[0].commit_count, 6)
        # Sanity: version stamped.
        raw = json.loads(
            (self.root / "github-habits-cache.json").read_text(encoding="utf-8")
        )
        self.assertEqual(raw["version"], CACHE_VERSION)

    def test_collect_requeries_when_cache_aged(self) -> None:
        self._write_cache(fetched_at=self.fetched_at)
        discovered = [
            {
                "sha": "abc",
                "parents": [{}],
                "commit": {"message": "feat"},
                "repository": {
                    "full_name": "its-tech-nik/cursor-spend-tray",
                    "name": "cursor-spend-tray",
                },
            }
        ]
        with (
            patch(
                "cursor_spend_tray.github_stats.time.time",
                return_value=self.fetched_at + _CACHE_MAX_AGE_S + 5,
            ),
            patch(
                "cursor_spend_tray.github_stats._viewer_login",
                return_value="dev",
            ),
            patch(
                "cursor_spend_tray.github_stats._search_authored_commits",
                return_value=discovered,
            ),
            patch(
                "cursor_spend_tray.github_stats._fetch_pr_counts",
                return_value=("dev", {}),
            ),
            patch(
                "cursor_spend_tray.github_stats._repo_default_branch",
                return_value="main",
            ),
            patch(
                "cursor_spend_tray.github_stats._branch_period_activity",
                return_value=(11, 50, 10, {date(2026, 11, 1): (11, 50, 10)}),
            ) as activity,
        ):
            preview = collect_github_habits_preview(
                renewal_day=19,
                renewal_time=time(20, 0),
                use_cache=True,
                now=datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc),
                branch_prefs={},
            )
        self.assertTrue(preview.available)
        self.assertFalse(preview.cache_hit)
        self.assertEqual(preview.total_commits, 11)
        self.assertEqual(sum(preview.daily_commits), 11.0)
        self.assertTrue(preview.has_day_stats())
        self.assertEqual(preview.projects[0].day_stats[0].day, "2026-11-01")
        activity.assert_called_once()

    def test_saving_one_period_preserves_siblings(self) -> None:
        self._write_cache(fetched_at=self.fetched_at)
        older = GithubHabitsPreview(
            available=True,
            login="dev",
            period_label="Sep 19 – Oct 18",
            period_start=date(2026, 9, 19).isoformat(),
            period_end=date(2026, 10, 18).isoformat(),
            projects=(),
            total_commits=2,
            total_prs=0,
            total_additions=4,
            total_deletions=1,
        )
        _save_cache(
            older,
            renewal_day=19,
            renewal_time=time(20, 0),
            prefs_fingerprint=self.prefs_fp,
            fetched_at=self.fetched_at,
        )
        peeked_new = peek_cached_github_habits_preview(period_start=date(2026, 10, 19))
        peeked_old = peek_cached_github_habits_preview(period_start=date(2026, 9, 19))
        self.assertIsNotNone(peeked_new)
        self.assertIsNotNone(peeked_old)
        assert peeked_new is not None and peeked_old is not None
        self.assertEqual(peeked_new.total_commits, 6)
        self.assertEqual(peeked_old.total_commits, 2)

    def test_historical_period_cache_ignores_ttl(self) -> None:
        older = GithubHabitsPreview(
            available=True,
            login="dev",
            period_label="Sep 19 – Oct 18",
            period_start=date(2026, 9, 19).isoformat(),
            period_end=date(2026, 10, 18).isoformat(),
            projects=(
                GithubProjectRow(
                    name="legacy",
                    full_name="acme/legacy",
                    commit_count=3,
                    day_stats=(
                        GithubDayStat(
                            day="2026-09-20",
                            commit_count=3,
                            additions=0,
                            deletions=0,
                        ),
                    ),
                ),
            ),
            total_commits=3,
            total_prs=0,
            total_additions=0,
            total_deletions=0,
        )
        _save_cache(
            older,
            renewal_day=19,
            renewal_time=time(20, 0),
            prefs_fingerprint=self.prefs_fp,
            fetched_at=self.fetched_at,
        )
        with (
            patch(
                "cursor_spend_tray.github_stats.time.time",
                return_value=self.fetched_at + _CACHE_MAX_AGE_S + 5,
            ),
            patch(
                "cursor_spend_tray.github_stats._viewer_login",
            ) as viewer,
        ):
            preview = collect_github_habits_preview(
                renewal_day=19,
                renewal_time=time(20, 0),
                use_cache=True,
                now=datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc),
                branch_prefs={},
                period_start=date(2026, 9, 19),
            )
        self.assertTrue(preview.available)
        self.assertTrue(preview.cache_hit)
        self.assertEqual(preview.total_commits, 3)
        viewer.assert_not_called()

    def test_peek_by_period_start(self) -> None:
        self._write_cache(fetched_at=self.fetched_at)
        hit = peek_cached_github_habits_preview(period_start="2026-10-19")
        miss = peek_cached_github_habits_preview(period_start="2026-01-19")
        self.assertIsNotNone(hit)
        self.assertIsNone(miss)


class GithubPreviewForDayTests(unittest.TestCase):
    def test_filters_projects_to_selected_day(self) -> None:
        preview = GithubHabitsPreview(
            available=True,
            login="dev",
            period_label="Oct 19 – Nov 18",
            period_start="2026-10-19",
            period_end="2026-11-18",
            projects=(
                GithubProjectRow(
                    name="alpha",
                    full_name="acme/alpha",
                    commit_count=5,
                    pr_count=1,
                    additions=40,
                    deletions=4,
                    day_stats=(
                        GithubDayStat(
                            day="2026-10-20",
                            commit_count=2,
                            additions=10,
                            deletions=1,
                        ),
                        GithubDayStat(
                            day="2026-10-21",
                            commit_count=3,
                            additions=30,
                            deletions=3,
                        ),
                    ),
                ),
                GithubProjectRow(
                    name="beta",
                    full_name="acme/beta",
                    commit_count=1,
                    pr_count=0,
                    additions=5,
                    deletions=0,
                    day_stats=(
                        GithubDayStat(
                            day="2026-10-21",
                            commit_count=1,
                            additions=5,
                            deletions=0,
                        ),
                    ),
                ),
            ),
            total_commits=6,
            total_prs=1,
            total_additions=45,
            total_deletions=4,
        )
        day = github_preview_for_day(preview, "2026-10-21")
        self.assertTrue(day.available)
        self.assertEqual(day.period_label, "Oct 21")
        self.assertEqual(day.total_commits, 4)
        self.assertEqual(day.total_prs, 0)
        self.assertEqual(day.total_additions, 35)
        self.assertEqual(day.total_deletions, 3)
        self.assertEqual([p.name for p in day.projects], ["alpha", "beta"])
        self.assertEqual(day.projects[0].commit_count, 3)
        empty = github_preview_for_day(preview, "2026-10-22")
        self.assertEqual(empty.total_commits, 0)
        self.assertEqual(empty.projects, ())


class RefreshGithubProjectBranchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self._data_dir = patch(
            "cursor_spend_tray.github_stats.data_dir", return_value=self.root
        )
        self._data_dir.start()
        self.base = GithubHabitsPreview(
            available=True,
            login="dev",
            period_label="Oct 19 – Nov 18",
            period_start=date(2026, 10, 19).isoformat(),
            period_end=date(2026, 11, 18).isoformat(),
            projects=(
                GithubProjectRow(
                    name="alpha",
                    full_name="acme/alpha",
                    commit_count=5,
                    pr_count=2,
                    additions=40,
                    deletions=4,
                    branch_preference=BRANCH_PREF_MAIN,
                    default_branch="main",
                    track_branch="main",
                    day_stats=(
                        GithubDayStat(
                            day="2026-10-20",
                            commit_count=5,
                            additions=40,
                            deletions=4,
                        ),
                    ),
                ),
                GithubProjectRow(
                    name="beta",
                    full_name="acme/beta",
                    commit_count=1,
                    pr_count=0,
                    additions=5,
                    deletions=0,
                    branch_preference=BRANCH_PREF_MAIN,
                    default_branch="main",
                    track_branch="main",
                    day_stats=(
                        GithubDayStat(
                            day="2026-10-21",
                            commit_count=1,
                            additions=5,
                            deletions=0,
                        ),
                    ),
                ),
            ),
            total_commits=6,
            total_prs=2,
            total_additions=45,
            total_deletions=4,
        )

    def tearDown(self) -> None:
        self._data_dir.stop()
        self._tmpdir.cleanup()

    def test_refreshes_only_the_requested_project(self) -> None:
        with (
            patch(
                "cursor_spend_tray.github_stats._viewer_login",
                return_value="dev",
            ),
            patch(
                "cursor_spend_tray.github_stats._project_from_branch",
                return_value=(
                    GithubProjectRow(
                        name="alpha",
                        full_name="acme/alpha",
                        commit_count=9,
                        pr_count=2,
                        additions=90,
                        deletions=10,
                        branch_preference=BRANCH_PREF_DEV,
                        default_branch="main",
                        track_branch="dev",
                        day_stats=(
                            GithubDayStat(
                                day="2026-10-20",
                                commit_count=9,
                                additions=90,
                                deletions=10,
                            ),
                        ),
                    ),
                    {},
                ),
            ) as activity,
        ):
            updated = refresh_github_project_branch(
                base=self.base,
                full_name="acme/alpha",
                preference=BRANCH_PREF_DEV,
                renewal_day=19,
                renewal_time=time(20, 0),
                now=datetime(2026, 10, 22, tzinfo=timezone.utc),
            )

        self.assertTrue(updated.available)
        self.assertEqual([p.name for p in updated.projects], ["alpha", "beta"])
        alpha = updated.projects[0]
        beta = updated.projects[1]
        self.assertEqual(alpha.commit_count, 9)
        self.assertEqual(alpha.branch_preference, BRANCH_PREF_DEV)
        self.assertEqual(alpha.pr_count, 2)
        self.assertEqual(beta.commit_count, 1)
        self.assertEqual(beta.additions, 5)
        self.assertEqual(updated.total_commits, 10)
        self.assertEqual(updated.total_additions, 95)
        self.assertEqual(updated.total_deletions, 10)
        activity.assert_called_once()
        self.assertEqual(activity.call_args.kwargs["full_name"], "acme/alpha")
        self.assertEqual(activity.call_args.kwargs["preference"], BRANCH_PREF_DEV)


if __name__ == "__main__":
    unittest.main()
