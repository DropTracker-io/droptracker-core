"""A stored collection log that keeps up between reads of the log (utils/clog_live)."""

import pytest

from utils import clog_live

WHIP = 4151  # Abyssal whip, a slot on the Abyssal Sire and Slayer pages


class FakeRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def delete(self, key):
        self.data.pop(key, None)

    def setex(self, key, ttl, value):
        self.data[key] = value.encode()


class FakeSession:
    """Applies the two upserts to a dict the way MySQL would."""

    def __init__(self, rows=None):
        self.rows = dict(rows or {})

    def begin_nested(self):
        class _Ctx:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *exc):
                return False

        return _Ctx()

    def execute(self, statement, params):
        key = (params["pid"], params["slot"])
        before = self.rows.get(key)
        if before is None:
            self.rows[key] = params["qty"]
            count = 1
        elif "quantity + VALUES" in str(statement):
            self.rows[key] = before + params["qty"]
            count = 2
        else:
            self.rows[key] = max(before, params["qty"])
            count = 2 if self.rows[key] != before else 0

        class _Result:
            rowcount = count

        return _Result()


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(clog_live, "_redis", lambda: fake)
    return fake


class TestSlotFor:
    def test_item_with_a_slot(self):
        assert clog_live.slot_for(WHIP) == WHIP

    def test_not_a_slot(self):
        assert clog_live.slot_for(995, "Coins") is None

    def test_stored_id_resolves_to_the_drawn_slot(self):
        # Enum 3721: Unsired is stored as 13273 and drawn (and synced) as 25624.
        assert clog_live.slot_for(13273) == 25624

    def test_name_stands_in_for_a_wrong_id(self):
        # The client resolves an unlock's id by name: Coal bag gives 764.
        assert clog_live.slot_for(764, "Coal bag") == 25627

    def test_a_name_many_slots_share_is_not_guessed(self):
        assert clog_live.slot_for(None, "Ancient page") is None

    def test_bad_input(self):
        assert clog_live.slot_for("abc") is None
        assert clog_live.slot_for() is None


class TestRecordDrop:
    def test_another_copy_adds_to_the_count(self, redis):
        session = FakeSession({(7, WHIP): 2})
        assert clog_live.record_drop(session, 7, WHIP, 1) == WHIP
        assert session.rows[(7, WHIP)] == 3

    def test_first_copy_fills_the_slot(self, redis):
        session = FakeSession()
        clog_live.record_drop(session, 7, WHIP, 1)
        assert session.rows[(7, WHIP)] == 1

    def test_item_without_a_slot_writes_nothing(self, redis):
        session = FakeSession()
        assert clog_live.record_drop(session, 7, 995, 5000) is None
        assert session.rows == {}

    def test_zero_quantity_writes_nothing(self, redis):
        session = FakeSession()
        assert clog_live.record_drop(session, 7, WHIP, 0) is None
        assert session.rows == {}

    def test_adds_without_redis(self, monkeypatch):
        def broken():
            raise RuntimeError("no redis")

        monkeypatch.setattr(clog_live, "_redis", broken)
        session = FakeSession({(7, WHIP): 2})
        clog_live.record_drop(session, 7, WHIP, 1)
        assert session.rows[(7, WHIP)] == 3

    def test_a_database_error_is_swallowed(self, redis):
        class Broken(FakeSession):
            def execute(self, statement, params):
                raise RuntimeError("lock wait timeout")

        assert clog_live.record_drop(Broken(), 7, WHIP, 1) is None


