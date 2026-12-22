"""GuildTracker link: link state (t502), name pushes (t505), event reader (t503)."""
import json
from datetime import datetime

import pytest
from sqlalchemy import text

from tests.unit import _gt_db as gdb

NOW = datetime(2026, 12, 18, 12, 0, 0)


class GtError(Exception):
    pass


@pytest.fixture
def mods(monkeypatch):
    m = gdb.load_services(monkeypatch)
    monkeypatch.setattr(m["guildtracker_link"], "link_enabled",
                        lambda gid, **kw: int(gid) not in (13,))
    import db.point_standings as ps

    monkeypatch.setattr(ps, "group_points_active", lambda gid, session=None: True)
    return m


@pytest.fixture
def s():
    sess = gdb.make_session()
    yield sess
    sess.close()


def remote(gid, scopes=("ign.read", "ign.write", "voice.read")):
    return {"id": gid, "name": "srv", "bot_present": True, "scopes": list(scopes),
            "connected_at": "2026-12-01T00:00:00Z"}


# --------------------------------------------------------------------------- #
# t502
# --------------------------------------------------------------------------- #
class TestPlan:
    def test_shared_guild_lowest_group_is_names_clan(self, mods):
        L = mods["guildtracker_link"]
        plan = L.plan_links([remote("900")], {"900": [12, 10]}, [], NOW)
        assert set(plan.upserts) == {10, 12}
        assert plan.upserts[10]["names_source"] and not plan.upserts[12]["names_source"]
        assert sorted(plan.newly_connected) == [10, 12]
        assert plan.upserts[10]["scopes"] == "ign.read,ign.write,voice.read"

    def test_admin_choice_is_kept(self, mods):
        L = mods["guildtracker_link"]
        existing = [L.LinkRow(10, "900", True, False), L.LinkRow(12, "900", True, True)]
        plan = L.plan_links([remote("900")], {"900": [10, 12]}, existing, NOW)
        assert plan.upserts[12]["names_source"] and not plan.upserts[10]["names_source"]
        assert plan.newly_connected == []

    def test_missing_guild_disconnects_and_unmapped_ignored(self, mods):
        L = mods["guildtracker_link"]
        existing = [L.LinkRow(10, "900", True, True)]
        plan = L.plan_links([remote("901")], {}, existing, NOW)
        assert plan.disconnect == [10]
        assert plan.unmapped_guilds == ["901"]


class FakeClient:
    def __init__(self, guilds=(), igns=None, events=None, errors=None):
        self._guilds = list(guilds)
        self._igns = igns or {}
        self._events = list(events or [])
        self.errors = errors or {}
        self.calls = []

    def guilds(self):
        return self._guilds

    def igns(self, guild_id):
        self.calls.append(("igns", guild_id))
        return list(self._igns.get(str(guild_id), []))

    def put_ign(self, guild_id, uid, ign, alts=None, retry=False):
        self.calls.append(("put", str(uid), ign, tuple(alts or ())))
        if retry:
            self.calls.append(("retried", str(uid)))
        err = self.errors.get(str(uid))
        if err:
            raise err
        return {"changed": True}

    def delete_ign(self, guild_id, uid):
        self.calls.append(("delete", str(uid)))
        err = self.errors.get(str(uid))
        if err:
            raise err
        return {"cleared": True}

    def lookup_igns(self, guild_id, names):
        return {names[0]: "999"}

    def events(self, after, **kw):
        page = self._events.pop(0) if self._events else {"data": [], "next": str(after), "has_more": False}
        self.calls.append(("events", after))
        return page


class TestLinkDb:
    def test_sync_and_names_clan_uniqueness(self, mods, s):
        L = mods["guildtracker_link"]
        gdb.group(s, 10, "900")
        gdb.group(s, 12, " 900 ")
        L.sync_links(s, FakeClient([remote("900")]), NOW)
        s.commit()
        assert L.names_clan_for_guild(s, "900") == 10
        assert L.get_link(s, 12).resync_requested_at == NOW
        prev = L.set_names_clan(s, 12)
        s.commit()
        assert prev == 10
        holders = s.execute(text("SELECT group_id FROM guildtracker_links WHERE names_source = 1")).fetchall()
        assert [h[0] for h in holders] == [12]
        # Next sync keeps the admin's choice.
        L.sync_links(s, FakeClient([remote("900")]), NOW)
        s.commit()
        assert L.names_clan_for_guild(s, "900") == 12

    def test_disconnect_keeps_history(self, mods, s):
        L = mods["guildtracker_link"]
        gdb.group(s, 10, "900")
        L.sync_links(s, FakeClient([remote("900")]), NOW)
        s.commit()
        L.sync_links(s, FakeClient([]), NOW)
        s.commit()
        link = L.get_link(s, 10)
        assert link is not None and not link.connected and link.disconnected_at == NOW


