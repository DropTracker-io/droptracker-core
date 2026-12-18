"""Event servers (web184a): channel maps, the applied team config, button replies."""
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _real(module: str):
    """The conftest stubs ``services``; load the real file (stdlib-only at import)."""
    spec = importlib.util.spec_from_file_location(f"_real_{module}", ROOT / "services" / f"{module}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


es = _real("event_servers")


@pytest.fixture(autouse=True)
def _team_discord(monkeypatch):
    monkeypatch.setitem(sys.modules, "services.event_team_discord", _real("event_team_discord"))

CAT, ANN, BOARD = "1583552005182459945", "1583552005182459947", "1583552005182459948"


def test_parse_channels_drops_junk():
    raw = json.dumps({"team_category": CAT, "announcements": int(ANN), "news": "", "bogus": ANN, "admin": "abc"})
    assert es.parse_channels(raw) == {"team_category": CAT, "announcements": ANN}
    assert es.parse_channels("not json") == {}
    assert es.parse_channels(None) == {}


def test_clean_channels_reports_errors():
    clean, errors = es.clean_channels({"leaderboard": BOARD, "nope": "1", "admin": "12"})
    assert clean == {"leaderboard": BOARD}
    assert any("nope" in e for e in errors) and any("admin" in e for e in errors)
    assert es.clean_channels("x")[1]


def test_team_config_keeps_overrides_and_sets_category():
    current = {"captain_config": False, "teams": {"5": {"voice": True}}, "forum_channel_id": "1"}
    out = es.team_discord_config_for({"team_category": CAT}, True, current)
    assert out["roles_enabled"] and out["channels_enabled"] and out["voice_enabled"]
    assert out["category_channel_id"] == CAT and out["forum_channel_id"] is None
    assert out["captain_config"] is False and out["teams"] == {"5": {"voice": True}}


class FakeQuery:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *a):
        return self

    def all(self):
        return self.rows


class FakeSession:
    def __init__(self, rows):
        self.rows, self.added, self.deleted = rows, [], []

    def query(self, *a):
        return FakeQuery(self.rows)

    def add(self, obj):
        self.added.append(obj)

    def delete(self, obj):
        self.deleted.append(obj)


def test_apply_to_event_points_event_at_server():
    old_board = SimpleNamespace(kind="leaderboard", channel_id="999999999999999999", group_id=None,
                                message_id="5", message_updated_at=1)
    old_admin = SimpleNamespace(kind="admin", channel_id="888888888888888888", group_id=None)
    clan_row = SimpleNamespace(kind="announcements", channel_id="777777777777777777", group_id=14)
    s = FakeSession([old_board, old_admin, clan_row])
    ev = SimpleNamespace(id=9, discord_guild_id="111111111111111111", team_discord_config=None)
    server = SimpleNamespace(guild_id="1583552004687400964", team_voice=False,
                             channels=json.dumps({"announcements": ANN, "leaderboard": BOARD, "team_category": CAT}))
    applied = es.apply_to_event(s, ev, server)
    assert applied == {"announcements": ANN, "leaderboard": BOARD}
    assert ev.discord_guild_id == "1583552004687400964"
    assert old_board.channel_id == BOARD and old_board.message_id is None  # repost in the new channel
    assert s.deleted == [old_admin]  # old server's staff channel dropped
    assert clan_row.channel_id == "777777777777777777"  # a clan's own scope is untouched
    assert [r.kind for r in s.added] == ["announcements"]
    cfg = json.loads(ev.team_discord_config)
    assert cfg["roles_enabled"] and cfg["category_channel_id"] == CAT and cfg["voice_enabled"] is False


def test_replies():
    assert "isn't linked" in es.reply_for({"linked": False, "grants": [], "waiting": []})
    assert "not on a team" in es.reply_for({"linked": True, "grants": [], "waiting": []})
    grant = {"row_id": 1, "role_id": "42", "team": "Realists", "event": "Invitational #1"}
    ok = es.reply_for({"linked": True, "grants": [grant], "waiting": []})
    assert "<@&42>" in ok and "Invitational #1" in ok
    wait = es.reply_for({"linked": True, "grants": [], "waiting": [dict(grant, role_id=None)]})
    assert "still being set up" in wait and "Realists" in wait
    failed = es.reply_for({"linked": True, "grants": [grant], "waiting": []}, failed=["42"])
    assert "<@&42>" not in failed and "staff" in failed
    for text in (ok, wait, failed):
        assert "—" not in text  # no em dashes in user-facing copy
