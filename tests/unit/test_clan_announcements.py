"""Group announcements sent in game, and the Discord embed options.

A clan admin's announcement can also land in every member's plugin inbox as a
``clan_announcement`` envelope, which plugins 6.1.12+ render from its
``display`` block (a chat line plus a pop-up). These tests pin the envelope the
plugin reads, who receives it, and the route's validation of the new fields.
"""
import contextlib
import importlib.util
import json
import os
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(module_name, *path_parts):
    spec = importlib.util.spec_from_file_location(module_name, os.path.join(_ROOT, *path_parts))
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


pn = _load("_plugin_notifications_clan_ann_ut", "services", "plugin_notifications.py")
display = _load("_plugin_display_clan_ann_ut", "services", "plugin_display.py")
audience = _load("_announcement_audience_ut", "services", "announcement_audience.py")
style = _load("_announcement_style_ut", "services", "announcement_style.py")

import web_api.routes.announcements as ann_routes  # noqa: E402


class _Pipe:
    def __init__(self, log):
        self.log = log

    def rpush(self, key, value):
        self.log.append(("rpush", key, value))

    def ltrim(self, key, start, end):
        self.log.append(("ltrim", key, start, end))

    def expire(self, key, ttl):
        self.log.append(("expire", key, ttl))

    def publish(self, channel, message):
        self.log.append(("publish", channel, message))

    def execute(self):
        return []


class _Redis:
    def __init__(self):
        self.log = []
        self.pipelines = 0

    def pipeline(self, transaction=True):
        self.pipelines += 1
        return _Pipe(self.log)


@pytest.fixture(autouse=True)
def _real_display(monkeypatch):
    # The conftest stubs the services package; the envelope builder lazy-
    # imports plugin_display for its sanitizer.
    monkeypatch.setitem(sys.modules, "services.plugin_display", display)
    monkeypatch.setitem(sys.modules, "services.announcement_audience", audience)
    monkeypatch.setitem(sys.modules, "services.announcement_style", style)


class TestEnvelope:
    def test_display_is_what_the_plugin_renders(self):
        env = pn.clan_announcement_envelope(
            41, 306, "AstralStar", "Bingo starts Friday", "Sign up on the site!", now=1000)
        assert env["type"] == "clan_announcement"
        assert env["priority"] == "high"  # past "important pop-ups only"
        assert "event" not in env  # event-less: a plain [DropTracker] chat line
        d = env["display"]
        assert d["v"] == 1
        assert d["title"] == "Bingo starts Friday"
        assert d["text"] == "AstralStar: Sign up on the site!"
        assert d["toast"] is True
        # The pop-up: caption over the title, the message as the detail line.
        assert d["card"] == {"kind": "STARTED", "caption": "AstralStar announcement",
                             "headline": "Bingo starts Friday", "detail": "Sign up on the site!"}

    def test_typographic_punctuation_folded_for_the_game_font(self):
        env = pn.clan_announcement_envelope(
            1, 306, "Clan", "\u201cBingo\u201d", "Open \u2014 don\u2019t miss it\u2026")
        assert env["display"]["text"] == "Clan: Open - don't miss it..."
        assert env["display"]["title"] == '"Bingo"'

    def test_each_announcement_has_its_own_popup_key(self):
        # The plugin keys pop-up dedupe on event|task|type; without a task
        # label two announcements 10s apart would collapse into one.
        a = pn.clan_announcement_envelope(1, 306, "A", "t", "m")
        b = pn.clan_announcement_envelope(2, 306, "A", "t", "m")
        assert a["data"]["task_label"] != b["data"]["task_label"]
        assert "task_id" not in a["data"]  # task_id would hit the hidden-task filter

    def test_markup_is_stripped_and_text_capped(self):
        env = pn.clan_announcement_envelope(
            1, 306, "<col=ff0000>Clan</col>", "<img=1>Hi", "x" * 500)
        d = env["display"]
        assert d["title"] == "Hi"
        assert d["text"].startswith("Clan: ")
        # Within the plugin's own 240-character text cap.
        assert len(d["text"]) <= 240

    def test_message_falls_back_to_title(self):
        env = pn.clan_announcement_envelope(1, 306, "Clan", "Title only", None)
        assert env["display"]["text"] == "Clan: Title only"

    def test_missing_group_name(self):
        env = pn.clan_announcement_envelope(1, 306, None, "T", "m")
        assert env["display"]["text"] == "Your clan: m"

    def test_channel_defaults_to_a_game_line(self):
        env = pn.clan_announcement_envelope(1, 306, "Clan", "T", "m")
        assert env["display"]["chat"]["channel"] == "game"
        assert "expires_at" not in env

    def test_clan_channel_and_end_time_ride_the_envelope(self):
        import datetime as dt
        until = dt.datetime(2026, 11, 13, 20, 0)
        env = pn.clan_announcement_envelope(1, 306, "Clan", "T", "m", until=until, channel="clan")
        assert env["display"]["chat"]["channel"] == "clan"
        assert env["expires_at"] == 1794600000
        assert pn.expired(env, now=1794600000) is True
        assert pn.expired(env, now=1794599999) is False


    def test_chat_only_has_no_popup(self):
        env = pn.clan_announcement_envelope(1, 306, "Clan", "T", "m", popup=False)
        # Exactly false: the plugin pops up on anything else, missing included.
        assert env["display"]["toast"] is False
        assert env["display"]["card"] is None
        assert env["display"]["text"] == "Clan: m"


