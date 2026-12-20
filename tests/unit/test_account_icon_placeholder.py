"""{account_icon} and the show_account_type_icons setting (suggestion #289).

The member's game-mode badge, from the same source as the clan chat bridge.
The placeholder is always filled ("" for a normal or unknown account); the
group setting additionally leads {player_name} with it, so default designs
show it without an edit, and the message text keeps it too.
"""
import importlib.util
import os
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

for _name in ("services.contribution_notifications", "services.event_notifications"):
    if _name not in sys.modules:
        sys.modules[_name] = MagicMock()

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_spec = importlib.util.spec_from_file_location(
    "_notification_account_icon_under_test",
    os.path.join(_REPO, "services", "notification_service.py"))
ns = importlib.util.module_from_spec(_spec)
sys.modules["_notification_account_icon_under_test"] = ns
_spec.loader.exec_module(ns)

HELM = "<:ironman:1555909692172148917>"
LINK = "[Rinev](https://www.droptracker.io/players/5755565)"


@pytest.fixture
def env(monkeypatch):
    state = {"type": "ironman", "setting": None}
    bridge = types.ModuleType("services.clan_chat_bridge")
    bridge.account_badge = lambda t: HELM if t and t != "normal" else ""
    monkeypatch.setitem(sys.modules, "services.clan_chat_bridge", bridge)
    from utils import clan_ranks, group_config as gc

    monkeypatch.setattr(clan_ranks, "account_type_for_group_member",
                        lambda _s, _g, _name: state["type"])
    monkeypatch.setattr(gc, "get", lambda _s, _g, key, default=None:
                        state["setting"] if key == "show_account_type_icons" else default)
    service = ns.NotificationService(MagicMock(), MagicMock())
    return service, state


def _apply(service, values=None):
    values = {"{player_name}": LINK} if values is None else values
    service._apply_account_icon(MagicMock(), SimpleNamespace(group_id=463),
                                {"player_name": "Rinev"}, values)
    return values


def test_placeholder_is_filled_but_the_name_is_untouched_by_default(env):
    service, _ = env
    values = _apply(service)
    assert values["{account_icon}"] == HELM
    assert values["{player_name}"] == LINK


def test_setting_leads_the_name_with_the_icon(env):
    service, state = env
    state["setting"] = "true"
    assert _apply(service)["{player_name}"] == f"{HELM} {LINK}"


@pytest.mark.parametrize("account_type", [None, "normal"])
def test_no_icon_for_normal_or_unknown_accounts(env, account_type):
    service, state = env
    state["type"], state["setting"] = account_type, "true"
    values = _apply(service)
    assert values["{account_icon}"] == ""
    assert values["{player_name}"] == LINK


def test_a_lookup_failure_never_fails_the_send(env, monkeypatch):
    service, _ = env
    from utils import clan_ranks

    def _boom(*_a):
        raise RuntimeError("db down")

    monkeypatch.setattr(clan_ranks, "account_type_for_group_member", _boom)
    assert _apply(service)["{account_icon}"] == ""


def test_message_text_keeps_the_icon_only_when_the_setting_put_it_there(env):
    service, state = env
    off = _apply(service)
    assert service._with_account_icon(off, "@Rinev") == "@Rinev"
    state["setting"] = "true"
    on = _apply(service)
    assert service._with_account_icon(on, "@Rinev") == f"{HELM} @Rinev"


def test_every_sender_fills_it():
    src = open(os.path.join(_REPO, "services", "notification_service.py")).read()
    assert src.count("self._apply_account_icon(db_session, notification, data, ") == \
        src.count("self._plugin_version_placeholder_map(data))")
