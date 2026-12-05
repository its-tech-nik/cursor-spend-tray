"""Unit tests for GitHub project-name fuzzy search."""

from __future__ import annotations

import unittest

from cursor_spend_tray.github_stats import GithubProjectRow
from cursor_spend_tray.popup import (
    _filter_github_projects_by_name,
    _fuzzy_score,
    _sort_github_projects,
)


def _row(name: str, *, commits: int = 0) -> GithubProjectRow:
    return GithubProjectRow(
        name=name,
        full_name=f"acme/{name.split('/')[-1]}",
        commit_count=commits,
    )


class FuzzyScoreTests(unittest.TestCase):
    def test_empty_query_matches(self) -> None:
        self.assertGreater(_fuzzy_score("", "rollout-monorepo"), 0)

    def test_subsequence_match(self) -> None:
        self.assertGreater(_fuzzy_score("rlout", "rollout-monorepo"), 0)
        self.assertEqual(_fuzzy_score("zzz", "rollout-monorepo"), 0)

    def test_boundary_match_scores_higher_than_mid_token(self) -> None:
        # "m" after "-" gets a boundary bonus; "l" inside "rollout" does not.
        boundary = _fuzzy_score("m", "rollout-monorepo")
        mid = _fuzzy_score("l", "rollout-monorepo")
        self.assertGreater(boundary, mid)


class FilterGithubProjectsByNameTests(unittest.TestCase):
    def setUp(self) -> None:
        self.projects = (
            _row("rollout-monorepo", commits=13),
            _row("cursor-spend-tray", commits=8),
            _row("its-tech-nik/notes", commits=2),
        )

    def test_blank_query_keeps_all(self) -> None:
        self.assertEqual(
            _filter_github_projects_by_name(self.projects, "  "),
            list(self.projects),
        )

    def test_filters_by_display_name_only(self) -> None:
        matched = _filter_github_projects_by_name(self.projects, "spend")
        self.assertEqual([p.name for p in matched], ["cursor-spend-tray"])

    def test_multi_token_requires_all(self) -> None:
        matched = _filter_github_projects_by_name(self.projects, "roll mono")
        self.assertEqual([p.name for p in matched], ["rollout-monorepo"])
        self.assertEqual(
            _filter_github_projects_by_name(self.projects, "roll tray"),
            [],
        )

    def test_preserves_incoming_order(self) -> None:
        sorted_rows = _sort_github_projects(self.projects, "commits")
        matched = _filter_github_projects_by_name(sorted_rows, "r")
        self.assertEqual(
            [p.name for p in matched],
            ["rollout-monorepo", "cursor-spend-tray"],
        )


if __name__ == "__main__":
    unittest.main()
