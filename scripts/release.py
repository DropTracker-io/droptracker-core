"""Restart-aware releases: what is on disk but not live, and the safe way to
make it live.

Why this exists. Every long-running unit loads the working tree once, at start.
A pushed fix is therefore not live until the right units restart, in the right
order, and knowing which ones has been tribal knowledge ("processor changes
need BOTH webhook-consumer and webhooks", "webapi before the web deploy").
Fixes kept getting stranded (bug #282 sat pushed-but-not-live for two days) or
went live half-done.

How it knows. Every service reports which repo files it has actually loaded
(``utils/loaded_modules.py``: its ``sys.modules``, refreshed every ten
minutes). A changed file affects exactly the units that loaded it, and a unit
is **stale** when a file it loaded was modified after it started. A unit that
has not reported yet (not restarted since this shipped) falls back to a static
walk of its imports, which over-answers (lazy imports chain most of the repo
into every unit) and is labelled as such. The website is stale when its
source is newer than the newest build.

What it does not need to restart. Timer jobs (oneshot) and the lootboard
child process load fresh code on every run.

    python -m scripts.release status            # what is stale, and why
    python -m scripts.release plan              # the restarts, in order
    python -m scripts.release plan --files web_api/routes/me.py
    python -m scripts.release apply --yes       # do it by hand

Normally nobody runs ``apply``: ``scripts/auto_release.py`` (a timer) does it
once the code is committed, pushed, settled and passing its tests, and DMs the
owner what went live.

``apply`` restarts one unit at a time, waits for it to be active (and its HTTP
health check, where it has one) before the next, and stops at the first
failure. It refuses while files the restarted units would load have
uncommitted changes, because the services load the working tree: someone
else's half-finished work would go live with yours (``--allow-dirty`` to
override, after looking).
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone

REPO = os.environ.get("DT_DISC_REPO") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_REPO = os.environ.get("DT_WEB_REPO", "/store/droptracker/web")


@dataclass(frozen=True)
class Unit:
    name: str
    entry: str                 # module the process starts from
    tier: int                  # restart order: lower first
    health: str | None = None  # URL that must answer 2xx after a restart


# Restart order, and why:
#   0  queue consumers and background workers: a consumer must understand a
#      new message shape before a producer starts sending it;
#   1  the HTTP APIs;
#   2  the Discord bots, which read what the APIs and workers write;
#   3  the website (scripts/deploy.sh), last: its new pages call the new API.
UNITS = [
    Unit("droptracker-webhook-consumer", "workers.webhook_consumer", 0),
    Unit("droptracker-events", "workers.event_consumer", 0),
    Unit("droptracker-player-updates", "data.player_total_updater", 0),
    Unit("droptracker-lootboards", "lootboard._board_generator", 0),
    Unit("droptracker-video-worker", "services.video_worker", 0),
    Unit("droptracker-dev-sync", "workers.dev_sync", 0),
    Unit("droptracker-api", "api", 1, "http://127.0.0.1:31323/ping"),
    Unit("droptracker-webapi", "web_api", 1, "http://127.0.0.1:31325/api/v1/health"),
    Unit("droptracker-data-api", "data_api", 1),
    Unit("droptracker-core", "bots.main", 2),
    Unit("droptracker-webhooks", "bots.webhook_bot", 2),
    Unit("droptracker-hof", "bots.hall_of_fame", 2),
    Unit("droptracker-heartbeat", "bots.heartbeat", 2),
]
WEB_UNIT = "droptracker-node"
WEB_TIER = 3
# Web source that ends up in a build. Lockfiles and configs count: they change
# what gets built.
WEB_SOURCE_DIRS = ("apps/web/app", "apps/web/components", "apps/web/lib", "apps/web/public",
                   "apps/web/messages", "packages")
WEB_SOURCE_FILES = ("apps/web/next.config.ts", "apps/web/package.json", "pnpm-lock.yaml",
                    "apps/web/middleware.ts")
_SKIP_DIRS = {"node_modules", ".next", "__pycache__", ".git", "dist", ".turbo", "test", "tests"}


# --------------------------------------------------------------------------- #
# Import graph (pure)
# --------------------------------------------------------------------------- #

def local_packages(repo: str) -> set[str]:
    """Top-level names that resolve inside the repo."""
    out = set()
    for name in os.listdir(repo):
        path = os.path.join(repo, name)
        if name.startswith(".") or name in ("venv", "tests", "node_modules"):
            continue
        if os.path.isdir(path):
            try:
                has_py = (os.path.exists(os.path.join(path, "__init__.py"))
                          or any(f.endswith(".py") for f in os.listdir(path)))
            except OSError:  # a directory this user may not read (private/)
                continue
            if has_py:
                out.add(name)
        elif name.endswith(".py"):
            out.add(name[:-3])
    return out


def module_path(repo: str, module: str) -> str | None:
    base = os.path.join(repo, *module.split("."))
    for cand in (base + ".py", os.path.join(base, "__init__.py")):
        if os.path.isfile(cand):
            return cand
    return None


def _package_of(repo: str, path: str) -> str:
    rel = os.path.relpath(path, repo)[:-3].split(os.sep)
    if rel[-1] == "__init__":
        return ".".join(rel[:-1])
    return ".".join(rel[:-1])


_PARSE_CACHE: dict[tuple[str, float], frozenset[str]] = {}


def imported_modules(repo: str, path: str, local: set[str]) -> set[str]:
    """Every repo-local module a file imports, anywhere in it. Cached per
    (file, mtime): every unit shares most of its closure with the others."""
    try:
        cache_key = (path, os.path.getmtime(path))
    except OSError:
        return set()
    hit = _PARSE_CACHE.get(cache_key)
    if hit is not None:
        return set(hit)
    found = _imported_modules(repo, path, local)
    _PARSE_CACHE[cache_key] = frozenset(found)
    return found


def _imported_modules(repo: str, path: str, local: set[str]) -> set[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=path)
    except (OSError, SyntaxError, ValueError):
        return set()
    pkg = _package_of(repo, path)
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in local:
                    out.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = pkg.split(".") if pkg else []
                if node.level > 1:
                    parts = parts[: len(parts) - (node.level - 1)]
                base = ".".join(parts + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            if not base or base.split(".")[0] not in local:
                continue
            out.add(base)
            # `from pkg import name` may name a submodule.
            for alias in node.names:
                out.add(f"{base}.{alias.name}")
    return out


def closure(repo: str, entry: str, local: set[str] | None = None) -> set[str]:
    """Repo files (relative paths) a process started at ``entry`` loads."""
    local = local or local_packages(repo)
    seen_files: set[str] = set()
    todo = [entry]
    seen_mods: set[str] = set()
    while todo:
        mod = todo.pop()
        if mod in seen_mods:
            continue
        seen_mods.add(mod)
        # Importing a.b.c runs a/__init__ and a/b/__init__ first.
        parts = mod.split(".")
        for i in range(1, len(parts)):
            todo.append(".".join(parts[:i]))
        path = module_path(repo, mod)
        if path is None or path in seen_files:
            continue
        seen_files.add(path)
        todo.extend(imported_modules(repo, path, local))
    return {os.path.relpath(p, repo) for p in seen_files}


def units_for_files(closures: dict[str, set[str]], files) -> dict[str, list[str]]:
    """{unit: [changed files it loads]} for the given repo-relative files."""
    out: dict[str, list[str]] = {}
    for unit, files_in in closures.items():
        hit = sorted(f for f in files if f in files_in)
        if hit:
            out[unit] = hit
    return out


def order(units: list[str]) -> list[str]:
    tier = {u.name: u.tier for u in UNITS}
    tier[WEB_UNIT] = WEB_TIER
    return sorted(units, key=lambda u: (tier.get(u, 99), u))


# --------------------------------------------------------------------------- #
# Live state
# --------------------------------------------------------------------------- #

def unit_started(unit: str) -> float | None:
    """Epoch seconds the unit last became active, or None if it is not."""
    try:
        out = subprocess.run(
            ["systemctl", "show", unit, "-p", "ActiveState", "-p", "ActiveEnterTimestamp",
             "--timestamp=unix"],
            capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return None
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if props.get("ActiveState") != "active":
        return None
    ts = props.get("ActiveEnterTimestamp", "").lstrip("@").strip()
    try:
        return float(ts)
    except ValueError:
        return None


@dataclass
class Staleness:
    unit: str
    started: float | None
    newer: list[str] = field(default_factory=list)   # files modified since start
    source: str = "reported"   # "reported" by the process, or "static" fallback

    @property
    def stale(self) -> bool:
        return bool(self.newer)


def _redis():
    try:
        sys.path.insert(0, REPO)
        from utils.redis import redis_client

        return redis_client.client
    except Exception:
        return None


def unit_files(repo: str = REPO, conn=None) -> dict[str, tuple[set[str], str]]:
    """{unit: (files it loads, "reported" | "static")}."""
    reported = {}
    if conn is not None:
        try:
            sys.path.insert(0, REPO)
            from utils import loaded_modules

            for u in UNITS:
                files, n = loaded_modules.read(conn, u.name)
                if n:
                    reported[u.name] = files
        except Exception:
            reported = {}
    local = local_packages(repo)
    out = {}
    for u in UNITS:
        if u.name in reported:
            out[u.name] = (reported[u.name], "reported")
        else:
            out[u.name] = (closure(repo, u.entry, local), "static")
    return out


def stale_units(repo: str = REPO, files: dict[str, tuple[set[str], str]] | None = None,
                started=unit_started) -> list[Staleness]:
    files = files if files is not None else unit_files(repo, _redis())
    out = []
    for u in UNITS:
        t0 = started(u.name)
        loaded, source = files[u.name]
        st = Staleness(u.name, t0, source=source)
        if t0 is not None:
            for rel in sorted(loaded):
                try:
                    if os.path.getmtime(os.path.join(repo, rel)) > t0:
                        st.newer.append(rel)
                except OSError:
                    continue
        out.append(st)
    return out


def _newest(paths) -> tuple[float, str]:
    best, which = 0.0, ""
    for p in paths:
        try:
            m = os.path.getmtime(p)
        except OSError:
            continue
        if m > best:
            best, which = m, p
    return best, which


def web_staleness(web: str = WEB_REPO) -> Staleness:
    """The site is stale when its source is newer than the newest build."""
    builds = [os.path.join(web, "apps", "web", d, "BUILD_ID")
              for d in (".next-blue", ".next-green", ".next")]
    built, _ = _newest(builds)
    st = Staleness(WEB_UNIT, built or None)
    if not built:
        return st
    for d in WEB_SOURCE_DIRS:
        root = os.path.join(web, d)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [x for x in dirnames if x not in _SKIP_DIRS and not x.startswith(".")]
            for f in filenames:
                p = os.path.join(dirpath, f)
                try:
                    if os.path.getmtime(p) > built:
                        st.newer.append(os.path.relpath(p, web))
                except OSError:
                    continue
    for f in WEB_SOURCE_FILES:
        p = os.path.join(web, f)
        try:
            if os.path.getmtime(p) > built:
                st.newer.append(f)
        except OSError:
            continue
    st.newer.sort()
    return st


STRANDED_HOURS = 12
AUTO_STATE_PATH = os.path.join(REPO, "logs", "auto_release_state.json")


def auto_release_hold(path: str = AUTO_STATE_PATH) -> str:
    """Why scripts/auto_release.py last declined to release, if it did."""
    try:
        with open(path) as fh:
            return str((json.load(fh).get("hold") or {}).get("reason") or "")
    except Exception:
        return ""


def stranded_rows(now: float | None = None, hours: float = STRANDED_HOURS,
                  conn=None, started=unit_started, web: bool = True) -> list:
    """health_watch rows: code that has sat on disk, not live, for ``hours``.
    Uses only what processes reported (no static walk: this runs every two
    minutes), so a unit that has not reported is simply not judged."""
    now = time.time() if now is None else now
    conn = conn if conn is not None else _redis()
    if conn is None:
        return []
    rows = []
    try:
        sys.path.insert(0, REPO)
        from utils import loaded_modules
    except Exception:
        return []
    candidates = []
    for u in UNITS:
        files, n = loaded_modules.read(conn, u.name)
        if not n:
            continue
        t0 = started(u.name)
        if t0 is None:
            continue  # down is health_watch's unit check, not this one
        newer = []
        for rel in files:
            try:
                m = os.path.getmtime(os.path.join(REPO, rel))
            except OSError:
                continue
            if m > t0:
                newer.append((m, rel))
        candidates.append((u.name, newer))
    if web:
        st = web_staleness()
        newer = []
        for rel in st.newer:
            try:
                newer.append((os.path.getmtime(os.path.join(WEB_REPO, rel)), rel))
            except OSError:
                continue
        candidates.append((WEB_UNIT, newer))
    for unit, newer in candidates:
        oldest = min((m for m, _ in newer), default=None)
        waiting = (now - oldest) if oldest else 0
        ok = waiting < hours * 3600
        detail = ""
        if not ok:
            sample = ", ".join(rel for _, rel in sorted(newer)[:3])
            more = f" and {len(newer) - 3} more" if len(newer) > 3 else ""
            detail = (f"{len(newer)} changed file(s) not live for {waiting / 3600:.0f} h "
                      f"({sample}{more}). See `python -m scripts.release plan`")
            held = auto_release_hold()
            if held:
                detail += f". Auto-release is holding it: {held}"
        rows.append((f"stranded:{unit}", f"Code on disk not live: {unit}", ok, detail))
    return rows


def dirty_files(repo: str) -> set[str]:
    """Tracked files with uncommitted changes (relative paths)."""
    try:
        out = subprocess.run(["git", "-C", repo, "status", "--porcelain", "--untracked-files=no"],
                             capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return set()
    return {line[3:].strip() for line in out.splitlines() if len(line) > 3}


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def _when(ts: float | None) -> str:
    if not ts:
        return "not running"
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%m-%d %H:%M UTC")


def _report(rows: list[Staleness], show: int = 6) -> None:
    for st in rows:
        if st.started is None and st.unit != WEB_UNIT:
            print(f"  {st.unit:34} NOT RUNNING")
            continue
        if not st.stale:
            print(f"  {st.unit:34} live (since {_when(st.started)})")
            continue
        how = "" if st.source == "reported" else "  (static guess: not yet reporting)"
        print(f"  {st.unit:34} STALE: {len(st.newer)} file(s) changed since "
              f"{_when(st.started)}{how}")
        for f in st.newer[:show]:
            print(f"      {f}")
        if len(st.newer) > show:
            print(f"      ... and {len(st.newer) - show} more")


def cmd_status(args) -> int:
    rows = stale_units()
    rows.append(web_staleness())
    print("Backend units (code on disk vs process start):")
    _report(rows[:-1])
    print("Website (source vs newest build):")
    _report(rows[-1:])
    stale = [r.unit for r in rows if r.stale]
    if args.json:
        print(json.dumps({"stale": order(stale)}))
    return 0


def plan_from(args) -> list[str]:
    if args.files:
        closures = {name: f for name, (f, _src) in unit_files(REPO, _redis()).items()}
        hit = units_for_files(closures, args.files)
        units = list(hit)
        for unit, files in hit.items():
            print(f"  {unit}: {', '.join(files)}")
        return order(units)
    rows = stale_units()
    units = [r.unit for r in rows if r.stale]
    if web_staleness().stale:
        units.append(WEB_UNIT)
    return order(units)


def cmd_plan(args) -> int:
    units = plan_from(args)
    if not units:
        print("Nothing to restart: everything on disk is live.")
        return 0
    print("Restart in this order:")
    for i, u in enumerate(units, 1):
        how = "deploy (blue-green, ~2 min)" if u == WEB_UNIT else "restart"
        print(f"  {i}. {u}  [{how}]")
    return 0


def _systemctl(*a) -> int:
    code = subprocess.run(["systemctl", *a], capture_output=True).returncode
    if code != 0:
        code = subprocess.run(["sudo", "-n", "systemctl", *a], capture_output=True).returncode
    return code


def _healthy(unit: Unit | None, name: str, timeout: float = 90) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if unit_started(name) is not None:
            if unit is None or not unit.health:
                return True
            try:
                with urllib.request.urlopen(unit.health, timeout=5) as r:
                    if 200 <= r.status < 300:
                        return True
            except Exception:
                pass
        time.sleep(2)
    return False


LOCK_PATH = os.path.join(REPO, "logs", "release.lock")


class ReleaseBusy(RuntimeError):
    """Another release (by hand or scripts/auto_release.py) is running."""


class release_lock:
    """One release at a time across processes: ``apply`` by hand and the
    auto-release timer must never restart units over each other. Non-blocking:
    a second release gives up rather than queueing behind the first."""

    def __enter__(self):
        import fcntl

        os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
        self._fh = open(LOCK_PATH, "a")
        try:
            fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._fh.close()
            raise ReleaseBusy("another release is running")
        return self

    def __exit__(self, *exc):
        import fcntl

        fcntl.flock(self._fh, fcntl.LOCK_UN)
        self._fh.close()
        return False


def web_dirty_files(web: str = WEB_REPO) -> set[str]:
    """Uncommitted tracked web files that a deploy would build."""
    return {f for f in dirty_files(web)
            if f in WEB_SOURCE_FILES or any(f.startswith(d + "/") for d in WEB_SOURCE_DIRS)}


def dirty_blockers(units: list[str]) -> list[str]:
    """Uncommitted files that would go live with ``units``: someone else's
    half-finished work, since every service loads the working tree."""
    backend = [u for u in units if u != WEB_UNIT]
    out: set[str] = set()
    if backend:
        every = unit_files(REPO, _redis())
        loaded = set().union(*(every[u][0] for u in backend if u in every))
        out |= dirty_files(REPO) & loaded
    if WEB_UNIT in units:
        out |= {f"web/{f}" for f in web_dirty_files()}
    return sorted(out)


def cmd_apply(args) -> int:
    units = plan_from(args)
    if not units:
        print("Nothing to restart.")
        return 0
    if not args.yes:
        cmd_plan(args)
        print("\nRe-run with --yes to restart these.")
        return 1
    try:
        with release_lock():
            return _apply_checked(units, allow_dirty=args.allow_dirty)
    except ReleaseBusy:
        print("Refusing: another release is running (by hand or the auto-release timer).")
        return 4


def _apply_checked(units: list[str], allow_dirty: bool = False) -> int:
    if not allow_dirty:
        dirty = dirty_blockers(units)
        if dirty:
            print("Refusing: these files have uncommitted changes and would go live:")
            for f in dirty:
                print(f"  {f}")
            print("Commit them, or check whose they are and pass --allow-dirty.")
            return 2
    return apply_units(units)


def apply_units(units: list[str]) -> int:
    """Restart ``units`` in order, each healthy before the next; stop at the
    first failure. The caller holds ``release_lock`` and has checked them."""
    by_name = {u.name: u for u in UNITS}
    for name in units:
        print(f"-> {name} ...", flush=True)
        if name == WEB_UNIT:
            code = _systemctl("restart", WEB_UNIT)   # blocks until deploy.sh finishes
            ok = code == 0
        else:
            ok = _systemctl("restart", name) == 0 and _healthy(by_name.get(name), name)
        if not ok:
            print(f"   FAILED: {name}. Stopping here; later units were not restarted.\n"
                  f"   journalctl -u {name} -n 50")
            return 3
        print("   ok")
    print("Released.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="See and release what is on disk but not live.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true")
    for name in ("plan", "apply"):
        p = sub.add_parser(name)
        p.add_argument("--files", nargs="+", help="plan for these repo-relative files instead")
        if name == "apply":
            p.add_argument("--yes", action="store_true")
            p.add_argument("--allow-dirty", action="store_true")
    args = ap.parse_args(argv)
    return {"status": cmd_status, "plan": cmd_plan, "apply": cmd_apply}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
