"""services/voice_points.py: counting rules, carry, cap, ledger (D1, D3, D4)."""
from datetime import date, datetime

import pytest

from tests.unit import _gt_db as gdb

vp = None


@pytest.fixture(autouse=True)
def _real_services(monkeypatch):
    global vp
    mods = gdb.load_services(monkeypatch)
    vp = mods["voice_points"]
    yield

PIECE = {"id": "1", "user_id": "500", "channel_id": "77", "afk": False,
         "started_at": "2026-12-18T10:00:00Z", "ended_at": "2026-12-18T10:15:00Z",
         "seconds": 900, "seconds_alone": 300, "seconds_deafened": 200,
         "seconds_alone_deafened": 100, "seconds_with_others": 600}


def rules(**kw):
    base = dict(enabled=True, per_hour=4, daily_cap=0, count_alone=False, count_deafened=True)
    base.update(kw)
    return vp.VoiceRules(**base)


class TestCounting:
    @pytest.mark.parametrize("alone,deaf,expected", [
        (True, True, 900),
        (False, True, 600),
        (True, False, 700),
        (False, False, 500),   # 900 - 300 - 200 + 100 (overlap added back)
    ])
    def test_rule_combinations(self, alone, deaf, expected):
        assert vp.counted_seconds(PIECE, rules(count_alone=alone, count_deafened=deaf)) == expected

    def test_afk_never_counts(self):
        assert vp.counted_seconds({**PIECE, "afk": True}, rules(count_alone=True)) == 0

    def test_excluded_channel(self):
        assert vp.counted_seconds(PIECE, rules(excluded=frozenset({"77"}))) == 0

    def test_rules_from_config_defaults_and_sentinels(self):
        r = vp.rules_from_config({})
        assert (r.enabled, r.per_hour, r.daily_cap, r.count_alone, r.count_deafened) == (False, 1, 0, False, True)
        r = vp.rules_from_config({"voice_points_enabled": "1", "voice_points_per_hour": "junk",
                                  "voice_points_daily_cap": "-5", "voice_count_deafened": "0",
                                  "voice_excluded_channels": "1, 2,,"})
        assert r.enabled and r.per_hour == 1 and r.daily_cap == 0 and not r.count_deafened
        assert r.excluded == frozenset({"1", "2"})
        assert not vp.rules_from_config({"voice_points_enabled": "1", "voice_points_per_hour": "0"}).active


class TestCarry:
    D = date(2026, 12, 18)

    def test_three_twenty_minutes_make_an_hour(self):
        st = vp.Carry()
        total = 0
        for _ in range(3):
            pts, st = vp.apply_seconds(st, 1200, self.D, rules(per_hour=1))
            total += pts
        assert total == 1 and st.carry_seconds == 0

    def test_remainder_kept(self):
        pts, st = vp.apply_seconds(vp.Carry(), 1000, self.D, rules(per_hour=4))  # 900s per point
        assert pts == 1 and st.carry_seconds == 100

    def test_cap_discards_above_and_not_carried(self):
        st = vp.Carry()
        pts, st = vp.apply_seconds(st, 3600 * 3, self.D, rules(per_hour=1, daily_cap=2))
        assert pts == 2 and st.carry_seconds == 0 and st.points_today == 2
        pts, st = vp.apply_seconds(st, 3600, self.D, rules(per_hour=1, daily_cap=2))
        assert pts == 0 and st.carry_seconds == 0

    def test_cap_resets_across_utc_midnight_carry_moves_on(self):
        st = vp.Carry()
        _, st = vp.apply_seconds(st, 3600 * 2 + 1800, self.D, rules(per_hour=1, daily_cap=5))
        assert st.carry_seconds == 1800
        pts, st = vp.apply_seconds(st, 1800, date(2026, 12, 19), rules(per_hour=1, daily_cap=5))
        assert pts == 1 and st.points_today == 1 and st.day == date(2026, 12, 19)

    def test_late_piece_books_to_open_day(self):
        st = vp.Carry(day=date(2026, 12, 19), points_today=2)
        pts, st = vp.apply_seconds(st, 3600, self.D, rules(per_hour=1, daily_cap=2))
        assert pts == 0 and st.day == date(2026, 12, 19)


class Link:
    def __init__(self, gid, scopes="ign.read,ign.write,voice.read", names_source=False):
        self.group_id, self.scopes, self.names_source = gid, scopes, names_source