class TestCardStyle:
    """Suggestion #319: a colour and an item icon for the pop-up card."""

    def _display(self, **kw):
        return pn.clan_announcement_envelope(1, 306, "Clan", "T", "m", now=1000, **kw)["display"]

    def test_nothing_chosen_is_byte_for_byte_what_was_always_sent(self):
        env = pn.clan_announcement_envelope(1, 306, "Clan", "T", "m", now=1000)
        assert json.dumps(env["display"]) == (
            '{"v": 1, "title": "T", "text": "Clan: m", "chat": {"tag": "ANNOUNCEMENT", '
            '"tone": "info", "emphasis": null, "channel": "game"}, "toast": true, '
            '"icon_item_id": null, "card": {"kind": "STARTED", "caption": "Clan announcement", '
            '"headline": "T", "detail": "m"}}')
        # Picking today's blue by name changes nothing either.
        assert self._display(color="#3D9BE9") == env["display"]

    def test_a_standard_colour_is_a_kind_every_plugin_knows(self):
        card = self._display(color="#5fc86a")["card"]
        assert card["kind"] == "COMPLETE"
        assert "accent" not in card

    # The same examples as apps/web/test/announcement-style.test.ts.
    @pytest.mark.parametrize("color, accent, kind", [
        ("#FF0000", "#ff0000", "BLACKOUT"),
        ("#ff69b4", "#ff69b4", "BLACKOUT"),
        ("#ffffff", "#ffffff", "ENDED"),
        ("#000000", "#808080", "PROGRESS"),
        ("#00008b", "#8080c5", "LEAD"),
        ("#006400", "#4d934d", "COMPLETE"),
    ])
    def test_a_custom_colour_is_readable_with_a_fallback_kind(self, color, accent, kind):
        assert style.card_colors(color) == {"kind": kind, "accent": accent}
        card = self._display(color=color)["card"]
        assert (card["kind"], card["accent"]) == (kind, accent)

    def test_the_standard_colours_need_no_lightening(self):
        for color in style.KIND_COLORS.values():
            assert style.readable(color) == color

    def test_icon_rides_the_display(self):
        assert self._display(icon_item_id=1050)["icon_item_id"] == 1050

    def test_no_card_no_icon(self):
        d = self._display(popup=False, color="#ff0000", icon_item_id=1050)
        assert d == self._display(popup=False)