# --------------------------------------------------------------------------- #
# t505
# --------------------------------------------------------------------------- #
def gt_error(code, status=409):
    from utils import guildtracker as gt

    return gt.GuildTrackerError("x", status=status, code=code)


def setup_names(mods, s):
    L = mods["guildtracker_link"]
    gdb.group(s, 10, "900")
    gdb.group(s, 12, "900")
    gdb.user(s, 0, "500")
    gdb.user(s, 1, "501")
    gdb.player(s, 1, "Zero Main", 0)
    gdb.player(s, 2, "Zero Alt", 0)
    gdb.player(s, 3, "Zero Hidden", 0, hidden=1)
    gdb.player(s, 4, "One", 1)
    for pid, uid in ((1, 0), (2, 0), (3, 0), (4, 1)):
        gdb.join(s, pid, 10, uid)
    gdb.seen(s, 1, datetime(2026, 12, 1))
    L.sync_links(s, FakeClient([remote("900")]), NOW)
    s.commit()
    return L.get_link(s, 10)


class TestNames:
    def test_diff(self, mods):
        N = mods["guildtracker_names"]
        D = N.Desired
        desired = {"1": D("A", ("B",)), "2": D("C", ())}
        rem = {"1": {"ign": "A", "alts": ["b"], "source": "app"},
               "3": {"ign": "X", "alts": [], "source": "app"},
               "4": {"ign": "Y", "alts": [], "source": "member"}}
        puts, deletes = N.diff(desired, rem)
        assert puts == [("2", D("C", ()))]
        assert deletes == ["3"]          # member-set names are never deleted

    def test_desired_skips_hidden_and_uses_main(self, mods, s):
        N = mods["guildtracker_names"]
        setup_names(mods, s)
        got = N.desired_for_group(s, 10)
        assert got["500"] == N.Desired("Zero Main", ("Zero Alt",))
        assert got["501"] == N.Desired("One", ())

    def test_full_sync_puts_deletes_and_flags_unclaimed(self, mods, s):
        N = mods["guildtracker_names"]
        link = setup_names(mods, s)
        client = FakeClient(igns={"900": [
            {"user_id": "501", "ign": "One", "alts": [], "source": "app"},
            {"user_id": "777", "ign": "Gone", "alts": [], "source": "app"},
            {"user_id": "778", "ign": "Typed", "alts": [], "source": "member"},
        ]})
        stats = N.full_sync(s, client, link, now=NOW)
        s.commit()
        assert ("put", "500", "Zero Main", ("Zero Alt",)) in client.calls
        assert ("delete", "777") in client.calls
        assert not any(c[0] == "put" and c[1] == "501" for c in client.calls)
        assert stats["put"] == 1 and stats["deleted"] == 1
        issues = s.execute(text("SELECT discord_user_id, kind, detail FROM guildtracker_name_issues")).fetchall()
        assert ("778", "unclaimed_name", "Typed") in [tuple(i) for i in issues]
        assert link.last_full_sync_at == NOW and link.resync_requested_at is None

    @pytest.mark.parametrize("code,kind", [("member_owned", "member_owned"), ("blocked_name", "blocked_name"),
                                           ("name_taken", "name_taken")])
    def test_error_codes_recorded(self, mods, s, code, kind):
        N = mods["guildtracker_names"]
        link = setup_names(mods, s)
        client = FakeClient(errors={"500": gt_error(code)})
        N.full_sync(s, client, link, now=NOW)
        s.commit()
        rows = s.execute(text("SELECT kind, detail FROM guildtracker_name_issues WHERE discord_user_id='500'")).fetchall()
        assert rows and rows[0][0] == kind
        if kind == "name_taken":
            assert "999" in rows[0][1]
        # The other member was still pushed.
        assert any(c[0] == "put" and c[1] == "501" for c in client.calls)

    def test_ign_off_pauses_link(self, mods, s):
        N = mods["guildtracker_names"]
        link = setup_names(mods, s)
        client = FakeClient(errors={"500": gt_error("ign_off"), "501": gt_error("ign_off")})
        N.full_sync(s, client, link, now=NOW)
        assert link.names_off_at is not None
        assert len([c for c in client.calls if c[0] == "put"]) == 1   # stopped after the first

    def test_names_off_probed_every_30_minutes_and_recovers(self, mods, s):
        from datetime import timedelta

        N, W = mods["guildtracker_names"], mods["guildtracker_worker"]
        link = setup_names(mods, s)
        N.full_sync(s, FakeClient(errors={"500": gt_error("ign_off")}), link, now=NOW)
        s.commit()
        assert link.names_off_at is not None and link.resync_requested_at is None
        off_at = link.names_off_at
        # Too soon: nothing queued.
        assert not W.probe_names_off(s, link, off_at + timedelta(minutes=10))
        # After 30 minutes a full sync is queued, then not again for 30 more.
        t1 = off_at + timedelta(minutes=31)
        assert W.probe_names_off(s, link, t1)
        assert link.resync_requested_at == t1
        link.resync_requested_at = None
        assert not W.probe_names_off(s, link, t1 + timedelta(minutes=20))
        assert W.probe_names_off(s, link, t1 + timedelta(minutes=31))
        # The server turned names back on: the queued sync pushes and clears it.
        W.requested_full_syncs(s, FakeClient())
        assert link.names_off_at is None and link.resync_requested_at is None

    def test_sweep_queues_probe_for_names_off_link(self, mods, s):
        from datetime import timedelta

        N, W = mods["guildtracker_names"], mods["guildtracker_worker"]
        link = setup_names(mods, s)
        N.full_sync(s, FakeClient(errors={"500": gt_error("ign_off")}), link, now=NOW)
        s.commit()
        client = FakeClient()
        W.mains_sweep(s, client, link.names_off_at + timedelta(hours=1))
        assert link.resync_requested_at is not None
        assert not [c for c in client.calls if c[0] == "put"]   # the sweep itself pushes nothing

    def test_link_sync_follows_the_names_switch(self, mods, s):
        L = mods["guildtracker_link"]
        link = setup_names(mods, s)
        link.resync_requested_at = None
        L.sync_links(s, FakeClient([{**remote("900"), "names_enabled": False}]), NOW)
        assert link.names_off_at == NOW and link.resync_requested_at is None
        # On again: resumes at once, without waiting for the 30 minute probe.
        L.sync_links(s, FakeClient([{**remote("900"), "names_enabled": True}]), NOW)
        assert link.names_off_at is None and link.resync_requested_at == NOW

    def test_link_check_wakes_the_worker_once(self, mods):
        L = mods["guildtracker_link"]

        class R(dict):
            def set(self, k, v, ex=None):
                self[k] = v

            def delete(self, k):
                return 1 if self.pop(k, None) else 0

        r = R()
        L.request_link_check(r)
        assert L.take_link_check(r) and not L.take_link_check(r)

    def test_full_sync_retries_refused_nicknames(self, mods, s):
        N = mods["guildtracker_names"]
        link = setup_names(mods, s)
        N.record_issue(s, 10, "501", "nickname_failed", "missing_permission")
        s.commit()
        client = FakeClient(igns={"900": [{"user_id": "501", "ign": "One", "alts": [], "source": "app"}]})
        N.full_sync(s, client, link, now=NOW)
        s.commit()
        assert ("retried", "501") in client.calls and ("retried", "500") not in client.calls
        assert not s.execute(text("SELECT 1 FROM guildtracker_name_issues WHERE discord_user_id='501'")).fetchall()

    def test_member_not_on_the_server_is_not_a_problem(self, mods, s):
        E = mods["guildtracker_events"]
        setup_names(mods, s)
        E.read_pass(s, FakeClient(events=[{"data": [
            {"id": "5", "type": "ign.nickname_failed", "guild_id": "900",
             "data": {"user_id": "501", "reason": "not_in_server"}}], "next": "5", "has_more": False}]), NOW)
        assert not s.execute(text("SELECT 1 FROM guildtracker_name_issues")).fetchall()

    def test_404_disconnects(self, mods, s):
        from utils import guildtracker as gt

        N = mods["guildtracker_names"]
        link = setup_names(mods, s)
        client = FakeClient(errors={"500": gt.NotConnected("gone", status=404)})
        N.full_sync(s, client, link, now=NOW)
        assert not link.connected

    def test_push_users_after_hide_sends_new_alts(self, mods, s):
        N = mods["guildtracker_names"]
        link = setup_names(mods, s)
        N.full_sync(s, FakeClient(), link, now=NOW)
        s.commit()
        s.execute(text("UPDATE players SET hidden = 1 WHERE player_id = 2"))
        client = FakeClient()
        N.push_users(s, client, [0])
        assert client.calls == [("put", "500", "Zero Main", ())]
        # Nothing changed: nothing sent.
        client2 = FakeClient()
        N.push_users(s, client2, [0])
        assert client2.calls == []

    def test_member_left_gets_delete_on_sweep(self, mods, s):
        N = mods["guildtracker_names"]
        W = mods["guildtracker_worker"]
        link = setup_names(mods, s)
        N.full_sync(s, FakeClient(), link, now=NOW)
        s.commit()
        gdb.leave(s, 4, 10)
        client = FakeClient()
        W.mains_sweep(s, client)
        assert ("delete", "501") in client.calls

    def test_names_clan_switch_clears_members_only_in_old(self, mods, s):
        N = mods["guildtracker_names"]
        L = mods["guildtracker_link"]
        link = setup_names(mods, s)
        N.full_sync(s, FakeClient(), link, now=NOW)
        s.commit()
        gdb.join(s, 1, 12, 0)            # user 0 is in both clans, user 1 only in 10
        L.set_names_clan(s, 12)
        new_link = L.get_link(s, 12)
        client = FakeClient()
        N.clear_old_names_clan(s, client, 10, new_link)
        assert client.calls == [("delete", "501")]

    def test_flag_off_group_not_pushed(self, mods, s):
        N = mods["guildtracker_names"]
        gdb.group(s, 13, "950")
        mods["guildtracker_link"].sync_links(s, FakeClient([remote("950")]), NOW)
        assert N._names_links(s, [13]) == []

    def test_dirty_queue_debounce(self, mods):
        N = mods["guildtracker_names"]

        class R:
            def __init__(self):
                self.z = {}

            def zadd(self, key, mapping):
                self.z.update(mapping)

            def zrangebyscore(self, key, lo, hi, start=0, num=None, withscores=False):
                return [(k, v) for k, v in self.z.items() if v <= hi][:num]

            def zscore(self, key, m):
                return self.z.get(m)

            def zrem(self, key, m):
                self.z.pop(m, None)

            def zcard(self, key):
                return len(self.z)

        r = R()
        N.mark_user_dirty(0, r=r, now=100.0)
        assert N.pop_due_users(r=r, now=102.0) == []
        assert N.pop_due_users(r=r, now=106.0) == [0]
        assert N.pending_count(r=r) == 0

    def test_resync_cooldown(self, mods, s):
        N = mods["guildtracker_names"]
        link = setup_names(mods, s)
        link.resync_requested_at = None
        link.last_full_sync_at = NOW
        assert N.request_resync(s, 10, now=NOW) is False
        from datetime import timedelta

        assert N.request_resync(s, 10, now=NOW + timedelta(minutes=11)) is True


