"""Dual-era billing charts: plan-change date must survive later renewals."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, time, timezone
from pathlib import Path
from unittest import mock

from cursor_spend_tray.config import UsageSnapshot, renewal_from_usage_reset
from cursor_spend_tray.popup import (
    _era_boundary_index,
    _merge_composer_usage_series,
    _stitch_era_series,
)
from cursor_spend_tray.usage_csv import (
    UsageCsvPreview,
    UsagePeriodBucket,
    build_usage_preview,
    infer_subscription_eras,
)


def _touch_period(csv_dir: Path, start: date, end: date, *, tokens: int = 0) -> None:
    path = csv_dir / f"{start.isoformat()}_to_{end.isoformat()}.csv"
    body = "Date,Model,Total Tokens\n"
    if tokens:
        local = datetime.now().astimezone().tzinfo or timezone.utc
        stamp = datetime(
            start.year, start.month, start.day, 22, 0, tzinfo=local
        ).isoformat()
        body += f'"{stamp}",auto,{tokens}\n'
    path.write_text(body, encoding="utf-8")


class InferSubscriptionErasTests(unittest.TestCase):
    def test_change_date_from_families_not_latest_auto_stamp(self) -> None:
        """After a plan switch, a later renewal must not move change_date forward."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            csv_dir = root / "usage-csv"
            csv_dir.mkdir()
            # Prior family (day 19) ends with Oct 19 → Nov 18.
            _touch_period(csv_dir, date(2026, 9, 19), date(2026, 10, 18), tokens=100)
            _touch_period(csv_dir, date(2026, 10, 19), date(2026, 11, 18), tokens=200)
            # Parallel re-exports under the new day (ignored for change_date).
            _touch_period(csv_dir, date(2026, 9, 14), date(2026, 10, 13), tokens=50)
            _touch_period(csv_dir, date(2026, 10, 14), date(2026, 11, 13), tokens=60)
            # Real new-era periods after the switch.
            _touch_period(csv_dir, date(2026, 11, 14), date(2026, 12, 13), tokens=300)
            _touch_period(csv_dir, date(2026, 12, 14), date(2027, 1, 13), tokens=40)

            local = datetime.now().astimezone().tzinfo or timezone.utc
            # Auto stamp is the *next* reset (Dec 14) — the bug used this as change_date.
            auto = datetime(2026, 12, 14, 17, 30, tzinfo=local).timestamp()
            manual = datetime(2026, 9, 19, 20, 12, tzinfo=local).timestamp()
            snap = UsageSnapshot(
                usage_reset_at_auto=auto,
                usage_reset_at_manual=manual,
                usage_reset_auto_discover=True,
                renewal_boundary_history=[],
            )

            with mock.patch("cursor_spend_tray.usage_csv.data_dir", return_value=root):
                with mock.patch(
                    "cursor_spend_tray.usage_csv.UsageSnapshot.load", return_value=snap
                ):
                    prev_day, change_date, prev_time = infer_subscription_eras(
                        active_day=14, snap=snap
                    )

        self.assertEqual(prev_day, 19)
        self.assertEqual(change_date, date(2026, 11, 14))
        self.assertEqual(prev_time, renewal_from_usage_reset(manual)[1])

    def test_history_entry_wins_over_family_inference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            csv_dir = root / "usage-csv"
            csv_dir.mkdir()
            _touch_period(csv_dir, date(2026, 10, 19), date(2026, 11, 18), tokens=1)
            _touch_period(csv_dir, date(2026, 11, 14), date(2026, 12, 13), tokens=1)
            _touch_period(csv_dir, date(2026, 12, 14), date(2027, 1, 13), tokens=1)

            since = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc).timestamp()
            snap = UsageSnapshot(
                usage_reset_at_auto=datetime(
                    2026, 12, 14, 17, 30, tzinfo=timezone.utc
                ).timestamp(),
                usage_reset_at_manual=datetime(
                    2026, 9, 19, 20, 12, tzinfo=timezone.utc
                ).timestamp(),
                usage_reset_auto_discover=True,
                renewal_boundary_history=[
                    {"day": 14, "time": "17:30:00", "since": since},
                ],
            )

            with mock.patch("cursor_spend_tray.usage_csv.data_dir", return_value=root):
                prev_day, change_date, _ = infer_subscription_eras(
                    active_day=14, snap=snap
                )

        self.assertEqual(prev_day, 19)
        self.assertEqual(change_date, date(2026, 11, 10))


