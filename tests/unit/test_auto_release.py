"""Automatic releases (scripts/auto_release.py).

What must hold: code goes live only when it is committed, pushed, settled and
tested at that commit; a hold says why; a failing suite or a failed restart is
reported once and not retried for the same code; a release DMs what went live.
"""
import os
from types import SimpleNamespace

import pytest

from scripts import auto_release as ar
from scripts import release

NOW = 1_800_000_000.0
OLD = NOW - 3600


def _repo(name="backend", branch="new-api", ahead=0, sha="a" * 40, at=OLD):
    return ar.RepoState(name, branch, ahead, sha, at)


# ── hold_reasons ──────────────────────────────────────────────────────────────

def test_ready_code_has_no_reasons():
    assert ar.hold_reasons([_repo()], [], OLD, NOW) == []


def test_unpushed_commit_holds():
    assert "backend: 2 commit(s) not pushed" in ar.hold_reasons([_repo(ahead=2)], [], OLD, NOW)


def test_wrong_branch_holds():
    reasons = ar.hold_reasons([_repo(branch="experiment")], [], OLD, NOW)
    assert any("not 'new-api'" in r for r in reasons)


def test_no_upstream_holds():
    assert "backend: branch has no upstream" in ar.hold_reasons([_repo(ahead=None)], [], OLD, NOW)


def test_dirty_files_hold():
    reasons = ar.hold_reasons([_repo()], ["utils/a.py", "utils/b.py", "x.py", "y.py"], OLD, NOW)
    assert any("uncommitted changes would go live (utils/a.py, utils/b.py, x.py and 1 more)" == r
               for r in reasons)


def test_recent_file_change_holds_until_settled():
    reasons = ar.hold_reasons([_repo()], [], NOW - 60, NOW)
    assert any(r.startswith("changes still landing (settles in 14 min)") for r in reasons)


def test_recent_commit_holds_until_settled():
    reasons = ar.hold_reasons([_repo(at=NOW - 5 * 60)], [], OLD, NOW)
    assert any("settles in 10 min" in r for r in reasons)


def test_unreadable_repo_holds():
    assert ar.hold_reasons([_repo(sha=None)], [], OLD, NOW) == ["backend: cannot read the git state"]


# ── summary_message ───────────────────────────────────────────────────────────

def test_summary_lists_units_site_and_commits():
    msg = ar.summary_message(["droptracker-core", release.WEB_UNIT],
                             {"backend": ["abc1234 Fix a thing"], "website": []}, "now")
    assert msg.startswith("🚀 **Auto-released** (now)")
    assert "`droptracker-core`" in msg and "Website deployed" in msg
    assert "`abc1234 Fix a thing`" in msg


def test_summary_flags_a_crash_since():
    msg = ar.summary_message(["droptracker-core"], {}, "now", crashed=["droptracker-core"])
    assert "crashed" in msg.splitlines()[0]


def test_summary_caps_long_commit_lists():
    msg = ar.summary_message(["droptracker-core"], {"backend": [f"c{i}" for i in range(12)]}, "now")
    assert "… and 4 more" in msg


# ── one pass ──────────────────────────────────────────────────────────────────

@pytest.fixture
def world(tmp_path, monkeypatch):
    """A stale backend unit, ready to go, with every side effect recorded."""
    w = SimpleNamespace(applied=[], dms=[], tests_run=[], test_ok=True, apply_code=0,
                        dirty=[], repo=_repo(), stale=True)
    monkeypatch.setattr(ar, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(ar, "PAUSE_PATH", str(tmp_path / "paused"))
    monkeypatch.setattr(release, "LOCK_PATH", str(tmp_path / "release.lock"))
    monkeypatch.setattr(ar, "VERIFY_SECONDS", 0)
    monkeypatch.setattr(release, "stale_units", lambda: [
        release.Staleness("droptracker-core", OLD, ["utils/x.py"] if w.stale else [])])
    monkeypatch.setattr(release, "web_staleness", lambda: release.Staleness(release.WEB_UNIT, OLD))
    monkeypatch.setattr(release, "dirty_blockers", lambda units: list(w.dirty))
    monkeypatch.setattr(release, "unit_started", lambda u: OLD)
    monkeypatch.setattr(ar, "repo_state", lambda name: w.repo)
    monkeypatch.setattr(ar, "_mtime", lambda p: OLD)
    monkeypatch.setattr(ar, "commits_since", lambda name, since: ["abc1234 Fix"])

    def tests(name):
        w.tests_run.append(name)
        return w.test_ok, "1 failed" if not w.test_ok else "ok"

    def apply(units):
        w.applied.append(list(units))
        if w.apply_code:
            print(f"   FAILED: {units[0]}. Stopping here; later units were not restarted.")
        return w.apply_code

    monkeypatch.setattr(ar, "run_tests", tests)
    monkeypatch.setattr(release, "apply_units", apply)
    monkeypatch.setattr(ar, "_notify", lambda content, dry_run: w.dms.append(content))
    return w


def test_ready_code_is_released_and_reported(world):
    ar.run_once(now=NOW)
    assert world.applied == [["droptracker-core"]]
    assert world.tests_run == ["backend"]
    assert len(world.dms) == 1 and "Auto-released" in world.dms[0] and "abc1234 Fix" in world.dms[0]
    assert ar._load_state()["hold"] is None


def test_nothing_stale_does_nothing(world):
    world.stale = False
    ar.run_once(now=NOW)
    assert world.applied == [] and world.dms == [] and world.tests_run == []


def test_held_code_is_not_released_and_says_why(world):
    world.dirty = ["utils/x.py"]
    ar.run_once(now=NOW)
    assert world.applied == [] and world.dms == []
    assert "uncommitted" in release.auto_release_hold(ar.STATE_PATH)


def test_failing_tests_hold_and_dm_once(world):
    world.test_ok = False
    ar.run_once(now=NOW)
    ar.run_once(now=NOW + 600)
    assert world.applied == []
    assert world.tests_run == ["backend"]          # once per commit
    assert len(world.dms) == 1 and "tests fail" in world.dms[0]


def test_new_commit_reruns_tests(world):
    world.test_ok = False
    ar.run_once(now=NOW)
    world.test_ok, world.repo = True, _repo(sha="b" * 40)
    ar.run_once(now=NOW + 600)
    assert world.tests_run == ["backend", "backend"]
    assert world.applied == [["droptracker-core"]]


def test_failed_restart_is_reported_and_not_retried(world):
    world.apply_code = 3
    ar.run_once(now=NOW)
    ar.run_once(now=NOW + 600)
    assert world.applied == [["droptracker-core"]]
    assert len(world.dms) == 1 and "failed" in world.dms[0] and "droptracker-core" in world.dms[0]


def test_pause_file_stops_everything(world):
    open(ar.PAUSE_PATH, "w").close()
    ar.run_once(now=NOW)
    assert world.applied == [] and world.tests_run == []


def test_dry_run_changes_nothing(world):
    ar.run_once(dry_run=True, now=NOW)
    assert world.applied == [] and world.tests_run == [] and world.dms == []
    assert not os.path.exists(ar.STATE_PATH)


def test_busy_lock_skips_the_pass(world):
    with release.release_lock():
        ar.run_once(now=NOW)
    assert world.applied == []


def test_stranded_alert_carries_the_hold_reason(tmp_path):
    path = tmp_path / "s.json"
    path.write_text('{"hold": {"reason": "backend tests fail at abc1234"}}')
    assert release.auto_release_hold(str(path)) == "backend tests fail at abc1234"
    assert release.auto_release_hold(str(tmp_path / "missing.json")) == ""