class TestOneNewItemCountsOnce:
    def test_unlock_then_drop(self, redis):
        session = FakeSession()
        clog_live.record_unlock(session, 7, WHIP, "Abyssal whip")
        clog_live.record_drop(session, 7, WHIP, 1)
        assert session.rows[(7, WHIP)] == 1

    def test_drop_then_unlock(self, redis):
        session = FakeSession()
        clog_live.record_drop(session, 7, WHIP, 1)
        clog_live.record_unlock(session, 7, WHIP, "Abyssal whip")
        assert session.rows[(7, WHIP)] == 1

    def test_the_next_copy_counts_after_either_order(self, redis):
        for first, second in (("unlock", "drop"), ("drop", "unlock")):
            redis.data.clear()
            session = FakeSession()
            for step in (first, second):
                if step == "unlock":
                    clog_live.record_unlock(session, 7, WHIP, "Abyssal whip")
                else:
                    clog_live.record_drop(session, 7, WHIP, 1)
            clog_live.record_drop(session, 7, WHIP, 1)
            assert session.rows[(7, WHIP)] == 2, (first, second)

    def test_a_stack_keeps_its_size_when_the_unlock_came_first(self, redis):
        session = FakeSession()
        clog_live.record_unlock(session, 7, WHIP, "Abyssal whip")
        clog_live.record_drop(session, 7, WHIP, 50)
        assert session.rows[(7, WHIP)] == 50

    def test_sync_reported_the_new_slot_first(self, redis):
        # The plugin's own "clog-item" sync wrote the row with 1.
        session = FakeSession({(7, WHIP): 1})
        clog_live.note_unlock(7, WHIP)
        clog_live.record_unlock(session, 7, WHIP, "Abyssal whip")
        clog_live.record_drop(session, 7, WHIP, 1)
        assert session.rows[(7, WHIP)] == 1

    def test_unlock_never_lowers_a_count(self, redis):
        session = FakeSession({(7, WHIP): 4})
        clog_live.record_unlock(session, 7, WHIP, "Abyssal whip")
        assert session.rows[(7, WHIP)] == 4

    def test_other_players_and_slots_are_separate(self, redis):
        session = FakeSession()
        clog_live.record_unlock(session, 7, WHIP, "Abyssal whip")
        clog_live.record_drop(session, 8, WHIP, 1)
        clog_live.record_drop(session, 8, WHIP, 1)
        assert session.rows[(8, WHIP)] == 2

    def test_unlock_that_cannot_be_placed_writes_nothing(self, redis):
        session = FakeSession()
        assert clog_live.record_unlock(session, 7, None, "Ancient page") is None
        assert session.rows == {} and redis.data == {}


class TestFreshRead:
    def test_the_sync_a_completed_read_triggers(self):
        assert clog_live.fresh_read({"source": "clog", "clog_complete": True})

    @pytest.mark.parametrize("snapshot", [
        {"source": "interval", "clog_complete": True},
        {"source": "login", "clog_complete": True},
        {"source": "clog-item", "clog_complete": True},
        {"source": "clog", "clog_complete": False},
        {"source": "clog"},
        {},
        None,
    ])
    def test_resent_or_partial_copies_are_not(self, snapshot):
        assert not clog_live.fresh_read(snapshot)


class TestSyncDoesNotUndoACount:
    """api/routes/state_sync._upsert_items: the client resends its last read."""

    class Session:
        def __init__(self):
            self.added, self.updated = [], []

        def add(self, row):
            self.added.append((row.item_id, row.quantity))

        def query(self, model):
            outer = self

            class _Query:
                def filter(self, *criteria):
                    self.item_id = criteria[1].right.value
                    return self

                def update(self, values):
                    outer.updated.append((self.item_id, values["quantity"]))

            return _Query()

    def _run(self, previous, incoming, **kwargs):
        from api.routes.state_sync import _upsert_items

        session = self.Session()
        _upsert_items(session, 7, previous, incoming, **kwargs)
        return session

    def test_a_resent_older_count_is_ignored(self):
        session = self._run({WHIP: 3}, {WHIP: 2})
        assert session.updated == [] and session.added == []

    def test_a_fresh_read_may_lower_it(self):
        session = self._run({WHIP: 3}, {WHIP: 2}, may_lower=True)
        assert session.updated == [(WHIP, 2)]

    def test_a_higher_count_always_lands(self):
        session = self._run({WHIP: 3}, {WHIP: 5})
        assert session.updated == [(WHIP, 5)]

    def test_a_new_slot_always_lands(self):
        session = self._run({}, {WHIP: 1})
        assert session.added == [(WHIP, 1)]
