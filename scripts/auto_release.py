"""Release pushed code on its own, once it is ready, and tell the owner.

Before this, ``scripts/release.py`` knew exactly what was stale and how to
restart it safely, but someone had to run ``apply`` by hand, so finished fixes
sat on disk until health_watch paged about them after 12 hours. This runs on a
timer (``droptracker-auto-release.timer``) and does the release itself.

"Ready" means every one of these holds for the code that would go live:

* **Committed.** No uncommitted change in any file the restarted units load,
  or in the website source (``release.dirty_blockers``). The services load
  the working tree, so this is what keeps someone's half-finished edit off
  production.
* **Pushed.** Each repo is on its production branch and has no commit its
  upstream lacks. A local-only commit is still in progress.
* **Settled.** Nothing changed for ``QUIET_MINUTES``: not the stale files and
  not the branch head. Work tends to land as a burst of commits; this waits
  for the burst to end instead of restarting after each one.
* **Tested.** The repo's unit tests pass at that exact commit (backend:
  ``pytest tests/unit``; website: ``npm test``). Results are kept per commit,
  so a suite runs once per new head, not once per timer tick.

Then it restarts with ``release.apply_units`` (in order, each healthy before
the next, stopping at the first failure; the website is a blue-green deploy
that keeps the old build serving if the new one fails), checks after
``VERIFY_SECONDS`` that nothing it restarted has crashed since, and DMs the
owner what went live and which commits that was.

When it holds, it says why in ``logs/auto_release_state.json``; health_watch's
"code on disk not live" alert carries that reason, so a release held for 12
hours still pages, with the cause. A failing test suite or a failed restart is
DMed once per commit and not retried until the head changes.

    venv/bin/python -m scripts.auto_release --dry-run   # what it would do now
    touch logs/auto_release.paused                      # stop releasing
    rm logs/auto_release.paused                         # resume
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import release  # noqa: E402

QUIET_MINUTES = 15
VERIFY_SECONDS = 90
TEST_TIMEOUT = 25 * 60
STATE_PATH = release.AUTO_STATE_PATH
PAUSE_PATH = os.path.join(release.REPO, "logs", "auto_release.paused")

# The branch production runs from, per repo. A checkout of anything else is
# someone's experiment and is never released.
BRANCHES = {
    "backend": os.environ.get("AUTO_RELEASE_BACKEND_BRANCH", "new-api"),
    "website": os.environ.get("AUTO_RELEASE_WEB_BRANCH", "main"),
}
REPOS = {"backend": release.REPO, "website": release.WEB_REPO}
TEST_COMMANDS = {
    "backend": (os.path.join(release.REPO, "venv", "bin", "python"), "-m", "pytest", "-q",
                "-p", "no:cacheprovider", "tests/unit"),
    "website": ("bash", "-c", "cd apps/web && node --import tsx --test test/*.test.ts"),
}


# --------------------------------------------------------------------------- #
# Pure decisions
# --------------------------------------------------------------------------- #

@dataclass
class RepoState:
    name: str
    branch: str | None
    ahead: int | None       # commits the upstream lacks; None: no upstream
    sha: str | None
    committed_at: float     # head's commit time


def hold_reasons(repos: list[RepoState], dirty: list[str], newest_change: float,
                 now: float, quiet_minutes: float = QUIET_MINUTES,
                 branches: dict = BRANCHES) -> list[str]:
    """Why the code is not ready to go live; empty when it is."""
    out = []
    for r in repos:
        want = branches.get(r.name)
        if r.sha is None:
            out.append(f"{r.name}: cannot read the git state")
            continue
        if want and r.branch != want:
            out.append(f"{r.name} is on branch {r.branch!r}, not {want!r}")
        if r.ahead is None:
            out.append(f"{r.name}: branch has no upstream")
        elif r.ahead:
            out.append(f"{r.name}: {r.ahead} commit(s) not pushed")
    if dirty:
        sample = ", ".join(dirty[:3]) + (f" and {len(dirty) - 3} more" if len(dirty) > 3 else "")
        out.append(f"uncommitted changes would go live ({sample})")
    latest = max([newest_change] + [r.committed_at for r in repos])
    wait = quiet_minutes * 60 - (now - latest)
    if wait > 0:
        out.append(f"changes still landing (settles in {wait / 60:.0f} min)")
    return out


def summary_message(units: list[str], commits: dict[str, list[str]], when: str,
                    crashed: list[str] | None = None) -> str:
    restarted = [u for u in units if u != release.WEB_UNIT]
    lines = []
    if restarted:
        lines.append("• Restarted: " + ", ".join(f"`{u}`" for u in restarted))
    if release.WEB_UNIT in units:
        lines.append("• Website deployed")
    for name, items in commits.items():
        if not items:
            continue
        shown = items[:8]
        more = f"\n  … and {len(items) - 8} more" if len(items) > 8 else ""
        lines.append(f"• {name.capitalize()} commits:\n" + "\n".join(f"  `{c}`" for c in shown) + more)
    head = f"🚀 **Auto-released** ({when})"
    if crashed:
        head = f"⚠️ **Auto-released, but something crashed since** ({when})"
        lines.append("• Restarted again on its own since (crash?): "
                     + ", ".join(f"`{u}`" for u in crashed)
                     + "\n  `journalctl -u <unit> -n 50`")
    return head + "\n" + "\n".join(lines)


# --------------------------------------------------------------------------- #
# Live state
# --------------------------------------------------------------------------- #

def _git(repo: str, *args: str) -> str | None:
    try:
        res = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=20)
    except Exception:
        return None
    return res.stdout.strip() if res.returncode == 0 else None


def repo_state(name: str) -> RepoState:
    repo = REPOS[name]
    sha = _git(repo, "rev-parse", "HEAD")
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    ahead_raw = _git(repo, "rev-list", "--count", "@{u}..HEAD")
    committed = _git(repo, "log", "-1", "--format=%ct")
    return RepoState(name, branch, int(ahead_raw) if ahead_raw is not None else None, sha,
                     float(committed) if committed else 0.0)


def commits_since(name: str, since: float | None) -> list[str]:
    if not since:
        return []
    out = _git(REPOS[name], "log", "--no-merges", "--format=%h %s", f"--since=@{int(since)}")
    return [line for line in (out or "").splitlines() if line]


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _load_state() -> dict:
    try:
        with open(STATE_PATH) as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1)
    os.replace(tmp, STATE_PATH)


def run_tests(name: str) -> tuple[bool, str]:
    try:
        res = subprocess.run(["nice", "-n", "15", *TEST_COMMANDS[name]], cwd=REPOS[name],
                             capture_output=True, text=True, timeout=TEST_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {TEST_TIMEOUT // 60} min"
    tail = "\n".join((res.stdout + res.stderr).strip().splitlines()[-6:])
    return res.returncode == 0, tail


def _notify(content: str, dry_run: bool) -> None:
    print(content)
    if dry_run:
        return
    from scripts.health_watch import owner_ids, send_dm

    for discord_id in owner_ids():
        asyncio.run(send_dm(discord_id, content))


def _started_map(units: list[str]) -> dict[str, float | None]:
    return {u: release.unit_started(u) for u in units if u != release.WEB_UNIT}


# --------------------------------------------------------------------------- #
# One pass
# --------------------------------------------------------------------------- #

def run_once(dry_run: bool = False, now: float | None = None) -> int:
    if os.path.exists(PAUSE_PATH):
        print(f"[auto-release] paused ({PAUSE_PATH})")
        return 0
    try:
        with release.release_lock():
            return _pass(dry_run, time.time() if now is None else now)
    except release.ReleaseBusy:
        print("[auto-release] another release is running; next tick")
        return 0


def _hold(state: dict, reason: str, dry_run: bool) -> int:
    print(f"[auto-release] holding: {reason}")
    if not dry_run:
        prev = state.get("hold") or {}
        state["hold"] = {"reason": reason,
                         "since": prev.get("since") if prev.get("reason") == reason else time.time()}
        _save_state(state)
    return 0


def _pass(dry_run: bool, now: float) -> int:
    state = _load_state()
    backend = [s for s in release.stale_units() if s.stale]
    web = release.web_staleness()
    units = release.order([s.unit for s in backend] + ([release.WEB_UNIT] if web.stale else []))
    if not units:
        print("[auto-release] everything on disk is live")
        if not dry_run and state.get("hold"):
            state["hold"] = None
            _save_state(state)
        return 0
    print(f"[auto-release] stale: {', '.join(units)}")

    names = (["backend"] if backend else []) + (["website"] if web.stale else [])
    repos = [repo_state(n) for n in names]
    newest = max([_mtime(os.path.join(release.REPO, f)) for s in backend for f in s.newer]
                 + [_mtime(os.path.join(release.WEB_REPO, f)) for f in web.newer] + [0.0])
    reasons = hold_reasons(repos, release.dirty_blockers(units), newest, now)
    if reasons:
        return _hold(state, "; ".join(reasons), dry_run)

    # Tests, once per head.
    tests = state.setdefault("tests", {})
    for r in repos:
        cached = tests.get(r.name) or {}
        if cached.get("sha") != r.sha:
            if dry_run:
                print(f"[auto-release] would run {r.name} tests at {r.sha[:7]}")
                continue
            print(f"[auto-release] running {r.name} tests at {r.sha[:7]} …", flush=True)
            ok, tail = run_tests(r.name)
            cached = tests[r.name] = {"sha": r.sha, "ok": ok, "tail": tail, "at": now}
            _save_state(state)
        if cached.get("sha") == r.sha and not cached.get("ok"):
            if state.get("failed_notice", {}).get(r.name) != r.sha:
                _notify(f"🟡 **Auto-release held**: {r.name} tests fail at `{r.sha[:7]}`, "
                        f"so {', '.join(units)} stay on the old code.\n```\n{cached.get('tail', '')[-900:]}\n```",
                        dry_run)
                state.setdefault("failed_notice", {})[r.name] = r.sha
            return _hold(state, f"{r.name} tests fail at {r.sha[:7]}", dry_run)

    # The suites take minutes: make sure nothing moved underneath them.
    if [repo_state(n).sha for n in names] != [r.sha for r in repos] or release.dirty_blockers(units):
        return _hold(state, "code changed while the tests ran", dry_run)
    if dry_run:
        print(f"[auto-release] would release: {', '.join(units)}")
        return 0
    failed_at = state.get("failed_release") or {}
    if failed_at.get("shas") == [r.sha for r in repos]:
        return _hold(state, f"the last release of this code failed at {failed_at.get('unit')}", dry_run)

    since = {"backend": min((s.started for s in backend if s.started), default=None),
             "website": web.started}
    commits = {n: commits_since(n, since[n]) for n in names}
    when = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = release.apply_units(units)
    print(buf.getvalue(), end="")
    if code != 0:
        failed = next((line.split("FAILED:")[1].split(".")[0].strip()
                       for line in buf.getvalue().splitlines() if "FAILED:" in line), "?")
        state["failed_release"] = {"shas": [r.sha for r in repos], "unit": failed, "at": now}
        _notify(f"🔴 **Auto-release failed** ({when}) at `{failed}`; units after it were not "
                f"restarted and it will not retry this code.\n`journalctl -u {failed} -n 50`", dry_run)
        return _hold(state, f"release failed at {failed}", dry_run)

    after = _started_map(units)
    time.sleep(VERIFY_SECONDS)
    again = _started_map(units)
    crashed = [u for u in after if again.get(u) != after.get(u)]
    _notify(summary_message(units, commits, when, crashed), dry_run)
    state["hold"] = None
    state["failed_release"] = None
    state["last_release"] = {"at": now, "units": units, "shas": {r.name: r.sha for r in repos}}
    _save_state(state)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Release pushed, tested code without being asked.")
    ap.add_argument("--dry-run", action="store_true", help="say what would happen; run nothing")
    args = ap.parse_args(argv)
    run_once(dry_run=args.dry_run)
    # Always 0: holds and failures are reported by DM and in the state file; a
    # failed unit would only add a second, vaguer systemd notice.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
