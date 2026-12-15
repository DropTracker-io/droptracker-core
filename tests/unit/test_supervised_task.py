"""utils.supervised_task: a background loop that raises is restarted, not lost.

Regression for 2026-12-12: the GitHub Pages publisher raised once at boot
(Redis still loading), the bare create_task() ended, and webhook-mode plugins
went without an endpoint list for three days.
"""
import asyncio

import pytest

from utils.supervised_task import MAX_BACKOFF_SECONDS, backoff_seconds, supervise


async def _no_sleep(_seconds):
    return None


def test_backoff_doubles_and_caps():
    assert backoff_seconds(1) == 30
    assert backoff_seconds(2) == 60
    assert backoff_seconds(3) == 120
    assert backoff_seconds(50) == MAX_BACKOFF_SECONDS


def test_crashing_loop_is_restarted_and_reported():
    calls = {"n": 0}
    reports = []

    async def loop():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("Redis is loading the dataset in memory")
        return  # third run succeeds and returns cleanly

    async def on_crash(name, exc, crashes):
        reports.append((name, str(exc), crashes))

    asyncio.run(supervise("github_update_loop", loop, on_crash=on_crash, sleep=_no_sleep))

    assert calls["n"] == 3
    assert [r[2] for r in reports] == [1, 2]
    assert reports[0][0] == "github_update_loop"


def test_clean_return_is_not_restarted():
    calls = {"n": 0}

    async def loop():
        calls["n"] += 1

    asyncio.run(supervise("dev_skip", loop, sleep=_no_sleep))
    assert calls["n"] == 1


def test_stops_restarting_once_shutting_down():
    state = {"n": 0, "shutdown": False}

    async def loop():
        state["n"] += 1
        state["shutdown"] = True
        raise RuntimeError("boom")

    asyncio.run(supervise("x", loop, is_shutting_down=lambda: state["shutdown"], sleep=_no_sleep))
    assert state["n"] == 1


def test_cancellation_propagates():
    async def loop():
        await asyncio.sleep(3600)

    async def main():
        task = asyncio.create_task(supervise("x", loop))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())


def test_a_failing_crash_report_does_not_stop_the_restart():
    calls = {"n": 0}

    async def loop():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("first run fails")

    async def on_crash(*_):
        raise ValueError("discord down")

    asyncio.run(supervise("x", loop, on_crash=on_crash, sleep=_no_sleep))
    assert calls["n"] == 2


def test_github_loop_survives_redis_loading_at_boot(monkeypatch):
    """The exact 2026-12-12 failure: the gate read raises, the loop must retry
    and go on to publish instead of ending."""
    import data.player_total_updater as m

    monkeypatch.delenv("STATUS", raising=False)
    monkeypatch.setenv("STATE", "live")

    gets = {"n": 0}

    class FakeRedis:
        def get(self, key):
            gets["n"] += 1
            if gets["n"] == 1:
                raise RuntimeError("Redis is loading the dataset in memory")
            return None

        def set(self, key, value):
            return True

    published = {"n": 0}

    class FakeUpdater:
        async def update_github_pages(self, _watchdog):
            published["n"] += 1
            m.shutdown_event.set()  # one successful publish is enough
            return []

    async def no_sleep(_seconds):
        return None

    async def no_heartbeat():
        return None

    async def no_report(*_a, **_k):
        return None

    import types
    import sys
    fake_au = types.ModuleType("services.automation_updates")
    fake_au.report_run = no_report
    monkeypatch.setitem(sys.modules, "services.automation_updates", fake_au)
    monkeypatch.setattr(m.redis_client, "client", FakeRedis(), raising=False)
    monkeypatch.setattr(m, "GithubPagesUpdater", FakeUpdater)
    monkeypatch.setattr(m, "sleep_with_watchdog_heartbeats", no_sleep)
    monkeypatch.setattr(m, "send_watchdog_heartbeat", no_heartbeat)
    monkeypatch.setattr(m, "app_logger", types.SimpleNamespace(log=lambda **_k: None), raising=False)
    m.shutdown_event.clear()
    try:
        asyncio.run(m.github_update_loop())
    finally:
        m.shutdown_event.clear()

    assert gets["n"] >= 2
    assert published["n"] == 1
