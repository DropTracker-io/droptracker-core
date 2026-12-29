"""Submit cards (suggestion #307): the bot's upkeep and the API's rules."""
import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from db.models import GroupConfiguration, GroupSubmitCard
from db.models.submit_card import MAX_SUBMIT_CARDS

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def panel(monkeypatch):
    pkg = sys.modules["services"]
    out = {}
    lib = MagicMock(Extension=object, listen=lambda *_a, **_k: (lambda f: f))
    for name in ("interactions", "interactions.api", "interactions.api.events"):
        monkeypatch.setitem(sys.modules, name, lib)
    for name in ("submit_panel_core", "activity_launch_core", "submit_panel_discord"):
        spec = importlib.util.spec_from_file_location(f"services.{name}", _ROOT / "services" / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, f"services.{name}", mod)
        monkeypatch.setattr(pkg, name, mod, raising=False)
        spec.loader.exec_module(mod)
        out[name] = mod
    mod = out["submit_panel_discord"]
    monkeypatch.setattr(mod, "group_locale", lambda s, g: "en")
    monkeypatch.setattr(mod, "build_panel_card", lambda card, loc="en": (card.title, loc))
    monkeypatch.setattr(mod, "_edit_payload", lambda card, loc: (card.title, loc))
    monkeypatch.setattr(mod, "AllowedMentions", MagicMock())
    return mod


@pytest.fixture
def s():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    GroupSubmitCard.__table__.create(engine)
    with engine.begin() as conn:  # the real model has a MySQL-only column type
        conn.execute(text("CREATE TABLE group_configurations (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                          "group_id INTEGER, config_key VARCHAR(60), config_value VARCHAR(255), "
                          "long_value TEXT, updated_at DATETIME)"))
    sess = Session(engine)
    yield sess
    sess.close()


class _Bot:
    """Channels holding messages; ``log`` is every call Discord would get."""

    def __init__(self, *channels):
        self.log, self.messages, self.next_id = [], {}, 100
        self.channels = {str(c) for c in channels}
        self.refuse = None           # a status every edit and delete answers with
        self.http = SimpleNamespace(edit_message=self._edit, delete_message=self._delete)

    def _message(self, channel_id, message_id):
        key = (str(channel_id), str(message_id))
        status = self.refuse or (None if key in self.messages else 404)
        if status:
            exc = RuntimeError(str(status))
            exc.status = status
            raise exc
        return key

    async def _edit(self, payload, channel_id, message_id):
        self.messages[self._message(channel_id, message_id)] = payload
        self.log.append(("edit", str(channel_id)))

    async def _delete(self, channel_id, message_id):
        del self.messages[self._message(channel_id, message_id)]
        self.log.append(("delete", str(channel_id)))

    async def fetch_channel(self, channel_id):
        if str(channel_id) not in self.channels:
            return None
        cid = str(channel_id)

        async def send(components, allowed_mentions):
            self.next_id += 1
            self.messages[(cid, str(self.next_id))] = components
            self.log.append(("post", cid))
            return SimpleNamespace(id=self.next_id)

        return SimpleNamespace(send=send)

    def take(self):
        out, self.log = self.log, []
        return out


def _pass(panel, bot, s):
    asyncio.run(panel.reconcile_all(bot, lambda: Session(s.get_bind())))
    s.expire_all()


def test_post_edit_move_and_remove(panel, s):
    bot = _Bot(1, 2)
    s.add_all([GroupSubmitCard(group_id=5, channel_id="1", title="SOTW"),
               GroupSubmitCard(group_id=5, channel_id="1", title="Bingo")])
    s.commit()
    _pass(panel, bot, s)
    assert bot.take() == [("post", "1"), ("post", "1")]   # two cards may share a channel
    _pass(panel, bot, s)
    assert bot.take() == []                                # steady state: no Discord calls

    first, second = s.query(GroupSubmitCard).order_by(GroupSubmitCard.id).all()
    first.title = "BOTW"
    second.channel_id = "2"
    s.commit()
    _pass(panel, bot, s)
    assert bot.take() == [("edit", "1"), ("delete", "1"), ("post", "2")]
    assert sorted(v[0] for v in bot.messages.values()) == ["BOTW", "Bingo"]

    first.deleted_at = first.created_at
    s.commit()
    _pass(panel, bot, s)
    assert bot.take() == [("delete", "1")]
    assert s.query(GroupSubmitCard).count() == 1