# --------------------------------------------------------------------------- #
# t503
# --------------------------------------------------------------------------- #
class TestEvents:
    def test_cursor_advances_and_dispatches(self, mods, s):
        E = mods["guildtracker_events"]
        setup_names(mods, s)
        gdb.config(s, 10, "voice_points_enabled", "1")
        gdb.config(s, 10, "voice_points_per_hour", "60")
        from db.main_accounts import recompute_users

        recompute_users(s, [0, 1])
        s.commit()
        piece = {"id": "77", "user_id": "500", "channel_id": "1", "afk": False,
                 "ended_at": "2026-12-18T10:00:00Z", "seconds": 120, "seconds_alone": 0,
                 "seconds_deafened": 0, "seconds_alone_deafened": 0}
        client = FakeClient(events=[
            {"data": [
                {"id": "5", "type": "voice.session", "guild_id": "900", "data": piece},
                {"id": "6", "type": "ign.nickname_failed", "guild_id": "900",
                 "data": {"user_id": "501", "reason": "missing_permissions"}},
                {"id": "7", "type": "voice.session", "guild_id": "123", "data": piece},
            ], "next": "7", "has_more": True},
            {"data": [{"id": "8", "type": "ign.updated", "guild_id": "900",
                       "data": {"user_id": "501", "ign": "Not Mine", "source": "member"}}],
             "next": "8", "has_more": False},
        ])
        stats = E.read_pass(s, client, NOW)
        assert stats["pages"] == 2 and stats["events"] == 4 and stats["skipped"] == 1
        assert E.get_state(s, E.CURSOR_KEY) == "8"
        assert [r[2] for r in gdb.points(s, 10)] == [2]
        kinds = {tuple(r) for r in s.execute(text(
            "SELECT discord_user_id, kind FROM guildtracker_name_issues")).fetchall()}
        assert ("501", "nickname_failed") in kinds and ("501", "unclaimed_name") in kinds
        # Replay from an old cursor pays nothing twice.
        E.set_state(s, E.CURSOR_KEY, "0")
        s.commit()
        client2 = FakeClient(events=[{"data": [
            {"id": "5", "type": "voice.session", "guild_id": "900", "data": piece}],
            "next": "5", "has_more": False}])
        E.read_pass(s, client2, NOW)
        assert [r[2] for r in gdb.points(s, 10)] == [2]

    def test_bad_event_skipped_not_wedged(self, mods, s, monkeypatch):
        E = mods["guildtracker_events"]
        setup_names(mods, s)

        def boom(*a, **k):
            raise RuntimeError("bad")

        monkeypatch.setattr(mods["voice_points"], "handle_piece", boom)
        client = FakeClient(events=[{"data": [
            {"id": "9", "type": "voice.session", "guild_id": "900", "data": {}}],
            "next": "9", "has_more": False}])
        stats = E.read_pass(s, client, NOW)
        assert stats["errors"] == 1 and E.get_state(s, E.CURSOR_KEY) == "9"

    def test_worker_pass_runs_end_to_end(self, mods, s, monkeypatch):
        W = mods["guildtracker_worker"]
        N = mods["guildtracker_names"]
        monkeypatch.setattr(N, "pop_due_users", lambda: [])
        monkeypatch.setattr(mods["guildtracker_link"], "take_link_check", lambda: False)
        setup_names(mods, s)
        client = FakeClient([remote("900")])
        out = W.run_pass(s, client, W.WorkerState(), now=NOW, mono=1000.0)
        # The new connection asked for a full sync, which ran.
        assert out["full"]["put"] == 2
        assert ("igns", "900") in client.calls


