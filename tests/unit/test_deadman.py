"""Dead-man switches (utils/deadman.py) and health_watch's timer checks.

What must hold: a pipeline that stops finishing passes is reported with how
long and why; one that was never deployed is not; a decorated task behaves
exactly as before; and Redis trouble never breaks the loop being watched.
"""
import asyncio
import importlib.util
import os

import pytest

from utils import deadman

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class FakeRedis:
    def __init__(self):
        self.h = {}

    def hset(self, k, mapping):
        self.h.setdefault(k, {}).update({a: str(b) for a, b in mapping.items()})

    def hgetall(self, k):
        return dict(self.h.get(k, {}))

    def pipeline(self, transaction=False):
        outer = self

        class P:
            def __init__(self):
                self.ops = []

            def hgetall(self, k):
                self.ops.append(k)

            def execute(self):
                return [outer.hgetall(k) for k in self.ops]

        return P()


class BrokenRedis(FakeRedis):
    def hset(self, k, mapping):
        raise ConnectionError("down")

    def pipeline(self, transaction=False):
        raise ConnectionError("down")


def _row(rows, name):
    return next(r for r in rows if r[0] == f"deadman:{name}")


def test_registry_names_and_thresholds():
    for name, p in deadman.PIPELINES.items():
        assert p.name == name
        assert p.unit.startswith("droptracker-")
        assert p.threshold >= deadman.MIN_STALE_SECONDS
    assert deadman.get("badge_cycle").threshold == 3 * 3600
    with pytest.raises(KeyError):
        deadman.get("not_a_pipeline")


def test_never_deployed_is_not_reported():
    r = FakeRedis()
    assert deadman.checks(r, now=1000) == []


def test_fresh_pass_is_healthy_and_stale_one_is_reported():
    r = FakeRedis()
    deadman.beat("outbox_drain", r=r, now=1000)
    assert _row(deadman.checks(r, now=1100), "outbox_drain")[2] is True
    key, label, ok, detail = _row(deadman.checks(r, now=1000 + 3 * 86400), "outbox_drain")
    assert ok is False
    assert "Discord outbox drain" in label and "droptracker-core" in label
    assert "3.0 days" in detail and "droptracker-core" in detail


def test_the_last_error_explains_a_stale_pipeline():
    r = FakeRedis()
    deadman.beat("npc_totals", r=r, now=1000)
    deadman.beat("npc_totals", error=RuntimeError("Lock wait timeout"), r=r, now=5000)
    _, _, ok, detail = _row(deadman.checks(r, now=5000), "npc_totals")
    assert ok is False and "Lock wait timeout" in detail
    # A later good pass clears it.
    deadman.beat("npc_totals", r=r, now=5060)
    assert _row(deadman.checks(r, now=5060), "npc_totals")[2] is True


def test_errors_only_never_finished():
    r = FakeRedis()
    deadman.beat("badge_cycle", error="boom", r=r, now=1000)
    _, _, ok, detail = _row(deadman.checks(r, now=1001), "badge_cycle")
    assert ok is False and "never finished a pass" in detail


def test_unknown_names_fail_loudly():
    with pytest.raises(KeyError):
        deadman.beat("typo_pipeline", r=FakeRedis())
    with pytest.raises(KeyError):
        deadman.task("typo_pipeline")


def test_redis_trouble_never_breaks_the_loop():
    deadman.beat("outbox_drain", r=BrokenRedis())
    assert deadman.checks(BrokenRedis()) == []


def test_task_decorator_keeps_behaviour(monkeypatch):
    seen = []
    monkeypatch.setattr(deadman, "beat", lambda name, **kw: seen.append((name, kw.get("error"))))

    @deadman.task("outbox_drain")
    async def good(x):
        return x * 2

    @deadman.task("outbox_drain")
    async def bad():
        raise ValueError("nope")

    assert good.__name__ == "good"
    assert asyncio.run(good(4)) == 8
    with pytest.raises(ValueError):
        asyncio.run(bad())
    assert seen[0] == ("outbox_drain", None)
    assert seen[1][0] == "outbox_drain" and isinstance(seen[1][1], ValueError)


def test_every_core_task_is_registered():
    """Every @deadman.task / deadman.beat name in the code is in the registry
    (an unregistered one would raise at import and take the bot down)."""
    import re

    names = set()
    for rel in ("bots/main.py", "data/player_total_updater.py",
                "lootboard/_board_generator.py", "workers/event_consumer.py"):
        with open(os.path.join(_ROOT, rel)) as fh:
            names |= set(re.findall(r'deadman\.(?:task|beat)\("([a-z_]+)"', fh.read()))
    assert names, "expected instrumented pipelines"
    assert names <= set(deadman.PIPELINES), names - set(deadman.PIPELINES)


# --------------------------------------------------------------------------- #
# health_watch timer checks
# --------------------------------------------------------------------------- #

def _health_watch():
    spec = importlib.util.spec_from_file_location(
        "_health_watch_under_test", os.path.join(_ROOT, "scripts", "health_watch.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SHOW = """Result=success
Id=droptracker-db-backup.timer
ActiveState=active
UnitFileState=enabled

Result=exit-code
ExecMainExitTimestamp=Wed 2026-12-16 08:31:02 UTC
ExecMainStatus=1
Id=droptracker-db-backup.service
ActiveState=failed
UnitFileState=static

Result=success
Id=droptracker-recaps.timer
ActiveState=inactive
UnitFileState=enabled

Result=success
Id=droptracker-recaps.service
ActiveState=inactive
UnitFileState=static

Result=success
Id=droptracker-tester-build.timer
ActiveState=inactive
UnitFileState=disabled

Result=success
Id=droptracker-wiki-drops-sync.timer
ActiveState=active
UnitFileState=enabled

Result=success
ExecMainStatus=0
Id=droptracker-wiki-drops-sync.service
ActiveState=inactive
UnitFileState=static
"""


def test_timer_rows():
    hw = _health_watch()
    units = hw.parse_systemctl_show(SHOW)
    rows = hw.timer_rows(units, ["droptracker-db-backup.timer", "droptracker-recaps.timer",
                                 "droptracker-tester-build.timer",
                                 "droptracker-wiki-drops-sync.timer"])
    by = {r[0]: r for r in rows}
    backup = by["timer:droptracker-db-backup.timer"]
    assert backup[2] is False and "exit-code" in backup[3] and "exit 1" in backup[3]
    assert "journalctl -u droptracker-db-backup.service" in backup[3]
    recaps = by["timer:droptracker-recaps.timer"]
    assert recaps[2] is False and "nothing schedules" in recaps[3]
    assert "timer:droptracker-tester-build.timer" not in by  # disabled on purpose
    assert by["timer:droptracker-wiki-drops-sync.timer"][2] is True


def test_backlog_rows():
    hw = _health_watch()
    rows = hw.backlog_rows(10, [{"name": "boards", "lag": 5}, {"name": "old", "lag": None}])
    assert [(k, ok) for k, _, ok, _ in rows] == [("backlog:analytics", True),
                                                 ("backlog:activity:boards", True)]
    rows = hw.backlog_rows(hw.ANALYTICS_BACKLOG_MAX + 1, [{"name": "boards", "lag": 10**6}])
    assert [ok for _, _, ok, _ in rows] == [False, False]
    assert hw.backlog_rows(None, []) == []