def test_a_message_deleted_by_hand_comes_back_when_the_card_changes(panel, s):
    bot = _Bot(1)
    s.add(GroupSubmitCard(group_id=5, channel_id="1"))
    s.commit()
    _pass(panel, bot, s)
    bot.messages.clear()
    s.query(GroupSubmitCard).one().title = "New"
    s.commit()
    bot.take()
    _pass(panel, bot, s)
    assert bot.take() == [("post", "1")]


def test_one_bad_channel_does_not_stop_the_rest(panel, s):
    bot = _Bot(2)
    s.add_all([GroupSubmitCard(group_id=5, channel_id="1"), GroupSubmitCard(group_id=6, channel_id="2")])
    s.commit()
    _pass(panel, bot, s)
    assert bot.take() == [("post", "2")]


def test_a_refused_edit_never_posts_a_second_card(panel, s):
    bot = _Bot(1)
    s.add(GroupSubmitCard(group_id=5, channel_id="1"))
    s.commit()
    _pass(panel, bot, s)
    bot.take()
    s.query(GroupSubmitCard).one().title = "New"
    s.commit()
    bot.refuse = 403
    _pass(panel, bot, s)
    assert bot.take() == [] and len(bot.messages) == 1


def test_a_refused_card_waits_unless_it_is_edited(panel, s, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(panel, "time", SimpleNamespace(monotonic=lambda: now[0]))
    bot, tries = _Bot(), []
    fetch = bot.fetch_channel

    async def counted(channel_id):
        tries.append(channel_id)
        return await fetch(channel_id)
    bot.fetch_channel = counted
    s.add(GroupSubmitCard(group_id=5, channel_id="1"))
    s.commit()
    for _ in range(3):
        _pass(panel, bot, s)
    assert len(tries) == 1
    s.query(GroupSubmitCard).one().title = "New"       # an edit tries at once
    s.commit()
    _pass(panel, bot, s)
    assert len(tries) == 2
    now[0] += panel.RETRY_SECONDS                      # the clan let the bot in
    bot.channels.add("1")
    _pass(panel, bot, s)
    assert bot.take() == [("post", "1")]


def _setting(s, gid, key, value):
    s.add(GroupConfiguration(group_id=gid, config_key=key, config_value=value))


def test_the_old_single_card_is_carried_over_in_place(panel, s):
    bot = _Bot(1)
    bot.messages[("1", "77")] = ("old", "en")
    _setting(s, 5, "submit_panel_channel", "1")
    _setting(s, 5, "submit_panel_message", "Pets go here")
    _setting(s, 5, "submit_panel_message_id", "1:77")
    _setting(s, 5, "submit_panel_variant", "mabc")
    s.commit()
    _pass(panel, bot, s)
    assert bot.take() == [("edit", "1")]                    # same message, not a second one
    card = s.query(GroupSubmitCard).one()
    assert (card.message, card.posted_message_id) == ("Pets go here", "77")
    assert s.query(GroupConfiguration).count() == 0


def test_the_channel_setting_adds_a_card_once_and_respects_the_limit(panel, s):
    s.add_all([GroupSubmitCard(group_id=5, channel_id="1")]
              + [GroupSubmitCard(group_id=6, channel_id=str(n)) for n in range(10, 10 + MAX_SUBMIT_CARDS)])
    _setting(s, 5, "submit_panel_channel", "1")     # already has one there
    _setting(s, 6, "submit_panel_channel", "99")    # at the limit
    _setting(s, 7, "submit_panel_channel", "3")
    s.commit()
    assert panel.import_settings(s) == 1
    assert s.query(GroupSubmitCard).filter_by(group_id=7).one().channel_id == "3"
    assert s.query(GroupSubmitCard).filter_by(group_id=5).count() == 1
    assert s.query(GroupSubmitCard).filter_by(group_id=6).count() == MAX_SUBMIT_CARDS
    assert panel.import_settings(s) == 0


def test_a_cleared_channel_takes_the_old_message_down(panel, s):
    bot = _Bot(1)
    bot.messages[("1", "77")] = ("old", "en")
    _setting(s, 5, "submit_panel_channel", "")
    _setting(s, 5, "submit_panel_message_id", "1:77")
    s.commit()
    _pass(panel, bot, s)
    assert bot.take() == [("delete", "1")] and s.query(GroupSubmitCard).count() == 0


# ── the API ──────────────────────────────────────────────────────────────────

from web_api.routes import submit_cards as api  # noqa: E402

CH = "123456789012345678"


def test_clean_fields():
    out = api.clean_fields({"channel_id": CH, "title": "  SOTW \n entries ", "message": " a\nb ",
                            "color": "#C8AA6E", "button_label": None}, creating=True)
    assert out == {"channel_id": CH, "title": "SOTW entries", "message": "a\nb",
                   "color": "#c8aa6e", "button_label": ""}
    assert api.clean_fields({"title": "x"}, creating=False) == {"title": "x"}


@pytest.mark.parametrize("body", [
    {}, {"channel_id": "nope"}, {"channel_id": CH, "title": "x" * 101}, {"channel_id": CH, "title": 5},
    {"channel_id": CH, "message": "x" * 1001}, {"channel_id": CH, "button_label": "x" * 81},
    {"channel_id": CH, "color": "red"}])
def test_clean_fields_refuses(body):
    with pytest.raises(Exception) as e:
        api.clean_fields(body, creating=True)
    assert getattr(e.value, "status", None) == 422


def _route(monkeypatch, s, method, path, body=None):
    import web_api

    monkeypatch.setattr(api, "current_user_id", lambda: 0)
    monkeypatch.setattr(api, "manageable_guild_ids", lambda uid: set())
    monkeypatch.setattr(api, "load_user", lambda *_a: None)
    monkeypatch.setattr(api, "assert_group_permission", lambda *_a, **_k: None)
    monkeypatch.setattr(api, "_check_channel", lambda *_a: None)
    monkeypatch.setattr(api, "_audit", lambda *_a: None)

    class _Ctx:
        def __enter__(self):
            real = s.query

            class _S:
                def __getattr__(self, name):
                    return getattr(s, name)

                def query(self, model):
                    if model is api.Group:
                        q = MagicMock()
                        q.filter.return_value.populate_existing.return_value.with_for_update \
                            .return_value.first.return_value = SimpleNamespace(group_id=5, guild_id="1")
                        return q
                    return real(model)
            return _S()

        def __exit__(self, *_a):
            return False
    monkeypatch.setattr(api, "db_session", _Ctx)

    async def _call():
        client = web_api.create_app().test_client()
        resp = await getattr(client, method)(f"/api/v1/groups/5/submit-cards{path}",
                                             **({"json": body} if body is not None else {}))
        return resp.status_code, await resp.get_json()
    return asyncio.new_event_loop().run_until_complete(_call())


@pytest.fixture
def threaded(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    GroupSubmitCard.__table__.create(engine)
    sess = Session(engine)
    yield sess
    sess.close()


def test_api_add_edit_delete_and_limit(threaded, monkeypatch):
    s = threaded
    for n in range(MAX_SUBMIT_CARDS):
        status, out = _route(monkeypatch, s, "post", "", {"channel_id": CH, "title": f"Card {n}"})
        assert status == 200
    assert len(out["cards"]) == out["limit"] == MAX_SUBMIT_CARDS == 10
    assert _route(monkeypatch, s, "post", "", {"channel_id": CH})[0] == 409

    first = out["cards"][0]["id"]
    status, out = _route(monkeypatch, s, "patch", f"/{first}", {"button_label": "Send it"})
    assert status == 200 and out["cards"][0]["button_label"] == "Send it"
    assert out["cards"][0]["title"] == "Card 0"

    status, out = _route(monkeypatch, s, "delete", f"/{first}")
    assert status == 200 and len(out["cards"]) == MAX_SUBMIT_CARDS - 1
    assert s.get(GroupSubmitCard, first).deleted_at is not None   # the bot still has to clean up
    assert _route(monkeypatch, s, "patch", f"/{first}", {"title": "x"})[0] == 404

    s.add(GroupSubmitCard(id=999, group_id=6, channel_id=CH))
    s.commit()
    assert _route(monkeypatch, s, "delete", "/999")[0] == 404     # another clan's card
