"""Undoing a revoke (services/event_review.restore + the restore route).

A revoked event completion goes back to the status it had, with the note the
revoke overwrote, and is applied again through the engine like a confirmation.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def _load(name, *parts):
    spec = importlib.util.spec_from_file_location(name, _ROOT.joinpath(*parts))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _Q:
    def __init__(self, result):
        self.result = result

    def filter(self, *_a, **_k):
        return self

    def populate_existing(self):
        return self

    def with_for_update(self):
        return self

    def order_by(self, *_a):
        return self

    def first(self):
        return self.result[0] if isinstance(self.result, list) else self.result

    def all(self):
        return self.result if isinstance(self.result, list) else [self.result]


def _comp(**kw):
    base = dict(id=5, event_id=9, task_id=3, team_id=4, player_id=2,
                status="revoked", quantity=1, source_type="drop",
                matched_target="Sraracha", note="wrong team", acted_by_user_id=11,
                submission_guid="g1")
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def env(monkeypatch):
    import db.models
    import services

    state = SimpleNamespace(comp=_comp(), audit=None, siblings=[], advances=True,
                            calls=[], added=[])

    def _audit_row():
        return state.audit

    monkeypatch.setattr(db.models, "AuditLog",
                        type("AuditLog", (), {"__call__": None,
                                              "event_id": 0, "action": "", "target": "",
                                              "id": SimpleNamespace(desc=lambda: None),
                                              "__new__": lambda cls, **kw: ("audit", kw)}),
                        raising=False)
    engine = SimpleNamespace(
        _task_to_dict=lambda t: {"id": 3},
        _row_advances_progress=lambda s, task, team, row, **kw: state.advances,
        apply_completion=lambda s, c: state.calls.append(("apply", c.id, c.status)))
    receipt = SimpleNamespace(capture=lambda *a, **k: "before",
                              finish=lambda *a, **k: {"delta": 5})
    monkeypatch.setitem(sys.modules, "services.event_engine", engine)
    monkeypatch.setitem(sys.modules, "services.event_credit_receipt", receipt)
    monkeypatch.setattr(services, "event_engine", engine, raising=False)
    monkeypatch.setattr(services, "event_credit_receipt", receipt, raising=False)
    er = _load("_event_review_restore_under_test", "services", "event_review.py")

    first_completion_query = {"done": False}

    def query(model):
        name = getattr(model, "__name__", str(model))
        if name == "AuditLog":
            return _Q(_audit_row())
        if "Completion" in name:
            # First completion query loads the row itself; a later one loads
            # the kill's bonus siblings.
            if not first_completion_query["done"]:
                first_completion_query["done"] = True
                return _Q(state.comp)
            return _Q(state.siblings)
        return _Q(SimpleNamespace(id=3))  # EventTask

    state.session = SimpleNamespace(
        query=query,
        add=lambda row: state.added.append(row),
        commit=lambda: state.calls.append(("commit",)),
    )
    return er, state


ACTIVE = SimpleNamespace(id=9, group_id=7, status="active")


def _revoke_audit(before_status="confirmed", note="Sraracha drop", after=None):
    return SimpleNamespace(
        before=json.dumps({"status": before_status, "note": note}),
        after=json.dumps(after or {"status": "revoked"}))


def test_restore_puts_back_the_old_status_and_note_then_applies(env):
    er, st = env
    st.audit = _revoke_audit("confirmed", "Sraracha drop")
    out = er.restore(st.session, ACTIVE, 5, 42)
    assert out == {"status": "confirmed", "restored_with_kill": [],
                   "score_change": {"delta": 5}}
    assert st.comp.status == "confirmed" and st.comp.note == "Sraracha drop"
    assert st.comp.acted_by_user_id == 42
    assert st.calls == [("apply", 5, "confirmed"), ("commit",)]
    audit = st.added[0][1]
    assert audit["action"] == "event.completion.restore"
    assert audit["target"] == "web_event_completions.5"
    assert json.loads(audit["before"])["status"] == "revoked"
    assert json.loads(audit["after"])["status"] == "confirmed"


def test_auto_rows_go_back_to_auto(env):
    er, st = env
    st.audit = _revoke_audit("auto", None)
    er.restore(st.session, ACTIVE, 5, 42)
    assert st.comp.status == "auto" and st.comp.note is None


def test_without_an_audit_row_a_guess_by_source(env):
    er, st = env
    er.restore(st.session, ACTIVE, 5, 42)
    assert st.comp.status == "confirmed" and st.comp.note == "wrong team"
    assert er.restored_status(_comp(source_type="manual"), None) == "manual"
    assert er.restored_status(_comp(), {"status": "pending"}) == "confirmed"


@pytest.mark.parametrize("status", ["confirmed", "auto", "pending", "rejected"])
def test_only_revoked_rows(env, status):
    er, st = env
    st.comp.status = status
    with pytest.raises(er.ReviewError) as err:
        er.restore(st.session, ACTIVE, 5, 42)
    assert err.value.status == 409 and st.calls == []


def test_refused_after_the_event_ended(env):
    er, st = env
    with pytest.raises(er.ReviewError) as err:
        er.restore(st.session, SimpleNamespace(id=9, group_id=7, status="past"), 5, 42)
    assert err.value.status == 409 and st.comp.status == "revoked" and st.calls == []


def test_bonus_rows_are_not_restored_directly(env):
    er, st = env
    st.comp.source_type = "bonus"
    with pytest.raises(er.ReviewError) as err:
        er.restore(st.session, ACTIVE, 5, 42)
    assert err.value.status == 409 and st.calls == []


def test_refused_when_something_else_covers_it_now(env):
    er, st = env
    st.advances = False
    with pytest.raises(er.ReviewError) as err:
        er.restore(st.session, ACTIVE, 5, 42)
    assert err.value.title == "Already covered"
    assert st.comp.status == "revoked" and st.calls == []


def test_missing_row_is_404(env):
    er, st = env
    st.comp = None
    with pytest.raises(er.ReviewError) as err:
        er.restore(st.session, ACTIVE, 5, 42)
    assert err.value.status == 404


def test_kill_bonus_rows_come_back_with_their_old_status(env):
    er, st = env
    st.audit = _revoke_audit("auto", None, after={
        "status": "revoked", "revoked_with_kill": [6, 7],
        "revoked_with_kill_status": {"6": "auto", "7": "confirmed"}})
    six = _comp(id=6, note="bonus:party:1")
    seven = _comp(id=7, note="bonus:learner:2")
    st.siblings = [six, seven]
    out = er.restore(st.session, ACTIVE, 5, 42)
    assert six.status == "auto" and seven.status == "confirmed"
    assert out["restored_with_kill"] == [6, 7]
    assert st.calls == [("apply", 5, "auto"), ("apply", 6, "auto"),
                        ("apply", 7, "confirmed"), ("commit",)]
    assert json.loads(st.added[0][1]["after"])["restored_with_kill"] == [6, 7]


def test_route_is_registered():
    import importlib

    routes = importlib.import_module("web_api.routes.event_admin")
    assert callable(routes.restore_completion)
    assert "/completions/{completionId}/restore" in routes.__doc__