class TestPush:
    @pytest.fixture
    def wired(self, monkeypatch):
        fake = _Redis()
        monkeypatch.setattr(pn, "_redis", lambda: fake)
        monkeypatch.setattr(pn, "group_member_player_ids", lambda s, gid: {1, 2, 3})
        monkeypatch.setattr(pn, "_players_with_type_disabled", lambda s, t, ids: {2})
        return fake

    def _push(self, group_id=306, **kw):
        return pn.push_clan_announcement(
            object(), announcement_id=9, group_id=group_id, group_name="AstralStar",
            title="T", message="m", **kw)

    def test_every_member_but_the_opted_out(self, wired):
        assert self._push() == 2
        pushed = {op[1] for op in wired.log if op[0] == "rpush"}
        assert pushed == {"plugin:notify:1", "plugin:notify:3"}
        woken = {op[2] for op in wired.log if op[0] == "publish"}
        assert woken == {"1", "3"}

    def test_one_round_trip_for_the_clan(self, wired):
        self._push()
        assert wired.pipelines == 1

    def test_inbox_cap_and_ttl_kept(self, wired):
        self._push()
        assert ("ltrim", "plugin:notify:1", -pn.INBOX_CAP, -1) in wired.log
        assert ("expire", "plugin:notify:1", pn.INBOX_TTL_SECONDS) in wired.log

    def test_envelope_on_the_wire(self, wired):
        self._push()
        raw = next(op[2] for op in wired.log if op[0] == "rpush")
        env = json.loads(raw)
        assert env["type"] == "clan_announcement"
        assert env["data"]["announcement_id"] == 9

    def test_global_group_goes_to_every_player(self, wired):
        assert self._push(group_id=pn.GLOBAL_GROUP_ID, popup=False) == 2
        raw = next(op[2] for op in wired.log if op[0] == "rpush")
        assert json.loads(raw)["display"]["toast"] is False

    def test_card_style_reaches_the_wire(self, wired):
        self._push(color="#ff0000", icon_item_id=1050)
        d = json.loads(next(op[2] for op in wired.log if op[0] == "rpush"))["display"]
        assert d["icon_item_id"] == 1050
        assert d["card"]["accent"] == "#ff0000"

    def test_audience_narrows_the_send(self, wired, monkeypatch):
        monkeypatch.setattr(audience, "_leader_player_ids", lambda s, gid, c: {2, 3, 99})
        # 2 opted out, 99 is not a member.
        assert self._push(audience={"leaders": "leaders"}) == 1
        assert {op[1] for op in wired.log if op[0] == "rpush"} == {"plugin:notify:3"}

    def test_a_broken_filter_sends_to_no_one(self, wired, monkeypatch):
        def boom(*a):
            raise RuntimeError("db down")

        monkeypatch.setattr(audience, "_leader_player_ids", boom)
        with pytest.raises(RuntimeError):
            self._push(audience={"leaders": "owner"})
        assert wired.log == []

    def test_redis_failure_is_swallowed(self, monkeypatch):
        def boom():
            raise RuntimeError("down")

        monkeypatch.setattr(pn, "_redis", boom)
        monkeypatch.setattr(pn, "group_member_player_ids", lambda s, gid: {1})
        monkeypatch.setattr(pn, "_players_with_type_disabled", lambda s, t, ids: set())
        assert self._push() == 0

    def test_pref_is_listed_for_players(self):
        assert "clan_announcement" in pn.PLAYER_PREF_TYPES
        # Not an event type: it never goes through event fan-out.
        assert "clan_announcement" not in pn.WEB_PREF_TYPES
        assert "clan_announcement" not in pn.AUDIENCE_FOR_TYPE


class _Abort(Exception):
    pass


@pytest.fixture
def aborts(monkeypatch):
    def _abort(status, title, detail=None):
        raise _Abort(status, title)

    monkeypatch.setattr(ann_routes, "abort_problem", _abort)
    monkeypatch.setitem(sys.modules, "services.plugin_notifications", pn)


class TestInGameValidation:
    def test_off_by_default(self, aborts):
        assert ann_routes._validate_in_game({}, "Title") == (False, None)

    def test_defaults_to_title(self, aborts):
        assert ann_routes._validate_in_game({"send_in_game": True}, "Title") == (True, "Title")

    def test_one_line(self, aborts):
        _, msg = ann_routes._validate_in_game(
            {"send_in_game": True, "in_game_message": "  two\nlines  "}, "T")
        assert msg == "two lines"

    def test_too_long(self, aborts):
        with pytest.raises(_Abort):
            ann_routes._validate_in_game(
                {"send_in_game": True, "in_game_message": "x" * 201}, "T")


class TestInGameChannel:
    def test_defaults_to_game(self, aborts):
        assert ann_routes._validate_in_game_channel({}) == "game"

    def test_clan_is_allowed(self, aborts):
        assert ann_routes._validate_in_game_channel({"in_game_channel": "Clan"}) == "clan"

    def test_anything_else_is_refused(self, aborts):
        with pytest.raises(_Abort):
            ann_routes._validate_in_game_channel({"in_game_channel": "yell"})


class TestInGamePopup:
    def test_clans_pop_up_and_the_global_group_does_not(self, aborts):
        assert ann_routes._validate_in_game_popup({}, 306) is True
        assert ann_routes._validate_in_game_popup({}, 2) is False

    def test_either_can_choose(self, aborts):
        assert ann_routes._validate_in_game_popup({"in_game_popup": False}, 306) is False
        assert ann_routes._validate_in_game_popup({"in_game_popup": True}, 2) is True

    def test_not_a_boolean_is_refused(self, aborts):
        with pytest.raises(_Abort):
            ann_routes._validate_in_game_popup({"in_game_popup": "false"}, 306)


