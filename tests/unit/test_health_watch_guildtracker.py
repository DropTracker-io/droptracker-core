"""GuildTracker rows in scripts/health_watch.py."""
from scripts.health_watch import guildtracker_rows


def _by_key(payload):
    return {r[0]: r for r in guildtracker_rows(payload)}


def test_all_good():
    rows = _by_key({"ok": True, "checks": {k: {"ok": True} for k in ("database", "bot", "memory", "backup")}})
    assert len(rows) == 5 and all(r[2] for r in rows.values())


def test_no_answer_reports_only_the_site():
    for bad in (None, [], {"ok": True}):
        rows = _by_key(bad)
        assert list(rows) == ["guildtracker:site"] and not rows["guildtracker:site"][2]


def test_detail_is_passed_on():
    rows = _by_key({"ok": False, "checks": {"database": {"ok": True}, "bot": {"ok": False, "detail": "shard 0: no heartbeat"}}})
    assert rows["guildtracker:site"][2] and not rows["guildtracker:bot"][2]
    assert rows["guildtracker:bot"][3] == "shard 0: no heartbeat"
