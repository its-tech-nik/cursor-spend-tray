"""GitHub activity day drill-down must clear when explicitly asked."""

from __future__ import annotations

import sys
import unittest

from PyQt6.QtWidgets import QApplication

from cursor_spend_tray.github_stats import (
    GithubDayStat,
    GithubHabitsPreview,
    GithubProjectRow,
)
from cursor_spend_tray.popup import GithubSummaryPreview


def _preview(*, period_start: str = "2026-11-14") -> GithubHabitsPreview:
    return GithubHabitsPreview(
        available=True,
        login="its-tech-nik",
        period_label="Nov 14–Dec 13, 2026",
        period_start=period_start,
        period_end="2026-12-13",
        projects=(
            GithubProjectRow(
                name="rollout-monorepo",
                full_name="Rollout-Video/rollout-monorepo",
                commit_count=12,
                additions=100,
                deletions=10,
                day_stats=(
                    GithubDayStat(
                        day="2026-12-06", commit_count=11, additions=90, deletions=8
                    ),
                    GithubDayStat(
                        day="2026-12-09", commit_count=1, additions=10, deletions=2
                    ),
                ),
            ),
            GithubProjectRow(
                name="cursor-spend-tray",
                full_name="its-tech-nik/cursor-spend-tray",
                commit_count=2,
                additions=50,
                deletions=5,
                day_stats=(
                    GithubDayStat(
                        day="2026-12-06", commit_count=1, additions=30, deletions=3
                    ),
                    GithubDayStat(
                        day="2026-12-09", commit_count=1, additions=20, deletions=2
                    ),
                ),
            ),
            GithubProjectRow(
                name="backend",
                full_name="Symvolaio/backend",
                commit_count=3,
                additions=40,
                deletions=4,
                day_stats=(
                    GithubDayStat(
                        day="2026-12-09", commit_count=3, additions=40, deletions=4
                    ),
                ),
            ),
        ),
        total_commits=17,
        total_prs=1,
        total_additions=190,
        total_deletions=19,
    )


class GithubDayFilterClearTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def test_explicit_none_clears_day_on_same_period_refresh(self) -> None:
        widget = GithubSummaryPreview()
        preview = _preview()
        widget.apply_preview(preview, day="2026-12-06")
        self.assertEqual(widget._focused_day, "2026-12-06")
        self.assertEqual(widget._preview.total_commits, 12)
        self.assertEqual(len(widget._preview.projects), 2)

        # Same-period repaint with day=None (Year toggle / deselect) must restore
        # the full billing window — not keep the Dec 6 drill-down.
        widget.apply_preview(preview, day=None)
        self.assertIsNone(widget._focused_day)
        self.assertEqual(widget._preview.total_commits, 17)
        self.assertEqual(len(widget._preview.projects), 3)

    def test_omitted_day_preserves_drilldown_on_refresh(self) -> None:
        widget = GithubSummaryPreview()
        preview = _preview()
        widget.apply_preview(preview, day="2026-12-06")
        widget.apply_preview(preview)  # omit day → keep drill-down
        self.assertEqual(widget._focused_day, "2026-12-06")
        self.assertEqual(widget._preview.total_commits, 12)


if __name__ == "__main__":
    unittest.main()
