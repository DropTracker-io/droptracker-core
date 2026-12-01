"""State rules for the dev-tracker inbox (services/dev_inbox.derive_state).

Loaded by file path: conftest stubs the ``services`` package, and the rules
module is deliberately import-free at module level so this works.
"""

from __future__ import annotations

import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

_spec = importlib.util.spec_from_file_location(
    "_dev_inbox_under_test",
    Path(__file__).resolve().parents[2] / "services" / "dev_inbox.py",
)
dev_inbox = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dev_inbox)

T0 = datetime(2026, 11, 1, 12, 0, 0)


def day(n: float) -> datetime:
    return T0 + timedelta(days=n)


def item(**kw):
    base = dict(
        kind="bug", resolution=None, resolved_at=None, fixed_at=None, fix_ref=None,
        acked_at=None, opened_at=T0, last_reporter_at=None, last_staff_at=None,
        source_open=True,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def task(status="planned", completed_at=None):
    return SimpleNamespace(status=status, completed_at=completed_at, updated_at=day(9))


def test_unanswered_report_awaits_a_reply():
    assert dev_inbox.derive_state(item()) == "awaiting_reply"


def test_reporter_speaking_last_awaits_a_reply():
    it = item(last_staff_at=day(1), last_reporter_at=day(2))
    assert dev_inbox.derive_state(it) == "awaiting_reply"


def test_answered_bug_with_nothing_on_record_needs_a_decision():
    it = item(last_reporter_at=day(1), last_staff_at=day(2))
    assert dev_inbox.derive_state(it) == "needs_decision"


def test_ack_settles_the_reporters_last_word():
    it = item(last_staff_at=day(1), last_reporter_at=day(2), acked_at=day(3))
    assert dev_inbox.derive_state(it) == "needs_decision"
    it.last_reporter_at = day(4)
    assert dev_inbox.derive_state(it) == "awaiting_reply"


def test_linked_open_task_is_in_progress_until_reporter_returns():
    it = item(last_staff_at=day(2))
    assert dev_inbox.derive_state(it, task()) == "in_progress"
    it.last_reporter_at = day(3)
    assert dev_inbox.derive_state(it, task()) == "awaiting_reply"


def test_done_task_without_followup_is_fixed_unannounced():
    it = item(last_staff_at=day(2))
    assert dev_inbox.derive_state(it, task("done", day(5))) == "fixed_unannounced"


def test_fix_then_reply_resolves():
    it = item(last_staff_at=day(6), fixed_at=day(5))
    assert dev_inbox.derive_state(it) == "resolved"


def test_reply_just_before_the_commit_counts_as_announcing_it():
    it = item(last_staff_at=day(5) - timedelta(hours=2), fixed_at=day(5))
    assert dev_inbox.derive_state(it) == "resolved"
    it.last_staff_at = day(4)
    assert dev_inbox.derive_state(it) == "fixed_unannounced"


def test_ack_after_fix_resolves_without_a_reply():
    it = item(fixed_at=day(5), acked_at=day(6))
    assert dev_inbox.derive_state(it) == "resolved"


def test_recorded_fix_wins_over_task_completion_time():
    it = item(fixed_at=day(3), last_staff_at=day(4))
    assert dev_inbox.effective_fixed_at(it, task("done", day(8))) == day(3)
    assert dev_inbox.derive_state(it, task("done", day(8))) == "resolved"


def test_verdict_resolves_until_the_reporter_comes_back():
    it = item(resolution="wontfix", resolved_at=day(3), last_reporter_at=day(2))
    assert dev_inbox.derive_state(it) == "resolved"
    it.last_reporter_at = day(4)
    assert dev_inbox.derive_state(it) == "awaiting_reply"


def test_ticket_states_follow_the_channel():
    it = item(kind="ticket", last_reporter_at=day(1), last_staff_at=day(2))
    assert dev_inbox.derive_state(it) == "waiting_on_reporter"
    it.source_open = False
    assert dev_inbox.derive_state(it) == "resolved"


def test_auto_closed_ticket_with_reporter_last_is_still_owed_a_reply():
    it = item(kind="ticket", last_staff_at=day(1), last_reporter_at=day(2), source_open=False)
    assert dev_inbox.derive_state(it) == "awaiting_reply"


def test_record_fix_keeps_earliest_time_and_collects_refs():
    it = item()
    dev_inbox.record_fix(it, "abc1234", day(5))
    dev_inbox.record_fix(it, "def5678", day(7))
    dev_inbox.record_fix(it, "abc1234", day(8))
    assert it.fixed_at == day(5)
    assert it.fix_ref == "abc1234, def5678"
