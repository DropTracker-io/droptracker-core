"""services/event_pending_cards.py: an "awaiting review" card remembers where it
was posted, and a screenshot attached afterwards fills in its thumbnail.

Loaded from the file path (like test_event_notifications.py) so the conftest
``services`` stub package doesn't shadow it; the module's top level is stdlib.
"""
import asyncio
import importlib.util
import json
import os
import sys
import types

_MODULE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "services", "event_pending_cards.py",
)
_spec = importlib.util.spec_from_file_location("_event_pending_cards_under_test", _MODULE_PATH)
pc = importlib.util.module_from_spec(_spec)
sys.modules["_event_pending_cards_under_test"] = pc
_spec.loader.exec_module(pc)


class FakeRedis:
    def __init__(self):
        self.lists, self.ttl = {}, {}

    def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value.encode())

    def ltrim(self, key, start, end):
        items = self.lists.get(key, [])
        self.lists[key] = items[start:] if end == -1 else items[start:end + 1]

    def expire(self, key, seconds):
        self.ttl[key] = seconds

    def lrange(self, key, start, end):
        return list(self.lists.get(key, []))


def test_record_then_load_round_trips_one_card_per_destination():
    r = FakeRedis()
    data = {"completion_id": 7, "task_label": "[1] Clue Spider", "proof_url": None}
    assert pc.record_card(7, 111, 222, kind="components", data=data, locale="en",
                          ping_text=None, allow_launch=False, conn=r)
    assert pc.record_card(7, 333, 444, kind="embed", data=data, conn=r)
    cards = pc.load_cards(7, conn=r)
    assert [(c["channel_id"], c["message_id"], c["kind"]) for c in cards] == [
        ("111", "222", "components"), ("333", "444", "embed")]
    assert cards[0]["allow_launch"] is False
    assert cards[0]["data"]["task_label"] == "[1] Clue Spider"
    assert r.ttl[pc.card_key(7)] == pc.CARD_TTL_SECONDS


def test_record_refuses_missing_ids_and_caps_the_list():
    r = FakeRedis()
    assert not pc.record_card(None, 1, 2, kind="components", data={}, conn=r)
    assert not pc.record_card(5, None, 2, kind="components", data={}, conn=r)
    assert not pc.record_card(5, 1, None, kind="components", data={}, conn=r)
    for i in range(pc.MAX_CARDS_PER_COMPLETION + 3):
        pc.record_card(5, 1, i + 1, kind="components", data={}, conn=r)
    cards = pc.load_cards(5, conn=r)
    assert len(cards) == pc.MAX_CARDS_PER_COMPLETION
    assert cards[-1]["message_id"] == str(pc.MAX_CARDS_PER_COMPLETION + 3)


def test_load_skips_junk_entries():
    r = FakeRedis()
    r.lists[pc.card_key(9)] = [b"not json", json.dumps({"channel_id": "1"}).encode(),
                               json.dumps({"channel_id": "1", "message_id": "2"}).encode()]
    assert [c["message_id"] for c in pc.load_cards(9, conn=r)] == ["2"]


def test_card_data_with_proof_does_not_mutate_the_stored_dict():
    data = {"proof_url": None, "task_label": "x"}
    out = pc.card_data_with_proof(data, "https://video.droptracker.io/a.png")
    assert out["proof_url"] == "https://video.droptracker.io/a.png"
    assert data["proof_url"] is None


# --- refresh_cards ---------------------------------------------------------


class _Query:
    def __init__(self, row):
        self.row = row

    def filter(self, *a, **k):
        return self

    def first(self):
        return self.row


class FakeSession:
    def __init__(self, comp, event):
        self.comp, self.event = comp, event

    def query(self, model):
        name = getattr(model, "__name__", "")
        return _Query(self.comp if name == "EventCompletion" else self.event)


def _run_refresh(monkeypatch, comp, cards):
    r = FakeRedis()
    for c in cards:
        pc.record_card(comp.id, c[0], c[1], kind="components", data={"proof_url": None}, conn=r)
    edits = []

    async def fake_edit(bot, session, event, completion_id, card, proof_url):
        edits.append((card["message_id"], proof_url))
        if card["message_id"] == "boom":
            raise RuntimeError("discord down")
        return True

    monkeypatch.setattr(pc, "_edit_card", fake_edit)
    event = types.SimpleNamespace(id=235, group_id=227)
    n = asyncio.run(pc.refresh_cards(object(), FakeSession(comp, event), [comp.id], conn=r))
    return n, edits


