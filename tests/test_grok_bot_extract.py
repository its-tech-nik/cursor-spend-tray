"""Unit tests for usage-meter text patterns used by the scraper."""

from __future__ import annotations

import re
import unittest


def pick_of_pct(body: str, label: str) -> int | None:
    """Python mirror of EXTRACT_JS pickOfPct (v2: '70% of Grok Models')."""
    esc = re.escape(label)
    m = re.search(rf"(\d{{1,3}})%\s*of\s+{esc}", body, re.I)
    return int(m.group(1)) if m else None


def pick_used_pct(body: str, label: str) -> int | None:
    """Python mirror of EXTRACT_JS pickUsedPct (legacy: 'Label … N% used')."""
    esc = re.escape(label)
    m = re.search(rf"{esc}[\s\S]{{0,240}}?(\d{{1,3}})%\s*used", body, re.I)
    return int(m.group(1)) if m else None


def pick_grok_reset_hint(body: str) -> str | None:
    m = re.search(r"Grok Bot[\s\S]{0,500}?Resets\s+([^\n]+)", body, re.I)
    return m.group(1).strip() if m else None


V2_SAMPLE = """
Pro+
$60/mo
Renews Dec 14, 2026
70%
of Grok Models
Resets Dec 14, 2026 (UTC)
0%
of Other Models
Monthly included usage
"""

LEGACY_SAMPLE = """
Included in Pro
Cursor Models
Includes Cursor Grok
42% used
Other Models
17% used

Grok Bot
Included in Pro. Learn more
Weekly usage                    13% used
Resets Nov 1 (3 days left)
Grok Bot pauses at the limit until it resets.
"""


class V2ExtractTests(unittest.TestCase):
    def test_picks_grok_and_other_of_pct(self) -> None:
        self.assertEqual(pick_of_pct(V2_SAMPLE, "Grok Models"), 70)
        self.assertEqual(pick_of_pct(V2_SAMPLE, "Other Models"), 0)
        self.assertIsNone(pick_used_pct(V2_SAMPLE, "Grok Bot"))


class LegacyGrokBotExtractTests(unittest.TestCase):
    def test_picks_grok_bot_pct_not_cursor_grok(self) -> None:
        self.assertEqual(pick_used_pct(LEGACY_SAMPLE, "Grok Bot"), 13)
        self.assertEqual(pick_used_pct(LEGACY_SAMPLE, "Cursor Models"), 42)
        self.assertEqual(pick_used_pct(LEGACY_SAMPLE, "Other Models"), 17)

    def test_picks_weekly_reset_hint(self) -> None:
        self.assertEqual(pick_grok_reset_hint(LEGACY_SAMPLE), "Nov 1 (3 days left)")

    def test_missing_grok_section(self) -> None:
        body = "Cursor Models\n10% used\nOther Models\n5% used\n"
        self.assertIsNone(pick_used_pct(body, "Grok Bot"))
        self.assertIsNone(pick_grok_reset_hint(body))


if __name__ == "__main__":
    unittest.main()
