"""Buy-ins in the clan bank (suggestion #312): the planning half."""
import importlib.util
import os
from types import SimpleNamespace

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bank = _load("_event_bank_ut", "services/event_bank.py")
rules = _load("_group_bank_ev_ut", "services/group_bank.py")
prizes = _load("_event_prizes_bank_ut", "services/event_prizes.py")
M = 1_000_000
ANN, BOB = ("p", 1), ("p", 2)


def _plan(**kw):
    out = {"release": [], "update": [], "link": [], "create": []}
    out.update(kw)
    return out


def test_each_paid_buyin_gets_one_row():
    paid = [(10, 5 * M, ANN), (11, 5 * M, BOB), (12, 0, BOB)]
    assert bank.plan_sync(paid, [], []) == _plan(create=[10, 11])
    linked = [(100, 10, 5 * M, ANN, False), (101, 11, 5 * M, BOB, False)]
    assert bank.plan_sync(paid, linked, []) == _plan()


def test_unticking_and_turning_off_let_the_rows_go():
    linked = [(100, 10, 5 * M, ANN, False), (101, 11, 5 * M, BOB, True)]
    assert bank.plan_sync([(10, 5 * M, ANN)], linked, []) == _plan(release=[101])
    assert bank.plan_sync([], linked, []) == _plan(release=[100, 101])


def test_a_matching_coffer_deposit_is_used_once():
    deposits = [(200, 5 * M, ANN), (201, 4 * M, BOB), (202, 5 * M, None)]
    paid = [(10, 5 * M, ANN), (11, 5 * M, ANN), (12, 5 * M, BOB)]
    assert bank.plan_sync(paid, [], deposits) == _plan(link=[(200, 10)], create=[11, 12])


def test_a_changed_amount():
    # Our own row follows it; a real deposit keeps its amount and is let go.
    assert bank.plan_sync([(10, 7 * M, ANN)], [(100, 10, 5 * M, ANN, False)], []) == _plan(
        update=[(100, 7 * M)])
    assert bank.plan_sync([(10, 7 * M, ANN)], [(100, 10, 5 * M, ANN, True)], []) == _plan(
        release=[100], create=[10])


def test_names_match_like_the_game():
    assert bank.who(None, "Iron_Bob") == bank.who(None, "iron bob")
    assert bank.who(3, "x") == ("p", 3) and bank.who(None, " ") is None


def test_which_events_have_a_bank():
    ev = lambda **k: SimpleNamespace(**{"group_id": 1, "mode": "standard", **k})
    assert bank.bank_countable(ev())
    assert not bank.bank_countable(ev(group_id=None))
    assert not bank.bank_countable(ev(mode="clan_vs_clan"))


def test_prizes_are_one_line_per_person():
    plan = {"winners": [
        {"members": [{"player_id": 1, "player_name": "Ann", "amount": 3, "eligible": True},
                     {"player_id": 2, "player_name": "Bob", "amount": 0, "eligible": False}]},
        {"members": [{"player_id": 1, "player_name": "Ann", "amount": 2, "eligible": True}]}]}
    assert bank.prize_rows(plan) == [(1, "Ann", 5)]


def test_the_balance_over_a_whole_event():
    # 100M in the bank, 20M moved to the pot, 30M of buy-ins, 50M paid out.
    t = rules.totals_from_kind_sums([("donation", 100 * M, 1), ("event_transfer", -20 * M, 1),
                                     ("event_buyin", 30 * M, 6)])
    assert (t["balance"], t["donated"], t["buyins"]) == (110 * M, 100 * M, 30 * M)
    after = rules.totals_from_kind_sums([
        ("donation", 100 * M, 1), ("event_transfer", 0, 2),
        ("event_buyin", 30 * M, 6), ("payout", -50 * M, 1)])
    assert after["balance"] == 80 * M and after["donation_count"] == 1


def test_off_unless_asked_for():
    assert prizes.effective_prize_config(None)["count_in_bank"] is False
    assert prizes.normalize_prize_input({"count_in_bank": True}) == {"count_in_bank": True}
    assert prizes.normalize_prize_input({"count_in_bank": 1}) is None
