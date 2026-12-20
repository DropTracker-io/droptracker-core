"""db/main_accounts.py: main account per member per clan (D1, D2)."""
from datetime import datetime

import pytest

from db.main_accounts import (Account, alts_for, main_player_for, recompute_groups, recompute_users,
                              resolve_main, set_choice)
from tests.unit import _gt_db as gdb

T = datetime


def acc(pid, hidden=False, seen=None, added=None):
    return Account(pid, hidden, seen, added or T(2024, 1, pid % 28 + 1))


class TestResolve:
    def test_explicit_pick_wins(self):
        accs = [acc(1, seen=T(2026, 12, 1)), acc(2, seen=T(2026, 1, 1))]
        assert resolve_main(accs, 2) == 2

    def test_pick_not_in_clan_falls_back_to_activity(self):
        accs = [acc(1, seen=T(2026, 1, 1)), acc(2, seen=T(2026, 12, 1))]
        assert resolve_main(accs, 99) == 2

    def test_hidden_pick_is_never_main(self):
        accs = [acc(1, hidden=True, seen=T(2026, 12, 1)), acc(2, seen=T(2026, 1, 1))]
        assert resolve_main(accs, 1) == 2

    def test_default_by_most_recent_activity(self):
        accs = [acc(1, seen=T(2026, 1, 1)), acc(2), acc(3, seen=T(2026, 6, 1))]
        assert resolve_main(accs, None) == 3

    def test_earliest_claim_fallback(self):
        accs = [acc(5, added=T(2025, 5, 1)), acc(6, added=T(2023, 1, 1))]
        assert resolve_main(accs, None) == 6

    def test_all_hidden_means_none(self):
        assert resolve_main([acc(1, hidden=True)], 1) is None
        assert resolve_main([], None) is None

    def test_alts_exclude_main_and_hidden(self):
        accs = [acc(1), acc(2, hidden=True), acc(3)]
        assert alts_for(accs, 1) == [3]


@pytest.fixture
def s():
    sess = gdb.make_session()
    yield sess
    sess.close()


class TestDb:
    def setup_clan(self, s):
        gdb.group(s, 10, "900")
        gdb.group(s, 11, "900")
        gdb.user(s, 0, "500")          # user 0 is a real account
        gdb.player(s, 1, "Main0", 0)
        gdb.player(s, 2, "Alt0", 0)
        gdb.player(s, 3, "Other0", 0)
        gdb.join(s, 1, 10, 0)
        gdb.join(s, 2, 10, 0)
        gdb.join(s, 2, 10, 0)          # duplicate membership row: still one member
        gdb.join(s, 3, 11, 0)

    def test_user_zero_recompute_and_reader(self, s):
        self.setup_clan(s)
        gdb.seen(s, 2, T(2026, 12, 1))
        changes = recompute_users(s, [0])
        s.commit()
        assert main_player_for(s, 0, 10) == 2
        assert main_player_for(s, 0, 11) == 3
        assert sorted(changes) == [(0, 10, None, 2), (0, 11, None, 3)]

    def test_choice_applies_in_every_clan_it_is_in(self, s):
        self.setup_clan(s)
        gdb.seen(s, 2, T(2026, 12, 1))
        assert set_choice(s, 0, 1) == "ok"
        s.commit()
        assert main_player_for(s, 0, 10) == 1
        assert main_player_for(s, 0, 11) == 3     # pick not in that clan

    def test_choice_refuses_others_and_hidden(self, s):
        self.setup_clan(s)
        gdb.user(s, 7, "700")
        gdb.player(s, 70, "Someone", 7)
        gdb.player(s, 4, "Hidden0", 0, hidden=1)
        assert set_choice(s, 0, 70) == "not_yours"
        assert set_choice(s, 0, 4) == "hidden"

    def test_user_hidden_hides_everything(self, s):
        self.setup_clan(s)
        from sqlalchemy import text

        s.execute(text("UPDATE users SET hidden = 1 WHERE user_id = 0"))
        recompute_users(s, [0])
        assert main_player_for(s, 0, 10) is None

    def test_leaving_clan_removes_main(self, s):
        self.setup_clan(s)
        recompute_users(s, [0])
        gdb.leave(s, 3, 11)
        changes = recompute_groups(s, [11])
        assert (0, 11, 3, None) in changes
        assert main_player_for(s, 0, 11) is None

    def test_none_ids(self, s):
        assert main_player_for(s, None, 10) is None
        assert recompute_users(s, [None]) == []