class BuildUsagePreviewDualEraTests(unittest.TestCase):
    def test_keeps_last_month_after_renewal_on_new_day(self) -> None:
        """Nov 14 period must remain visible after the Dec 14 renewal."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            csv_dir = root / "usage-csv"
            csv_dir.mkdir()
            _touch_period(csv_dir, date(2026, 10, 19), date(2026, 11, 18), tokens=1000)
            _touch_period(csv_dir, date(2026, 11, 14), date(2026, 12, 13), tokens=2000)
            _touch_period(csv_dir, date(2026, 12, 14), date(2027, 1, 13), tokens=300)

            auto = datetime(2026, 12, 14, 17, 30, tzinfo=timezone.utc).timestamp()
            manual = datetime(2026, 9, 19, 20, 12, tzinfo=timezone.utc).timestamp()
            snap = UsageSnapshot(
                usage_reset_at_auto=auto,
                usage_reset_at_manual=manual,
                usage_reset_auto_discover=True,
                renewal_boundary_history=[],
            )

            with mock.patch("cursor_spend_tray.usage_csv.data_dir", return_value=root):
                with mock.patch(
                    "cursor_spend_tray.usage_csv.UsageSnapshot.load", return_value=snap
                ):
                    with mock.patch(
                        "cursor_spend_tray.usage_csv.load_grok_week_peaks",
                        return_value=[],
                    ):
                        preview = build_usage_preview(
                            renewal_day=14, renewal_time=time(17, 30)
                        )

        self.assertTrue(preview.available)
        self.assertEqual(preview.change_date, "2026-11-14")
        starts = [p.period_start for p in preview.periods]
        self.assertIn("2026-11-14", starts)
        self.assertIn("2026-12-14", starts)
        nov = next(p for p in preview.periods if p.period_start == "2026-11-14")
        self.assertEqual(nov.era, "current")
        self.assertEqual(nov.total_tokens, 2000)


class SplitPlanChangeCyclesTests(unittest.TestCase):
    def test_adjacent_eras_keep_separate_slots(self) -> None:
        preview = UsageCsvPreview(
            available=True,
            periods=(
                UsagePeriodBucket(
                    label="Oct 19–Nov 14, 2026",
                    period_start="2026-10-19",
                    period_end="2026-11-14",
                    total_tokens=1_000,
                    era="legacy",
                    renewal_day=19,
                    renewal_time="20:12:00",
                ),
                UsagePeriodBucket(
                    label="Nov 14–Dec 13, 2026",
                    period_start="2026-11-14",
                    period_end="2026-12-13",
                    total_tokens=2_000,
                    era="current",
                    renewal_day=14,
                    renewal_time="17:30:00",
                ),
                UsagePeriodBucket(
                    label="Dec 14, 2026–Jan 13, 2027",
                    period_start="2026-12-14",
                    period_end="2027-01-13",
                    total_tokens=300,
                    era="current",
                    renewal_day=14,
                    renewal_time="17:30:00",
                ),
            ),
            change_date="2026-11-14",
            previous_renewal_day=19,
        )
        labels, starts, tl, tc, *_rest = _merge_composer_usage_series(preview)
        self.assertEqual(starts, ["2026-10-19", "2026-11-14", "2026-12-14"])
        self.assertEqual(
            labels,
            [
                "Oct 19–Nov 14, 2026",
                "Nov 14–Dec 13, 2026",
                "Dec 14, 2026–Jan 13, 2027",
            ],
        )
        # No stacked prior/new on one index.
        for leg, cur in zip(tl, tc, strict=True):
            self.assertFalse(leg is not None and cur is not None)
        self.assertEqual(tl[0], 1000.0)
        self.assertIsNone(tc[0])
        self.assertIsNone(tl[1])
        self.assertEqual(tc[1], 2000.0)
        self.assertEqual(_era_boundary_index(tl, tc), 1)
        self.assertEqual(_stitch_era_series(tl, tc), [1000.0, 2000.0, 300.0])


if __name__ == "__main__":
    unittest.main()
