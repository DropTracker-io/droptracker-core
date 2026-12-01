"""Player claims on manual (custom) event tasks — ticket #551.

data/submissions/manual_event_task.py: the autocomplete/value helpers and the
guards in ``file_claim`` (the Discord shell in commands/submissions.py can't
be imported under the interactions stub)."""

from types import SimpleNamespace

import pytest

from data.submissions import manual_event_task as met
from db.models import Event, EventCompletion, EventProgress, EventTask


def _claim(**kw):
    base = dict(event_id=7, event_name="Winter Bingo (Hard)", task_id=42,
                task_label="Gain 2M XP in your rolled skill", team_id=3,
                team_name="Team Blue", player_id=11, player_name="Shin x")
    base.update(kw)
    return met.ClaimableTask(**base)


class TestChoiceValues:
    def test_value_round_trips(self):
        c = _claim()
        assert met.parse_choice(c.value) == (7, 42, 11)

    @pytest.mark.parametrize("raw", ["", "Gain 2M XP", "1:2", "a:b:c", "1:2:3:4"])
    def test_free_text_is_not_a_choice(self, raw):
        assert met.parse_choice(raw) is None

    def test_choice_name_fits_discord_limit(self):
        c = _claim(task_label="x" * 150, event_name="y" * 120)
        name = c.choice_name(True)
        assert len(name) <= 100
        assert "Shin x" in name

    def test_choice_name_shows_account_only_when_asked(self):
        c = _claim()
        assert "Shin x" not in c.choice_name(False)
        assert c.choice_name(False).startswith("Gain 2M XP")


class TestTypedMatching:
    tasks = [
        _claim(task_id=1, task_label="Gain 2M XP"),
        _claim(task_id=2, task_label="Gain 2M XP extra"),
        _claim(task_id=3, task_label="Fire cape"),
    ]

    def test_exact_label_wins_over_substring(self):
        assert [t.task_id for t in met.match_typed(self.tasks, "gain 2m xp")] == [1]

    def test_substring_can_be_ambiguous(self):
        assert [t.task_id for t in met.match_typed(self.tasks, "2m")] == [1, 2]

    def test_blank_matches_nothing(self):
        assert met.match_typed(self.tasks, "  ") == []

    def test_autocomplete_filter_searches_event_name_too(self):
        assert len(met.filter_for_query(self.tasks, "winter")) == 3
        assert [t.task_id for t in met.filter_for_query(self.tasks, "fire")] == [3]
        assert len(met.filter_for_query(self.tasks, "")) == 3


class _Q:
    def __init__(self, result):
        self.result = result

    def filter(self, *a, **k):
        return self

    def with_for_update(self):
        return self

    def first(self):
        return self.result


class _Session:
    """query(Model) → canned ``first()`` per model; records adds/commits."""

    def __init__(self, results):
        self.results = results
        self.added = []
        self.committed = False

    def query(self, what):
        key = getattr(what, "class_", what)  # EventCompletion.id → EventCompletion
        return _Q(self.results.get(key))

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        for o in self.added:
            o.id = 900

    def commit(self):
        self.committed = True

    def rollback(self):
        pass


def _results(over=None):
    res = {
        Event: SimpleNamespace(id=7, status="active"),
        EventTask: SimpleNamespace(id=42, type="custom", label="Gain 2M XP"),
        EventProgress: None,
        EventCompletion: None,
    }
    res.update(over or {})
    return res


class TestFileClaimGuards:
    def test_requires_screenshot(self):
        with pytest.raises(met.ClaimError):
            met.file_claim(_Session(_results()), _claim(), proof_url="")

    def test_ended_event_refused(self):
        s = _Session(_results({Event: SimpleNamespace(id=7, status="past")}))
        with pytest.raises(met.ClaimError, match="isn't running"):
            met.file_claim(s, _claim(), proof_url="https://x/p.png")
        assert not s.added

    def test_auto_tracked_task_refused(self):
        s = _Session(_results({EventTask: SimpleNamespace(id=42, type="item_collection", label="x")}))
        with pytest.raises(met.ClaimError, match="tracks itself"):
            met.file_claim(s, _claim(), proof_url="https://x/p.png")

    def test_completed_task_refused(self):
        s = _Session(_results({EventProgress: SimpleNamespace(completed=True)}))
        with pytest.raises(met.ClaimError, match="already completed"):
            met.file_claim(s, _claim(), proof_url="https://x/p.png")
        assert not s.added

    def test_second_pending_claim_refused(self):
        s = _Session(_results({EventCompletion: SimpleNamespace(id=5)}))
        with pytest.raises(met.ClaimError, match="already have a submission"):
            met.file_claim(s, _claim(), proof_url="https://x/p.png")
        assert not s.added

    def test_writes_pending_claim_row(self):
        s = _Session(_results())
        cid = met.file_claim(s, _claim(), proof_url="https://x/p.png",
                             quantity=0, note="  rolled Agility  ")
        assert cid == 900 and s.committed
        row = s.added[0]
        assert row.status == "pending"
        assert row.source_type == met.CLAIM_SOURCE_TYPE == "claim"
        assert row.quantity == 1  # clamped
        assert row.note == "rolled Agility"
        assert row.proof_url == "https://x/p.png"
        assert (row.task_id, row.team_id, row.player_id) == (42, 3, 11)
        assert row.submission_guid.startswith("claim:42:3:11:")
        assert len(row.submission_guid) <= 64
