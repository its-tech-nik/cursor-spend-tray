"""Unit tests for tray hover tooltip copy."""

from __future__ import annotations

import unittest

from cursor_spend_tray.app import tray_tooltip
from cursor_spend_tray.config import UsageSnapshot


class TrayTooltipTests(unittest.TestCase):
    def test_waiting_copy_before_first_reading(self) -> None:
        title, body = tray_tooltip(UsageSnapshot(source="none"))
        self.assertEqual(title, "Cursor Spend")
        self.assertEqual(body, "Waiting for the first usage reading…")

    def test_usage_percentages_when_known(self) -> None:
        title, body = tray_tooltip(
            UsageSnapshot(source="cdp", cursor_models_pct=12, other_models_pct=4)
        )
        self.assertEqual(title, "Cursor Spend")
        self.assertEqual(body, "Grok 12% · API 4%")
