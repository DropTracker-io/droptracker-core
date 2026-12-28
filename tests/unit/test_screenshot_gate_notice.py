"""Chat notice for a submission a group dropped for having no screenshot.

The notice reads the player's stored plugin settings to name the setting that
skipped the screenshot (suggestion #168), and must never raise.
"""

import json
from unittest.mock import MagicMock

import pytest

from data.submissions.common import screenshot_gate_notice


def _session(screenshots=None, raw=None):
    """A session whose PlayerPluginConfig lookup returns the given settings."""
    if raw is None and screenshots is not None:
        raw = json.dumps({"v": 1, "settings": {"Screenshots": screenshots}})
    session = MagicMock()
    session.query.return_value.filter.return_value.scalar.return_value = raw
    return session


class TestScreenshotGateNotice:
    def test_screenshots_switched_off(self):
        notice = screenshot_gate_notice(
            _session({"screenshots": False}), 7, "Realists", "pet"
        )
        assert notice.startswith("Pet not posted: Realists needs a screenshot.")
        assert "Turn on 'Enable Screenshots'" in notice

    def test_level_below_players_own_minimum(self):
        # The #168 case: clan posts from 50, plugin screenshots from 75, level 55.
        notice = screenshot_gate_notice(
            _session({"screenshots": True, "minLevelToScreenshot": 75}),
            7, "Velayn's clan", "level-up", level=55, group_min_level=50,
        )
        assert "Lower 'Minimum level to screenshot' (now 75) to 50." in notice

    def test_level_hint_omits_target_when_group_min_unknown(self):
        notice = screenshot_gate_notice(
            _session({"screenshots": True, "minLevelToScreenshot": 75}),
            7, "G", "level-up", level=55,
        )
        assert notice.endswith("Lower 'Minimum level to screenshot' (now 75).")

    def test_level_at_or_above_players_minimum_is_not_blamed_on_it(self):
        notice = screenshot_gate_notice(
            _session({"screenshots": True, "minLevelToScreenshot": 75}),
            7, "G", "level-up", level=80, group_min_level=50,
        )
        assert "Minimum level" not in notice
        assert "Check the plugin's Screenshots settings" in notice

    def test_loot_below_players_screenshot_value(self):
        notice = screenshot_gate_notice(
            _session({"screenshots": True, "screenshotValue": 250000}),
            7, "G", "Abyssal whip drop", value=200000,
        )
        assert notice == (
            "Abyssal whip drop not posted: G needs a screenshot. "
            "Lower 'Loot screenshot value' (now 250,000)."
        )

    def test_string_typed_settings_are_read(self):
        notice = screenshot_gate_notice(
            _session({"screenshots": "true", "minLevelToScreenshot": "75"}),
            7, "G", "level-up", level=60, group_min_level=60,
        )
        assert "(now 75)" in notice

    def test_no_snapshot_falls_back_to_generic(self):
        notice = screenshot_gate_notice(_session(raw=None), 7, "G", "death")
        assert notice == (
            "Death not posted: G needs a screenshot. "
            "Check the plugin's Screenshots settings."
        )

    def test_unreadable_snapshot_falls_back_to_generic(self):
        notice = screenshot_gate_notice(_session(raw="{not json"), 7, "G", "quest")
        assert "Check the plugin's Screenshots settings" in notice

    def test_lookup_error_never_raises(self):
        session = MagicMock()
        session.query.side_effect = RuntimeError("db down")
        notice = screenshot_gate_notice(session, 7, "G", "diary")
        assert "Check the plugin's Screenshots settings" in notice

    def test_no_player_id_skips_the_lookup(self):
        session = MagicMock()
        notice = screenshot_gate_notice(session, None, "G", "pet")
        session.query.assert_not_called()
        assert "Check the plugin's Screenshots settings" in notice


class TestNoticeFitsThePluginLimit:
    """The plugin cuts notices at 120 characters, which used to drop the
    advice and leave "Your plugin only takes" (plugin issue #64)."""

    @pytest.mark.parametrize("group", ["Girlinor", "G" * 80])
    @pytest.mark.parametrize("what", ["pet", "Kraken tentacle drop", "x" * 120])
    @pytest.mark.parametrize("shots, kwargs, advice", [
        ({"screenshots": False}, {}, "Turn on 'Enable Screenshots' in the plugin."),
        ({"minLevelToScreenshot": 99}, {"level": 60, "group_min_level": 50},
         "Lower 'Minimum level to screenshot' (now 99) to 50."),
        ({"screenshotValue": 2147483647}, {"value": 155875},
         "Lower 'Loot screenshot value' (now 2,147,483,647)."),
        ({}, {}, "Check the plugin's Screenshots settings."),
    ])
    def test_advice_always_survives(self, group, what, shots, kwargs, advice):
        notice = screenshot_gate_notice(_session(shots), 7, group, what, **kwargs)
        assert len(notice) <= 120
        assert notice.endswith(advice)
        assert "\u2026" not in notice

    def test_issue_64_message(self):
        notice = screenshot_gate_notice(
            _session({"screenshots": True, "screenshotValue": 250000}),
            7, "Girlinor", "Kraken tentacle drop", value=155875,
        )
        assert notice == (
            "Kraken tentacle drop not posted: Girlinor needs a screenshot. "
            "Lower 'Loot screenshot value' (now 250,000)."
        )
