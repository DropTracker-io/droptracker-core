"""The live "N signed up" count on the Discord sign-up post (suggestion #323)."""
import asyncio
import importlib.util
import os
import sys
import types
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "services", "event_signup_prompt.py")
_spec = importlib.util.spec_from_file_location("_event_signup_prompt_under_test", _PATH)
prompt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prompt)


@pytest.fixture(autouse=True)
def buttons(monkeypatch):
    """conftest stubs ``interactions``; the row only needs to hold its fields."""
    import interactions

    def button(disabled=False, **kw):
        return SimpleNamespace(disabled=disabled, **kw)

    monkeypatch.setattr(interactions, "Button", button, raising=False)
    monkeypatch.setattr(interactions, "ActionRow",
                        lambda *c: SimpleNamespace(components=c), raising=False)
    monkeypatch.setattr(interactions, "ButtonStyle",
                        SimpleNamespace(PRIMARY=1, SECONDARY=2), raising=False)


class FakeRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None):
        self.data[key] = value


class FakeMessage:
    def __init__(self, embeds=None, components=None):
        self.embeds, self.components, self.edits = embeds or [], components or [], []

    async def edit(self, components=None):
        self.edits.append(components)


class FakeSession:
    def __init__(self, rows):
        self.rows = rows

    def query(self, *_a):
        return self

    def filter(self, *_a):
        return self

    def all(self):
        return self.rows

    def rollback(self):
        pass

    def close(self):
        pass


def _event(**over):
    now = datetime.now()
    base = dict(id=7, group_id=1, name="E", formation_mode="signup_pool", description=None,
                starts_at=now + timedelta(days=2), ends_at=now + timedelta(days=9),
                status="draft", ended_at=None, allow_late_signups=False, ping_config=None)
    return SimpleNamespace(**{**base, **over})


@pytest.fixture
def world(monkeypatch):
    message = FakeMessage()
    state = SimpleNamespace(count=0, message=message, renders=[], redis=FakeRedis(), sent_to=[])

    async def fetch_message(message_id=None):
        return state.message

    async def fetch_channel(_bot, channel_id, **_k):
        state.sent_to.append(channel_id)
        return SimpleNamespace(fetch_message=fetch_message)

    def render(_s, _g, _type, _ctx, **kw):
        state.renders.append(kw)
        return kw["extra_rows"]

    def module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, mod)

    module("services.discord_relay", fetch_channel=fetch_channel)
    module("services.activity_launch", channel_supports_launch=lambda _c: True)
    module("services.event_message_layouts", render_event_components=render,
           notification_context=lambda _t, data, locale=None: data)
    module("services.event_notifications", event_ping_role_ids=lambda cfg, _k: cfg or [],
           ping_content=lambda ids: " ".join(f"<@&{i}>" for i in ids) or None)
    monkeypatch.setattr(prompt, "_redis_conn", lambda: state.redis)
    monkeypatch.setattr(prompt, "signup_count", lambda _s, _e: state.count)
    monkeypatch.setattr(prompt, "group_locale", lambda _s, _g: "en")
    state.row = SimpleNamespace(message_id="55", channel_id="9", group_id=None, closed_at=None)
    state.session = FakeSession([state.row])
    state.refresh = lambda ev=None: asyncio.run(
        prompt.refresh_signup_counts(None, state.session, ev or _event()))
    return state


def _labels(rows):
    return [b.label for b in rows[0].components]


def test_button_row_shows_the_count_only_once_someone_entered():
    assert _labels(prompt.signup_button_rows(7, 0)) == ["Sign up"]
    row = prompt.signup_button_rows(7, 1234)
    assert _labels(row) == ["Sign up", "1,234 signed up"]
    signup, count = row[0].components
    assert signup.custom_id == "evtsignup:7" and not signup.disabled
    # Not a sign-up control: the click handler matches the "evtsignup:" prefix.
    assert count.disabled and not count.custom_id.startswith("evtsignup:")


def test_edits_when_the_number_moves_and_only_then(world):
    prompt.remember_shown("55", 0, "<@&1>")
    assert world.refresh() == 0
    world.count = 3
    assert world.refresh() == 1
    assert _labels(world.message.edits[-1]) == ["Sign up", "3 signed up"]
    assert world.renders[-1]["ping_text"] == "<@&1>"  # the mention stays on the post
    assert world.refresh() == 0
    world.count = 2  # someone withdrew
    assert world.refresh() == 1
    assert _labels(world.message.edits[-1]) == ["Sign up", "2 signed up"]


def test_closed_signups_never_get_their_button_back(world):
    world.count = 3
    started = _event(starts_at=datetime.now() - timedelta(hours=1), status="active")
    assert world.refresh(started) == 0
    assert world.message.edits == []


def test_embed_fallback_posts_keep_their_embed(world):
    world.count = 2
    world.message.embeds = ["embed"]
    assert world.refresh() == 1
    assert world.renders == []
    assert _labels(world.message.edits[-1]) == ["Sign up", "2 signed up"]


def test_posts_made_before_this_keep_the_mention_they_opened_with(world):
    ev = _event(ping_config=[42])
    text = SimpleNamespace(to_dict=lambda: {"components": [{"content": "<@&42>"}]})
    world.count = 2
    world.message.components = [text]
    assert world.refresh(ev) == 1
    assert world.renders[-1]["ping_text"] == "<@&42>"


def test_a_post_that_never_pinged_does_not_gain_a_mention(world):
    world.count = 2
    assert world.refresh(_event(ping_config=[42])) == 1
    assert world.renders[-1]["ping_text"] is None


def test_a_missing_or_uneditable_post_is_not_retried_every_sweep(world):
    world.count = 2
    world.message = None
    assert world.refresh() == 0
    assert world.refresh() == 0
    assert len(world.sent_to) == 1

    async def refuse(components=None):
        raise RuntimeError("403")

    world.count = 3
    world.message = SimpleNamespace(embeds=[], components=[], edit=refuse)
    assert world.refresh() == 0
    assert world.refresh() == 0
    assert len(world.sent_to) == 2


def test_a_burst_of_signups_makes_one_pass(monkeypatch):
    passes = []

    async def refresh(_bot, _session, event):
        passes.append(event.id)

    import db.models as models

    monkeypatch.setattr(models, "Session", lambda: SimpleNamespace(
        get=lambda _m, eid: _event(id=eid), close=lambda: None))
    monkeypatch.setattr(prompt, "refresh_signup_counts", refresh)
    monkeypatch.setattr(prompt, "REFRESH_DELAY_SECONDS", 0.01)

    async def go():
        for _ in range(5):
            prompt.refresh_soon(None, 7)
        await asyncio.sleep(0.05)
        prompt.refresh_soon(None, 7)
        await asyncio.sleep(0.05)

    asyncio.run(go())
    assert passes == [7, 7]
