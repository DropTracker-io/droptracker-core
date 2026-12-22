"""Kill counts for monsters the game announces none for (suggestion #292).

Shown on posts, marked as a guess unless they are the game's own, and kept
apart from the real kill count so they can never reach a player's stats.
"""
import importlib.util
import os
import re
import sys
from unittest.mock import MagicMock

import pytest

from utils.display_kc import SHOW_ESTIMATED_KC_KEY, display_kc_fields, kc_for_post

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for _name in ("services.contribution_notifications", "services.event_notifications"):
    if _name not in sys.modules:
        sys.modules[_name] = MagicMock()
_spec = importlib.util.spec_from_file_location(
    "_notification_display_kc_under_test",
    os.path.join(_REPO, "services", "notification_service.py"))
ns = importlib.util.module_from_spec(_spec)
sys.modules["_notification_display_kc_under_test"] = ns
_spec.loader.exec_module(ns)

GUESS = {"display_kc": 6262, "display_kc_exact": False}
EXACT = {"display_kc": 413, "display_kc_exact": True}


def test_fields_as_the_plugin_sends_them():
    assert display_kc_fields({"display_kc": "6262", "display_kc_exact": "false"}) == GUESS
    assert display_kc_fields({"display_kc": "413", "display_kc_exact": "true"}) == EXACT


@pytest.mark.parametrize("raw", [None, "", "N/A", "0", "-4", "99999999999"])
def test_no_usable_count_adds_nothing(raw):
    assert display_kc_fields({"display_kc": raw}) == {}


def test_a_real_count_always_wins():
    assert kc_for_post("1534", GUESS, lambda: True) == "1534"


def test_a_guess_needs_the_setting_and_says_so():
    for missing in (None, "N/A", "0", 0):
        assert kc_for_post(missing, GUESS, lambda: True) == "~6,262"
        assert kc_for_post(missing, GUESS, lambda: False) is None


def test_the_games_own_count_needs_no_setting():
    assert kc_for_post(None, EXACT, lambda: False) == "413"


@pytest.mark.parametrize("setting,shown", [("true", "~6,262"), ("false", None), (None, None)])
def test_the_group_setting_decides(monkeypatch, setting, shown):
    from utils import group_config as gc

    monkeypatch.setattr(gc, "get", lambda _s, _g, key, default=None:
                        setting if key == SHOW_ESTIMATED_KC_KEY else default)
    assert ns.NotificationService._post_kc(None, 463, None, GUESS) == shown


def test_message_lines_keep_the_mark():
    assert ns.NotificationService._kc_text("~6,262") == "~6,262"
    assert ns.NotificationService._kc_text(6262) == "6,262"


def test_a_members_own_dm_never_shows_a_guess():
    assert ns.NotificationService._dm_kc(None, GUESS) is None
    assert ns.NotificationService._dm_kc(None, EXACT) == "413"


@pytest.mark.parametrize("name", ["drop", "clog", "pet"])
def test_only_notifications_carry_it(name):
    """The processors may touch it in one way: copied onto a notification."""
    with open(os.path.join(_REPO, "data", "submissions", f"{name}.py")) as f:
        source = f.read()
    assert len(re.findall(r"\*\*display_kc_fields\(", source)) == 2
    assert '"display_kc' not in source


def test_the_setting_is_off_by_default():
    from web_api.config_registry import get_config_field

    assert get_config_field(SHOW_ESTIMATED_KC_KEY)["default"] is False