@pytest.fixture
def s(monkeypatch):
    sess = gdb.make_session()
    import db.point_standings as ps

    monkeypatch.setattr(ps, "group_points_active", lambda gid, session=None: gid != 99)
    gdb.group(sess, 10, "900")
    gdb.group(sess, 11, "900")
    gdb.user(sess, 0, "500")
    gdb.player(sess, 1, "Main", 0)
    gdb.player(sess, 2, "Alt", 0)
    gdb.join(sess, 1, 10, 0)
    gdb.join(sess, 2, 11, 0)
    for gid in (10, 11):
        gdb.config(sess, gid, "voice_points_enabled", "1")
        gdb.config(sess, gid, "voice_points_per_hour", "4")
    from db.main_accounts import recompute_users

    recompute_users(sess, [0])
    sess.commit()
    yield sess
    sess.close()


def piece(pid, seconds=900, ended="2026-12-18T10:15:00Z", user="500", **kw):
    return {**PIECE, "id": str(pid), "seconds": seconds, "seconds_alone": 0, "seconds_deafened": 0,
            "seconds_alone_deafened": 0, "ended_at": ended, "user_id": user, **kw}


class TestAward:
    def run(self, s, pieces, links=(10, 11)):
        ctx = vp.BatchContext()
        total = 0
        for p in pieces:
            total += vp.handle_piece(s, "900", p, ctx, [Link(g) for g in links])
        s.commit()
        return total, ctx

    def test_two_clans_on_one_server_both_paid(self, s):
        total, _ = self.run(s, [piece(1)])
        assert total == 2
        rows = gdb.points(s)
        assert [(r[0], r[1], r[2], r[3], r[4]) for r in rows] == [
            (1, 10, 1, "Voice time", 30), (2, 11, 1, "Voice time", 30)]

    def test_replay_is_idempotent(self, s):
        self.run(s, [piece(1)])
        total, ctx = self.run(s, [piece(1)])
        assert total == 0 and ctx.stats["duplicates"] == 2
        assert sum(r[2] for r in gdb.points(s)) == 2

    def test_one_row_per_day_updated_in_place(self, s):
        self.run(s, [piece(1), piece(2), piece(3)], links=(10,))
        assert [(r[2], r[5][:10] if isinstance(r[5], str) else r[5].date().isoformat())
                for r in gdb.points(s, 10)] == [(3, "2026-12-18")]
        self.run(s, [piece(4, ended="2026-12-19T00:10:00Z")], links=(10,))
        assert [r[2] for r in gdb.points(s, 10)] == [3, 1]

    def test_member_left_drops_time(self, s):
        gdb.leave(s, 1, 10)
        total, ctx = self.run(s, [piece(1)], links=(10,))
        assert total == 0 and ctx.stats["dropped_not_member"] == 1

    def test_unknown_discord_user_dropped(self, s):
        total, ctx = self.run(s, [piece(1, user="123")], links=(10,))
        assert total == 0 and ctx.stats["dropped_no_user"] == 1

    def test_no_main_dropped(self, s):
        gdb.user(s, 5, "555")
        total, ctx = self.run(s, [piece(1, user="555")], links=(10,))
        assert total == 0 and ctx.stats["dropped_no_main"] == 1

    def test_points_system_off_or_voice_off_or_no_scope(self, s):
        gdb.group(s, 99, "900")
        assert self.run(s, [piece(1)], links=(99,))[0] == 0
        from sqlalchemy import text

        s.execute(text("UPDATE group_configurations SET config_value='0' "
                       "WHERE group_id=10 AND config_key='voice_points_enabled'"))
        assert self.run(s, [piece(2)], links=(10,))[0] == 0
        ctx = vp.BatchContext()
        assert vp.handle_piece(s, "900", piece(3), ctx, [Link(11, scopes="ign.read")]) == 0

    def test_reset_rows_are_never_resurrected(self, s):
        self.run(s, [piece(1), piece(2)], links=(10,))
        from sqlalchemy import text

        s.execute(text("DELETE FROM player_points WHERE group_id = 10"))
        s.commit()
        self.run(s, [piece(3)], links=(10,))
        assert [r[2] for r in gdb.points(s, 10)] == [1]

    def test_main_change_mid_day_starts_new_row(self, s):
        gdb.join(s, 2, 10, 0)
        from db.main_accounts import set_choice

        set_choice(s, 0, 1)
        self.run(s, [piece(1)], links=(10,))
        set_choice(s, 0, 2)
        self.run(s, [piece(2)], links=(10,))
        assert [(r[0], r[2]) for r in gdb.points(s, 10)] == [(1, 1), (2, 1)]

    def test_month_summary(self, s):
        self.run(s, [piece(1), piece(2, seconds=600)], links=(10,))
        got = vp.month_summary(s, 10, "500", now=datetime(2026, 12, 20))
        assert got == {"seconds": 1500, "points": 1}
        assert vp.month_summary(s, 10, "500", now=datetime(2027, 1, 2)) == {"seconds": 0, "points": 0}
        assert vp.format_duration(3720) == "1h 2m"
