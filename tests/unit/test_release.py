"""Restart-aware releases (scripts/release.py, utils/loaded_modules.py).

What must hold: a changed file maps to the units that load it and to no
others; restarts come out in a safe order; a unit is stale exactly when a file
it loaded changed after it started; and code left on disk for half a day turns
into one alert.
"""
import importlib.util
import json
import os
import sys
import time
import types

import pytest

from utils import loaded_modules

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load_release():
    spec = importlib.util.spec_from_file_location(
        "_release_under_test", os.path.join(_ROOT, "scripts", "release.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_release_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


release = _load_release()


def _write(root, rel, text=""):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def repo(tmp_path):
    _write(tmp_path, "app/__init__.py", "from app import routes\n")
    _write(tmp_path, "app/routes.py",
           "from .helpers import fmt\nimport json\n\ndef handler():\n"
           "    from services import heavy\n    return heavy\n")
    _write(tmp_path, "app/helpers.py", "def fmt():\n    pass\n")
    _write(tmp_path, "services/__init__.py", "")
    _write(tmp_path, "services/heavy.py", "from utils.tools import x\n")
    _write(tmp_path, "utils/__init__.py", "")
    _write(tmp_path, "utils/tools.py", "x = 1\n")
    _write(tmp_path, "bots/__init__.py", "")
    _write(tmp_path, "bots/main.py", "from utils import tools\n")
    _write(tmp_path, "notes.txt", "not code")
    return tmp_path


def test_closure_follows_relative_lazy_and_submodule_imports(repo):
    files = release.closure(str(repo), "app")
    assert files == {"app/__init__.py", "app/routes.py", "app/helpers.py",
                     "services/__init__.py", "services/heavy.py",
                     "utils/__init__.py", "utils/tools.py"}
    # `from utils import tools` names a submodule.
    assert release.closure(str(repo), "bots.main") == {
        "bots/__init__.py", "bots/main.py", "utils/__init__.py", "utils/tools.py"}


def test_files_map_to_units(repo):
    closures = {"api": release.closure(str(repo), "app"),
                "bot": release.closure(str(repo), "bots.main")}
    assert release.units_for_files(closures, ["app/helpers.py"]) == {"api": ["app/helpers.py"]}
    assert set(release.units_for_files(closures, ["utils/tools.py"])) == {"api", "bot"}
    assert release.units_for_files(closures, ["README.md"]) == {}


def test_restart_order():
    got = release.order(["droptracker-node", "droptracker-core", "droptracker-webapi",
                         "droptracker-webhook-consumer", "droptracker-webhooks"])
    assert got == ["droptracker-webhook-consumer", "droptracker-webapi",
                   "droptracker-core", "droptracker-webhooks", "droptracker-node"]


def test_staleness_uses_start_time(repo, monkeypatch):
    monkeypatch.setattr(release, "REPO", str(repo))
    os.utime(repo / "app/helpers.py", (2000, 2000))
    os.utime(repo / "utils/tools.py", (500, 500))
    files = {u.name: (set(), "reported") for u in release.UNITS}
    files["droptracker-api"] = ({"app/helpers.py", "utils/tools.py"}, "reported")
    started = {"droptracker-api": 1000}
    rows = release.stale_units(str(repo), files=files, started=lambda u: started.get(u, 1000))
    api = next(r for r in rows if r.unit == "droptracker-api")
    assert api.stale and api.newer == ["app/helpers.py"]
    assert not next(r for r in rows if r.unit == "droptracker-core").stale


class FakeRedis:
    def __init__(self):
        self.h = {}

    def hset(self, k, f, v):
        self.h.setdefault(k, {})[f] = v

    def hgetall(self, k):
        return dict(self.h.get(k, {}))

    def expire(self, k, ttl):
        pass

    def pipeline(self):
        return self

    def execute(self):
        pass

    def scan_iter(self, *a, **kw):
        raise AssertionError("must not SCAN: it walks the whole keyspace")


def test_stranded_code_alerts_after_twelve_hours(repo, monkeypatch):
    monkeypatch.setattr(release, "REPO", str(repo))
    conn = FakeRedis()
    import time as _t
    conn.hset("release:loaded:droptracker-api", "11",
              json.dumps({"at": _t.time(), "files": ["app/helpers.py"]}))
    conn.hset("release:loaded:droptracker-api", "12",
              json.dumps({"at": _t.time(), "files": ["utils/tools.py"]}))
    os.utime(repo / "app/helpers.py", (10_000, 10_000))
    os.utime(repo / "utils/tools.py", (100, 100))
    started = lambda u: 1_000  # noqa: E731

    rows = release.stranded_rows(now=10_000 + 3600, conn=conn, started=started, web=False)
    assert rows == [("stranded:droptracker-api", "Code on disk not live: droptracker-api", True, "")]

    later = release.stranded_rows(now=10_000 + 13 * 3600, conn=conn, started=started, web=False)
    key, label, ok, detail = later[0]
    assert ok is False and "app/helpers.py" in detail and "13 h" in detail
    # Units that never reported are not judged.
    assert all(r[0] == "stranded:droptracker-api" for r in later)


# --------------------------------------------------------------------------- #
# utils/loaded_modules
# --------------------------------------------------------------------------- #

def test_unit_name_from_cgroup():
    assert loaded_modules.unit_name("0::/system.slice/droptracker-api.service\n") == "droptracker-api"
    assert loaded_modules.unit_name("0::/user.slice/user-1000.slice/session-3.scope\n") is None


def test_loaded_files_keeps_repo_sources_only(tmp_path):
    root = str(tmp_path)
    mods = {
        "a": types.SimpleNamespace(__file__=os.path.join(root, "web_api", "x.py")),
        "b": types.SimpleNamespace(__file__=os.path.join(root, "venv", "lib", "q.py")),
        "c": types.SimpleNamespace(__file__="/usr/lib/python3.11/json/__init__.py"),
        "d": types.SimpleNamespace(__file__=os.path.join(root, "ext.so")),
        "e": types.SimpleNamespace(),
    }
    assert loaded_modules.loaded_files(mods, repo=root) == [os.path.join("web_api", "x.py")]


def test_report_and_read_round_trip(monkeypatch):
    conn = FakeRedis()
    monkeypatch.setattr(loaded_modules, "loaded_files", lambda: ["a.py", "b.py"])
    loaded_modules.report("droptracker-api", conn)
    now = time.time()
    conn.hset("release:loaded:droptracker-api", "999", json.dumps({"at": now, "files": ["c.py"]}))
    conn.hset("release:loaded:droptracker-api", "998",
              json.dumps({"at": now - 3600, "files": ["dead.py"]}))     # stopped reporting
    files, n = loaded_modules.read(conn, "droptracker-api")
    assert files == {"a.py", "b.py", "c.py"} and n == 2


def test_never_starts_in_tests():
    assert loaded_modules.start() is False
