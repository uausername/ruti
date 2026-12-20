"""The Codex segment of the status line (Administrator, 16.12)."""

from __future__ import annotations

from ruti import statusline

NOW = 1_800_000_000.0


def test_codex_blocked_shows_stop_sign():
    r = {"captured_at_epoch": NOW - 60,
         "five_hour": {"used_percentage": 81, "resets_at": NOW + 3600},
         "seven_day": {"used_percentage": 85, "resets_at": NOW + 86400}}
    text = statusline.codex_text(r, NOW)
    assert text.startswith("cx 81%/5h 85%/7d") and "⛔ till" in text


def test_codex_open_and_reset_window():
    r = {"captured_at_epoch": NOW - 60,
         "five_hour": {"used_percentage": 90, "resets_at": NOW - 1},
         "seven_day": {"used_percentage": 20, "resets_at": NOW + 86400}}
    assert statusline.codex_text(r, NOW) == "cx 5h reset 20%/7d"


def test_codex_stale_reading_says_probe():
    r = {"captured_at_epoch": NOW - 4 * 86400,
         "seven_day": {"used_percentage": 85, "resets_at": NOW + 86400}}
    text = statusline.codex_text(r, NOW)
    assert text.startswith("cx ?") and "probe <=2" in text and "⛔" not in text


def test_codex_no_reading():
    assert statusline.codex_text({}, NOW) is None
