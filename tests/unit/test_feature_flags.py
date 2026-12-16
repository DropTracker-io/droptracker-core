"""Feature flags (services/feature_flags.py).

What must hold: the rule's order (everyone > targets > staff > rollout >
default), a rollout that keeps its people as it widens, user 0 treated as a
real user, unknown flags failing loudly, and a database outage that degrades
to the last snapshot or the defaults instead of an error.
"""
import importlib
import os
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture
def ff(monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "services.feature_flags", os.path.join(_ROOT, "services", "feature_flags.py"))
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "services.feature_flags", mod)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "FLAGS", {
        "beta": mod.Flag("beta", "test flag"),
        "on_by_default": mod.Flag("on_by_default", "test", default=True),
        "secret": mod.Flag("secret", "server only", client=False),
    })
    return mod


def test_no_row_means_default(ff):
    assert ff.evaluate("beta", None) == (False, "default")
    assert ff.evaluate("on_by_default", None) == (True, "default")


def test_rule_order(ff):
    st = ff.FlagState(enabled=False, staff=True, rollout_percent=0,
                      targets={("user", 0), ("group", 7)})
    # user_id 0 is a real account.
    assert ff.evaluate("beta", st, user_id=0) == (True, "user")
    assert ff.evaluate("beta", st, user_id=5, group_ids=[3, 7]) == (True, "group")
    assert ff.evaluate("beta", st, user_id=5, is_staff=True) == (True, "staff")
    assert ff.evaluate("beta", st, user_id=5) == (False, "default")
    st.enabled = True
    assert ff.evaluate("beta", st, user_id=5) == (True, "everyone")


def test_rollout_is_stable_and_monotonic(ff):
    users = range(2000)
    on_at = {}
    for pct in (10, 25, 50, 100):
        st = ff.FlagState(rollout_percent=pct)
        on_at[pct] = {u for u in users if ff.evaluate("beta", st, user_id=u)[0]}
    assert on_at[10] <= on_at[25] <= on_at[50] <= on_at[100]
    assert len(on_at[100]) == 2000
    assert 120 < len(on_at[10]) < 280          # about 10%
    # Another flag picks different people.
    other = {u for u in users if ff.bucket("on_by_default", f"user:{u}") < 10}
    assert other != on_at[10]


def test_group_rollout_without_a_user(ff):
    st = ff.FlagState(rollout_percent=100)
    assert ff.evaluate("beta", st, group_ids=[42])[0] is True
    assert ff.evaluate("beta", st)[0] is False     # nobody to bucket


def test_percent_is_clamped(ff):
    assert ff.evaluate("beta", ff.FlagState(rollout_percent=250), user_id=1)[0] is True
    assert ff.evaluate("beta", ff.FlagState(rollout_percent=-5), user_id=1)[0] is False


def test_unknown_flag_fails_loudly(ff):
    with pytest.raises(KeyError):
        ff.evaluate("bta", None)
    with pytest.raises(KeyError):
        ff.is_enabled("bta")


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


class FakeSession:
    def __init__(self, flags, targets, fail=False):
        self.flags, self.targets, self.fail = flags, targets, fail

    def query(self, model):
        if self.fail:
            raise ConnectionError("db down")
        return _Rows(self.flags if model.__name__ == "FeatureFlag" else self.targets)


class Row:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def test_snapshot_cache_and_outage(ff):
    good = FakeSession([Row(key="beta", enabled=False, staff=False, rollout_percent=0)],
                       [Row(flag_key="beta", target_type="group", target_id=9)])
    ff.invalidate()
    assert ff.is_enabled("beta", group_ids=[9], session=good) is True
    ff.invalidate()
    states = ff.snapshot(good, now=100.0)
    assert states["beta"].targets == {("group", 9)}
    # Inside the cache window the database is not asked again.
    assert ff.snapshot(FakeSession([], [], fail=True), now=110.0) is states
    # After it, an outage keeps serving the last good snapshot.
    assert ff.snapshot(FakeSession([], [], fail=True), now=500.0) is states
    ff.invalidate()
    # With nothing to fall back on, an outage means defaults.
    assert ff.snapshot(FakeSession([], [], fail=True), now=600.0) == {}
    assert ff.is_enabled("on_by_default", session=FakeSession([], [], fail=True)) is True


def test_client_flags_hide_server_only(ff):
    ff.invalidate()
    out = ff.client_flags(user_id=1, session=FakeSession([], []))
    assert set(out) == {"beta", "on_by_default"}
    assert out == {"beta": False, "on_by_default": True}


def test_declared_flags_are_well_formed():
    from importlib import util

    spec = util.spec_from_file_location("_ff_real", os.path.join(_ROOT, "services", "feature_flags.py"))
    mod = util.module_from_spec(spec)
    sys.modules["_ff_real"] = mod
    spec.loader.exec_module(mod)
    for key, f in mod.FLAGS.items():
        assert key == f.key and len(key) <= 64 and key == key.lower()
        assert f.description