# --------------------------------------------------------------------------- #
# t508: the settings card payload
# --------------------------------------------------------------------------- #
class TestCard:
    def test_card_reports_state_issues_and_shared_server(self, mods, s, monkeypatch):
        from types import SimpleNamespace

        from web_api.routes import guildtracker as route

        N = mods["guildtracker_names"]
        link = setup_names(mods, s)
        N.record_issue(s, 10, "500", "nickname_failed", "missing_permissions")
        N.record_issue(s, 10, "501", "unclaimed_name", "Typed")
        gdb.config(s, 10, "voice_points_enabled", "1")
        from db.main_accounts import recompute_users

        recompute_users(s, [0, 1])
        s.commit()
        group = SimpleNamespace(group_id=10, guild_id="900", group_name="G10")
        card = route._card(s, group, None)
        assert card["connected"] and card["connect_url"].endswith("/dashboard/900/integrations")
        assert card["names"]["this_clan"] and card["names"]["allowed"]
        assert card["voice"]["awarding"] is True
        assert card["shared_with"] == [{"group_id": 12, "group_name": "G12", "names_clan": False}]
        assert card["issues"]["nickname_failed"][0]["name"] == "Zero Main"
        assert card["issues"]["unclaimed_name"][0]["detail"] == "Typed"
        text_blob = json.dumps(card).lower()
        for word in ("api", "webhook", "developer"):
            assert word not in text_blob.replace("guildtracker.app", "")

    def test_card_not_connected(self, mods, s, monkeypatch):
        from types import SimpleNamespace

        from web_api.routes import guildtracker as route

        asked = []
        monkeypatch.setattr(mods["guildtracker_link"], "request_link_check", lambda: asked.append(1))
        group = SimpleNamespace(group_id=20, guild_id="321", group_name="G20")
        card = route._card(s, group, None)
        assert card["connected"] is False and "321" in card["connect_url"]
        assert asked   # the worker looks for the new connection on its next pass