class TestInGameCardStyle:
    @pytest.fixture
    def item(self, monkeypatch):
        """Answers the item lookup with whatever the test puts in the list."""
        found = [(1050,)]

        class _Session:
            def query(self, *a):
                return self

            def filter(self, *a):
                return self

            def first(self):
                return found[0] if found else None

        @contextlib.contextmanager
        def _db():
            yield _Session()

        monkeypatch.setattr(ann_routes, "db_session", _db)
        return found

    def test_unset(self, aborts):
        assert ann_routes._validate_in_game_color({}) is None
        assert ann_routes._validate_in_game_color({"in_game_color": ""}) is None
        assert ann_routes._validate_in_game_icon({}) is None

    def test_accepted(self, aborts, item):
        assert ann_routes._validate_in_game_color({"in_game_color": "#ff0000"}) == "#ff0000"
        assert ann_routes._validate_in_game_icon({"in_game_icon_item_id": 1050}) == 1050

    @pytest.mark.parametrize("color", [
        "red", "#fff", "#ff00000", "#ff0000\n", "ff0000", "#gg0000", 5, ["#ff0000"],
        "https://example.com/x.png"])
    def test_colour_must_be_a_strict_hex(self, aborts, color):
        with pytest.raises(_Abort) as e:
            ann_routes._validate_in_game_color({"in_game_color": color})
        assert e.value.args[0] == 422

    @pytest.mark.parametrize("icon", [
        0, -1, True, "1050", 1.5, 62900, "https://example.com/x.png", "../x.png", {}])
    def test_icon_must_be_a_game_item_id(self, aborts, item, icon):
        with pytest.raises(_Abort) as e:
            ann_routes._validate_in_game_icon({"in_game_icon_item_id": icon})
        assert e.value.args[0] == 422

    def test_unknown_item_is_refused(self, aborts, item):
        item.clear()
        with pytest.raises(_Abort):
            ann_routes._validate_in_game_icon({"in_game_icon_item_id": 1051})


class TestGlobalGroupIsStaffOnly:
    def test_refused_for_a_group_admin(self, monkeypatch, aborts):
        def deny(user):
            raise _Abort(403, "Forbidden")

        monkeypatch.setattr(ann_routes, "assert_superadmin", deny)
        with pytest.raises(_Abort):
            ann_routes._assert_may_message_in_game(object(), 2)
        ann_routes._assert_may_message_in_game(object(), 306)


class TestAudience:
    def test_nothing_set_is_everyone(self, aborts):
        assert ann_routes._validate_in_game_audience({}, 306) == {}
        assert audience.normalize_audience(
            {"leaders": None, "version_below": " ", "discord": ""}) == {}

    def test_versions_are_canonical(self):
        assert audience.normalize_audience({"version_below": "v6.1"}) == {"version_below": "6.1.0"}

    @pytest.mark.parametrize("raw", [
        [], "x", {"leaders": "admins"}, {"version_below": "latest"},
        {"tier": "gold"}, {"clan": "in_clan"},
        {"version_at_least": "6.1.56", "version_below": "6.1.56"},
    ])
    def test_refused(self, raw):
        with pytest.raises(audience.AudienceError):
            audience.normalize_audience(raw)

    def test_route_turns_it_into_a_422(self, aborts):
        with pytest.raises(_Abort) as e:
            ann_routes._validate_in_game_audience({"in_game_audience": {"leaders": "x"}}, 306)
        assert e.value.args[0] == 422

    def test_latest_version_is_the_last_one_seen(self):
        rows = [(1, "6.1.9", 10), (1, "6.1.56", 20), (2, "6.1.56", 10), (2, "6.1.30", 20),
                (3, "junk", 20), (4, "6.1.9", 5), (4, "6.1.10", 5)]
        assert audience.latest_versions(rows) == {1: (6, 1, 56), 2: (6, 1, 30), 4: (6, 1, 10)}

    def test_filters_combine(self, monkeypatch):
        monkeypatch.setattr(audience, "_leader_player_ids", lambda s, g, c: {1, 2, 3, 4})
        monkeypatch.setattr(audience, "_linked_player_ids", lambda s, g: {4})
        monkeypatch.setattr(audience, "_clan_player_ids", lambda s: {1, 2, 3, 4})
        monkeypatch.setattr(audience, "_version_rows", lambda s, g: [
            (1, "6.1.9", 1), (2, "6.1.56", 1), (4, "6.1.9", 1), (5, "6.1.9", 1)])
        members = {1, 2, 3, 4, 5}
        got = audience.filter_members(None, 2, members, {
            "leaders": "leaders", "discord": "not_linked", "clan": "in_clan",
            "version_below": "6.1.56"})
        # 2 is up to date, 3 has no known version, 4 is linked, 5 leads nothing.
        assert got == ({1}, 1)
        assert members == {1, 2, 3, 4, 5}

    def test_at_least_includes_the_version(self):
        assert audience.version_matches((6, 1, 56), {"version_at_least": "6.1.56"})
        assert not audience.version_matches((6, 1, 56), {"version_below": "6.1.56"})
        assert not audience.version_matches(None, {"version_below": "6.1.56"})