def test_refresh_edits_every_card_of_a_pending_completion_with_proof(monkeypatch):
    comp = types.SimpleNamespace(id=721607, event_id=235, status="pending",
                                 proof_url="https://video.droptracker.io/p.png")
    n, edits = _run_refresh(monkeypatch, comp, [(1, 10), (2, "boom"), (3, 30)])
    assert n == 2  # one failed edit doesn't stop the others
    assert [e[0] for e in edits] == ["10", "boom", "30"]
    assert all(e[1] == comp.proof_url for e in edits)


def test_refresh_leaves_decided_or_proofless_cards_alone(monkeypatch):
    decided = types.SimpleNamespace(id=1, event_id=235, status="confirmed",
                                    proof_url="https://video.droptracker.io/p.png")
    assert _run_refresh(monkeypatch, decided, [(1, 10)]) == (0, [])
    proofless = types.SimpleNamespace(id=2, event_id=235, status="pending", proof_url=None)
    assert _run_refresh(monkeypatch, proofless, [(1, 10)]) == (0, [])


def test_refresh_without_recorded_cards_is_a_no_op():
    n = asyncio.run(pc.refresh_cards(object(), None, [42], conn=FakeRedis()))
    assert n == 0


# --- _edit_card ------------------------------------------------------------


class FakeMessage:
    def __init__(self):
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


class FakeChannel:
    def __init__(self, message):
        self.message = message

    async def fetch_message(self, message_id):
        return self.message


def test_edit_card_re_renders_the_layout_with_the_screenshot(monkeypatch):
    message = FakeMessage()
    rendered = {}

    async def fake_fetch_channel(bot, channel_id, feature="events", ref=None):
        return FakeChannel(message)

    def fake_context(message_type, data, locale=None):
        return dict(data)

    def fake_render(session, group_id, message_type, context, **kwargs):
        rendered.update(group_id=group_id, type=message_type, context=context, **kwargs)
        return ["components"]

    monkeypatch.setitem(sys.modules, "services.discord_relay",
                        types.SimpleNamespace(fetch_channel=fake_fetch_channel))
    monkeypatch.setitem(sys.modules, "services.event_message_layouts",
                        types.SimpleNamespace(notification_context=fake_context,
                                              render_event_components=fake_render))
    monkeypatch.setattr(pc, "review_button_rows", lambda cid, loc, gid: [("buttons", cid, loc)])

    card = {"channel_id": "1", "message_id": "2", "kind": "components", "locale": "de",
            "ping_text": "<@&9>", "allow_launch": False,
            "data": {"task_label": "[1] Clue Spider", "proof_url": None}}
    event = types.SimpleNamespace(id=235, group_id=227)
    ok = asyncio.run(pc._edit_card(object(), None, event, 721607, card,
                                   "https://video.droptracker.io/p.png"))
    assert ok
    assert message.edits == [{"components": ["components"]}]
    assert rendered["type"] == "event_pending"
    assert rendered["group_id"] == 227
    assert rendered["context"]["proof_url"] == "https://video.droptracker.io/p.png"
    assert rendered["ping_text"] == "<@&9>"
    assert rendered["allow_launch"] is False
    assert rendered["locale"] == "de"
    assert rendered["extra_rows"] == [("buttons", 721607, "de")]


def test_edit_card_skips_a_deleted_message(monkeypatch):
    class Gone:
        async def fetch_message(self, message_id):
            raise RuntimeError("Unknown Message")

    async def fake_fetch_channel(bot, channel_id, feature="events", ref=None):
        return Gone()

    monkeypatch.setitem(sys.modules, "services.discord_relay",
                        types.SimpleNamespace(fetch_channel=fake_fetch_channel))
    card = {"channel_id": "1", "message_id": "2", "kind": "components", "data": {}}
    event = types.SimpleNamespace(id=235, group_id=227)
    assert asyncio.run(pc._edit_card(object(), None, event, 1, card, "u")) is False