class TestInGameUntil:
    def test_unset_is_none(self, aborts):
        assert ann_routes._validate_in_game_until({}) is None

    def test_past_is_refused(self, aborts):
        with pytest.raises(_Abort):
            ann_routes._validate_in_game_until({"in_game_until": "2020-01-01T00:00:00Z"})

    def test_future_zulu_parses_to_naive_utc(self, aborts):
        import datetime as dt
        soon = (dt.datetime.utcnow() + dt.timedelta(days=1)).replace(hour=20, minute=0, second=0, microsecond=0)
        got = ann_routes._validate_in_game_until({"in_game_until": soon.strftime("%Y-%m-%dT%H:%M:%SZ")})
        assert got.tzinfo is None and got == soon

    def test_too_far_ahead_is_refused(self, aborts):
        with pytest.raises(_Abort):
            ann_routes._validate_in_game_until({"in_game_until": "2099-01-01T20:00:00Z"})


class TestEmbedStyle:
    def test_defaults(self, aborts):
        style = ann_routes._validate_embed_style({})
        assert style["color"] == 0xC8AA6E
        assert style["url"] is None and style["thumbnail"] is None
        assert style["footer"] is None and style["timestamp"] is False

    def test_bad_colour(self, aborts):
        with pytest.raises(_Abort):
            ann_routes._validate_embed_style({"embed_color": "red"})

    def test_non_http_link(self, aborts):
        with pytest.raises(_Abort):
            ann_routes._validate_embed_style({"embed_url": "javascript:alert(1)"})

    def test_full_embed(self, aborts):
        from datetime import datetime

        style = ann_routes._validate_embed_style({
            "embed_color": "#ff0000", "embed_url": "https://example.com/x",
            "embed_thumbnail_url": "https://example.com/t.png",
            "embed_footer": "AstralStar staff", "embed_timestamp": True,
        })
        embed = ann_routes._discord_embed(
            "T", "body", "https://example.com/i.png", style, datetime(2026, 11, 12, 10, 0))
        assert embed["color"] == 0xFF0000
        assert embed["url"] == "https://example.com/x"
        assert embed["image"] == {"url": "https://example.com/i.png"}
        assert embed["thumbnail"] == {"url": "https://example.com/t.png"}
        assert embed["footer"] == {"text": "AstralStar staff"}
        assert embed["timestamp"].startswith("2026-11-12T10:00:00")

    def test_minimal_embed_unchanged(self, aborts):
        from datetime import datetime

        embed = ann_routes._discord_embed(
            "T", "b" * 5000, None, ann_routes._validate_embed_style({}), datetime.now())
        assert embed == {"title": "T", "description": "b" * 4000, "color": 0xC8AA6E}


class TestDiscordNeedsAChannel:
    """Asking for Discord with no announcements channel is refused before
    anything is written (it used to publish and silently go nowhere)."""

    def _create(self, monkeypatch, channel, body):
        import utils.group_config as gc

        monkeypatch.setattr(gc, "get", lambda s, gid, key: channel)
        written = []
        monkeypatch.setattr(ann_routes, "Announcement", lambda **kw: written.append(kw))
        try:
            ann_routes._create_announcement(1, "group", 306, {"title": "T", "body_md": "b", **body})
        except _Abort as e:
            return e.args, written
        except Exception:
            # Past validation: the mocked session can't finish the write.
            return None, written
        return None, written

    def test_refused_without_a_channel(self, aborts, monkeypatch):
        refusal, written = self._create(monkeypatch, None, {"post_to_discord": True})
        assert refusal == (422, "No announcements channel")
        assert written == []

    def test_site_only_post_needs_no_channel(self, aborts, monkeypatch):
        refusal, written = self._create(monkeypatch, None, {"post_to_discord": False})
        assert refusal is None
        assert len(written) == 1

    def test_allowed_with_a_channel(self, aborts, monkeypatch):
        refusal, written = self._create(monkeypatch, "1234", {"post_to_discord": True})
        assert refusal is None
        assert len(written) == 1
