"""Pure-logic tests for services/clan_chat_bridge.py — sanitizers and the
per-channel batching step.

Loaded directly from the file path (like test_plugin_notifications.py)
because the conftest stubs the ``services`` package; redis/db/discord imports
are lazy inside the functions under test, so the pure paths never touch them.
"""

import importlib.util
import json
import os
import sys
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(module_name, *path_parts):
    path = os.path.join(_ROOT, *path_parts)
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


bridge = _load("_clan_chat_bridge_under_test", "services", "clan_chat_bridge.py")


# ── game → Discord sanitization ─────────────────────────────────────────────

def test_game_line_strips_client_markup_and_escapes_markdown():
    assert bridge.sanitize_game_line("<img=41>hello *world*") == r"hello \*world\*"
    assert bridge.sanitize_game_line("<col=ff0000>red text</col>") == "red text"


def test_game_line_neutralizes_mass_mentions():
    out = bridge.sanitize_game_line("@everyone free stuff @here")
    assert "@everyone" not in out  # zero-width space injected
    assert "@here" not in out
    assert "everyone" in out


def test_game_line_folds_nbsp_and_whitespace():
    assert bridge.sanitize_game_line("Iron Botanist   says  hi") == "Iron Botanist says hi"
    assert bridge.sanitize_game_line(None) == ""


def test_escape_markdown_covers_the_usual_suspects():
    assert bridge.escape_markdown("_a_ *b* ~c~ `d` |e| >f") == r"\_a\_ \*b\* \~c\~ \`d\` \|e\| \>f"


# ── Discord → game sanitization ─────────────────────────────────────────────

def test_discord_content_collapses_custom_emoji_and_mentions():
    out = bridge.sanitize_discord_content("<:kekw:1234567> hi <@999> in <#123> <@&55>")
    assert out == ":kekw: hi @user in #channel @role"


def test_discord_content_animated_emoji_and_newlines():
    out = bridge.sanitize_discord_content("<a:party:42>\ngz\ngz again")
    assert out == ":party: | gz | gz again"


def test_discord_content_is_length_capped():
    out = bridge.sanitize_discord_content("x" * 1000)
    assert len(out) == bridge.DISCORD_TO_GAME_MAX_CHARS
    assert out.endswith("…")


def test_discord_content_empty_and_none():
    assert bridge.sanitize_discord_content("") == ""
    assert bridge.sanitize_discord_content(None) == ""
    assert bridge.sanitize_discord_content("   ") == ""


# ── per-channel batching ────────────────────────────────────────────────────

def test_batch_lines_groups_by_channel_and_renders():
    entries = [
        {"channel_id": "111", "sender": "Alice", "message": "hi"},
        {"channel_id": "222", "sender": "Bob", "message": "yo"},
        {"channel_id": "111", "sender": "Carol", "message": "gz *big*"},
    ]
    batches = bridge.batch_lines_by_channel(entries)
    assert set(batches) == {"111", "222"}
    assert batches["111"] == ["**Alice**: hi", r"**Carol**: gz \*big\*"]
    assert batches["222"] == ["**Bob**: yo"]


def test_batch_lines_drops_incomplete_entries():
    entries = [
        {"channel_id": "", "sender": "Alice", "message": "hi"},
        {"channel_id": "111", "sender": "", "message": "hi"},
        {"channel_id": "111", "sender": "Alice", "message": ""},
        {"channel_id": "111", "sender": "<img=1>", "message": "<col=f>"},
    ]
    assert bridge.batch_lines_by_channel(entries) == {}


def test_mirror_message_cap_constant_is_under_discord_limit():
    assert bridge.MIRROR_MESSAGE_MAX_CHARS <= 2000


# ── broadcast lines (no speaker) ────────────────────────────────────────────

def test_batch_renders_broadcasts_without_a_sender():
    entries = [
        {"channel_id": "111", "kind": "broadcast",
         "message": "Alice received a drop: Twisted bow (1,000,000 coins)."},
        {"channel_id": "111", "kind": "chat", "sender": "Bob", "message": "gz"},
    ]
    batches = bridge.batch_lines_by_channel(entries)
    assert batches["111"] == [
        # No staged kind (an entry from before icons) keeps the generic
        # prefix; broadcasts are plain text now, not italics.
        "📢 Alice received a drop: Twisted bow (1,000,000 coins).",
        "**Bob**: gz",
    ]


def test_broadcast_message_is_still_markdown_escaped():
    entries = [{"channel_id": "111", "kind": "broadcast", "message": "a *b* _c_"}]
    assert bridge.batch_lines_by_channel(entries)["111"] == [r"📢 a \*b\* \_c\_"]


def test_broadcast_entry_still_needs_a_message():
    entries = [
        {"channel_id": "111", "kind": "broadcast", "message": ""},
        {"channel_id": "", "kind": "broadcast", "message": "hi"},
    ]
    assert bridge.batch_lines_by_channel(entries) == {}


def test_entries_without_a_kind_read_as_chat():
    """Lines staged before broadcasts were mirrored are still in Redis."""
    entries = [{"channel_id": "111", "sender": "Alice", "message": "hi"}]
    assert bridge.batch_lines_by_channel(entries) == {"111": ["**Alice**: hi"]}


# ── rank emoji ──────────────────────────────────────────────────────────────

_RANKS = {"deputy_owner": "<:rank_deputy_owner:123>", "recruit": "<:rank_recruit:456>"}


def test_rank_renders_as_a_leading_emoji():
    entries = [
        {"channel_id": "111", "sender": "Alice", "message": "hi", "rank": "deputy_owner"},
        {"channel_id": "111", "sender": "Bob", "message": "yo", "rank": "Recruit"},
    ]
    assert bridge.batch_lines_by_channel(entries, _RANKS)["111"] == [
        "<:rank_deputy_owner:123> **Alice**: hi",
        "<:rank_recruit:456> **Bob**: yo",
    ]


def test_emoji_token_is_not_markdown_escaped():
    """escape_markdown() escapes underscores — routing the token through it
    would produce ``<:rank\\_deputy\\_owner:123>`` and render as literal text."""
    line = bridge.batch_lines_by_channel(
        [{"channel_id": "111", "sender": "Alice", "message": "hi", "rank": "deputy_owner"}],
        _RANKS,
    )["111"][0]
    assert "\\_" not in line
    assert line.startswith("<:rank_deputy_owner:123> ")


def test_unranked_and_unknown_ranks_render_plain_lines():
    entries = [
        {"channel_id": "111", "sender": "Alice", "message": "hi", "rank": None},
        {"channel_id": "111", "sender": "Bob", "message": "yo", "rank": "Not Ranked"},
        {"channel_id": "111", "sender": "Carol", "message": "sup", "rank": "member"},
    ]
    assert bridge.batch_lines_by_channel(entries, _RANKS)["111"] == [
        "**Alice**: hi", "**Bob**: yo", "**Carol**: sup",
    ]


def test_broadcasts_never_take_a_rank_emoji():
    """A staged rank on a system line is meaningless — broadcasts have no
    speaker, so the line keeps its own prefix."""
    entries = [{"channel_id": "111", "kind": "broadcast", "message": "Alice got a pet",
                "rank": "deputy_owner"}]
    assert bridge.batch_lines_by_channel(entries, _RANKS)["111"] == [
        "📢 Alice got a pet"
    ]


def test_rank_emoji_still_fits_the_message_cap():
    """Each token adds ~40 chars to a line; the drain loop splits on the cap,
    so a single ranked line must stay far below it."""
    longest = max(_RANKS.values(), key=len)
    line = f"{longest} **{'x' * 32}**: {'y' * 200}"
    assert len(line) < bridge.MIRROR_MESSAGE_MAX_CHARS


# ── broadcast mirroring (bound groups + per-group first-sight claim) ─────────

class _FakeRedis:
    """Just enough for the SET NX claims and the staging pipeline."""

    def __init__(self):
        self.keys = {}
        self.pushed = []
        self.counters = {}

    def set(self, key, _value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = ex
        return True

    def eval(self, _script, _numkeys, key, relayer, _ttl):
        """The per-relayer occurrence claim (clan_chat_bridge._CLAIM_LINE_LUA)."""
        counts = self.keys.setdefault(key, {})
        counts[relayer] = counts.get(relayer, 0) + 1
        if counts[relayer] > counts.get("_shown", 0):
            counts["_shown"] = counts[relayer]
            return 1
        return 0

    def incr(self, key):
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    def expire(self, key, _ttl):
        return True

    def lpush(self, key, *values):
        lst = self.keys.setdefault(key, [])
        for v in values:
            lst.insert(0, v)

    def lrange(self, key, start, end):
        return list(self.keys.get(key, []))[start:end + 1]

    def pipeline(self):
        return self

    def rpush(self, _key, value):
        self.pushed.append(value)

    def ltrim(self, *_a):
        return True

    def execute(self):
        return [None]


def _mirror_env(monkeypatch, bound):
    fake = _FakeRedis()
    monkeypatch.setattr(bridge, "_redis", lambda: fake)
    monkeypatch.setattr(bridge, "bridge_bound_groups", lambda *_a, **_k: bound)
    return fake


def test_broadcast_mirrors_once_per_bridged_group(monkeypatch):
    fake = _mirror_env(monkeypatch, {10: "111", 11: "222"})
    line = "Alice received a drop: Twisted bow."

    assert bridge.mirror_broadcast_line(None, 42, "my-clan", line) == 2
    entries = [json.loads(p) for p in fake.pushed]
    assert [(e["group_id"], e["channel_id"], e["kind"]) for e in entries] == [
        (10, "111", "broadcast"), (11, "222", "broadcast")
    ]
    assert all(e["message"] == line for e in entries)
    # A second relayer's copy of the same line is collapsed, per group.
    assert bridge.mirror_broadcast_line(None, 99, "my-clan", line) == 0
    assert len(fake.pushed) == 2


def test_broadcast_mirror_claim_is_per_group_not_per_clan(monkeypatch):
    """Two groups bridging one clan through different relayers both get it."""
    fake = _mirror_env(monkeypatch, {10: "111"})
    line = "Bob received a drop: Scythe of vitur."
    assert bridge.mirror_broadcast_line(None, 42, "my-clan", line) == 1

    monkeypatch.setattr(bridge, "bridge_bound_groups", lambda *_a, **_k: {11: "222"})
    assert bridge.mirror_broadcast_line(None, 99, "my-clan", line) == 1
    assert len(fake.pushed) == 2


def test_broadcast_mirror_no_bridge_stages_nothing(monkeypatch):
    fake = _mirror_env(monkeypatch, {})
    assert bridge.mirror_broadcast_line(None, 42, "my-clan", "anything") == 0
    assert fake.pushed == []


def test_broadcast_mirror_ignores_blank_line_and_clan(monkeypatch):
    fake = _mirror_env(monkeypatch, {10: "111"})
    assert bridge.mirror_broadcast_line(None, 42, "my-clan", "   ") == 0
    assert bridge.mirror_broadcast_line(None, 42, "", "a real line") == 0
    assert fake.pushed == []


# ── shared bridge rate budget ───────────────────────────────────────────────

def test_rate_limit_is_shared_and_capped(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(bridge, "_redis", lambda: fake)
    for _ in range(bridge.BRIDGE_RATE_LIMIT_PER_MIN):
        assert bridge.relayer_within_rate_limit(42) is True
    assert bridge.relayer_within_rate_limit(42) is False
    # Per relayer, not global.
    assert bridge.relayer_within_rate_limit(43) is True


def test_rate_limit_fails_open_when_redis_is_down(monkeypatch):
    def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(bridge, "_redis", boom)
    assert bridge.relayer_within_rate_limit(42) is True
    assert bridge.claim_relayed_line("k", 42, 60) is True


# ── loop safety: our own Discord render coming back ─────────────────────────

def test_bridge_echo_is_recognized_by_its_marker():
    """The plugin renders a Discord line through client.addChatMessage, which
    posts a real ChatMessage — so a build without the client-side guard relays
    the line straight back to us, wearing the rendered sender."""
    assert bridge.is_bridge_echo("Bob (Discord)") is True
    assert bridge.is_bridge_echo("Bob (Discord)".upper()) is False  # marker is literal


def test_bridge_echo_survives_a_truncated_sender():
    """A 32-char Discord display name pushes the marker past the intake's
    sender cap, so the test is a substring, not a suffix."""
    long_name = "x" * 32 + " (Discord) trailing"
    assert bridge.is_bridge_echo(long_name) is True


def test_bridge_echo_never_fires_on_a_real_clanmate():
    # OSRS display names are letters, digits, spaces, hyphens and underscores —
    # a parenthesis cannot appear in one.
    for name in ("Iron Botanist", "Discord", "Disc0rd", "Beast_Owned", "", None):
        assert bridge.is_bridge_echo(name) is False


# ── per-relayer dedupe: never second-guess a single client ──────────────────

def test_same_relayer_repeating_a_line_mirrors_every_copy(monkeypatch):
    """"gz" twice from one player is two real lines — every relayer sees both,
    so two copies from one relayer can never be a multi-relayer duplicate."""
    fake = _FakeRedis()
    monkeypatch.setattr(bridge, "_redis", lambda: fake)
    assert bridge.claim_relayed_line("k", 42, 60) is True
    assert bridge.claim_relayed_line("k", 42, 60) is True
    assert bridge.claim_relayed_line("k", 42, 60) is True


def test_second_relayer_copies_collapse_until_they_outnumber_what_was_shown(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(bridge, "_redis", lambda: fake)
    # Player says "gz" twice; relayers A (42) and B (99) each relay both,
    # interleaved in whatever order the network delivers them.
    results = [
        bridge.claim_relayed_line("k", 99, 60),  # B copy 1 → shown (first sight)
        bridge.claim_relayed_line("k", 42, 60),  # A copy 1 → duplicate
        bridge.claim_relayed_line("k", 42, 60),  # A copy 2 → second real line
        bridge.claim_relayed_line("k", 99, 60),  # B copy 2 → duplicate
    ]
    assert results == [True, False, True, False]


def test_repeated_broadcast_from_one_relayer_mirrors_twice(monkeypatch):
    """Two identical drop lines inside the window (two kills, same item) from
    the same client are two events, not a relay duplicate."""
    fake = _mirror_env(monkeypatch, {10: "111"})
    line = "Alice received a drop: Tormented synapse."
    assert bridge.mirror_broadcast_line(None, 42, "my-clan", line) == 1
    assert bridge.mirror_broadcast_line(None, 42, "my-clan", line) == 1
    assert bridge.mirror_broadcast_line(None, 99, "my-clan", line) == 0
    assert len(fake.pushed) == 2


# ── broadcast icons + plain text ────────────────────────────────────────────

def _hints(line):
    from utils.clan_broadcasts import parse_broadcast

    return bridge.broadcast_hints(parse_broadcast(line), line)


def test_hints_carry_the_kind_and_the_glyph_source():
    drop = _hints("Loggy received special loot from a raid: Twisted bow.")
    assert drop["bkind"] == "raid_drop" and drop["item"] == "Twisted bow"
    assert drop["subject"] == "Loggy"
    pb = _hints("Sir Vincelot has achieved a new Maggot King personal best: 3:46")
    assert pb["bkind"] == "personal_best" and pb["npc"] == "Maggot King"
    assert _hints("Ann has completed a quest: Dragon Slayer II.")["bkind"] == "quest"
    assert _hints("Ann has completed a hard combat task: Perfect Zulrah.")["bkind"] == (
        "combat_achievement"
    )
    assert _hints("Ann has reached Attack level 88.")["bkind"] == "level_up"


def test_display_only_shapes_get_icons_without_touching_the_parser():
    """PvP lines stay unparsed for tracking (a parser match would change what
    gets recorded) but still get icons; the display patterns also back up
    shapes the parser learned since (ToA PBs, CA tiers) against rewordings."""
    from utils.clan_broadcasts import parse_broadcast

    toa = ("Taka-ta achieved a new Tombs of Amascut (team size: 3) Expert mode "
           "Overall personal best: 25:40.20")
    hints = bridge.broadcast_hints(parse_broadcast(toa), toa)
    assert hints["bkind"] == "personal_best_overall"
    assert hints["npc"] == "Tombs of Amascut: Expert Mode"
    assert bridge.broadcast_hints(None, toa)["bkind"] == "personal_best"
    pvp = ("Godest has been defeated by AlwaysDaGoat in The Wilderness and lost "
           "(844,540 coins) worth of loot.")
    assert bridge.broadcast_hints(parse_broadcast(pvp), pvp)["bkind"] == "pk"
    unlock = "Ann has unlocked the Hard tier of rewards from Combat Achievements!"
    assert bridge.broadcast_hints(parse_broadcast(unlock), unlock)["bkind"] == "combat_achievement_tier"
    assert bridge.broadcast_hints(None, unlock)["bkind"] == "combat_achievement"
    delve = "Ann achieved a new personal best deep delve at the Doom of Mokhaiotl: Level 30"
    assert bridge.broadcast_hints(parse_broadcast(delve), delve)["npc"] == "Doom of Mokhaiotl"
    assert bridge.broadcast_hints(None, "Brand new Jagex wording")["bkind"] is None


def test_each_kind_gets_its_own_icon(monkeypatch):
    from utils import app_emojis, game_emojis

    monkeypatch.setattr(app_emojis, "emoji", lambda key, profile=None: f"<{key}>")
    monkeypatch.setattr(game_emojis, "emoji_for_item",
                        lambda name, profile=None: "<:item_tbow:1>" if name == "Twisted bow" else None)
    monkeypatch.setattr(game_emojis, "emoji_for_npc",
                        lambda name, profile=None: "<:npc_zulrah:2>" if name == "Zulrah" else None)
    icon = bridge.broadcast_icon
    assert icon({"bkind": "raid_drop", "item": "Twisted bow"}) == "<:item_tbow:1>"
    assert icon({"bkind": "item_drop", "item": "Unseeded thing"}) == "💰"
    assert icon({"bkind": "pet", "item": "Unseeded pet"}) == "🐾"
    assert icon({"bkind": "personal_best", "npc": "Zulrah"}) == "<:npc_zulrah:2>"
    assert icon({"bkind": "personal_best", "npc": "Somewhere"}) == "⏱️"
    assert icon({"bkind": "combat_achievement"}) == "<combat_achievement>"
    assert icon({"bkind": "quest"}) == "<quest>"
    assert icon({"bkind": "collection_log"}) == "<collection_log>"
    assert icon({"bkind": "diary"}) == "<diary>"
    assert icon({"bkind": "level_up"}) == "<stats>"
    assert icon({"bkind": "pk"}) == "<skull>"
    assert icon({"bkind": "hardcore_death"}) == "<skull>"
    assert icon({"bkind": "combat_achievement_tier"}) == "<combat_achievement>"
    assert icon({"bkind": "delve"}) == "⏱️"
    assert icon({"bkind": "personal_best_overall"}) == "⏱️"
    assert icon({"bkind": None}) == bridge.BROADCAST_PREFIX


def test_icon_kinds_resolve_to_registered_app_emojis():
    from utils.app_emojis import SPECS

    assert set(bridge._KIND_APP_EMOJI.values()) <= set(SPECS)


def test_broadcast_renders_with_its_icon_in_plain_text(monkeypatch):
    monkeypatch.setattr(bridge, "broadcast_icon", lambda entry: "<quest>")
    entries = [{"channel_id": "111", "kind": "broadcast", "bkind": "quest",
                "message": "Ann has completed a quest: Dragon Slayer II."}]
    assert bridge.batch_lines_by_channel(entries)["111"] == [
        "<quest> Ann has completed a quest: Dragon Slayer II."
    ]


# ── account-type badges ─────────────────────────────────────────────────────

_BADGES = {"ironman": "<:ironman:7>", "group_ironman": "<:group_ironman:8>"}


def _seed_badges(monkeypatch):
    from utils import app_emojis

    monkeypatch.setattr(app_emojis, "seeded_emoji",
                        lambda key, profile=None: _BADGES.get(key))


def test_chat_line_shows_rank_then_badge_then_name(monkeypatch):
    _seed_badges(monkeypatch)
    entries = [{"channel_id": "111", "sender": "Alice", "message": "hi",
                "rank": "deputy_owner", "account_type": "ironman"}]
    assert bridge.batch_lines_by_channel(entries, _RANKS)["111"] == [
        "<:rank_deputy_owner:123> <:ironman:7> **Alice**: hi"
    ]


def test_badge_without_rank_and_normal_accounts_without_badge(monkeypatch):
    _seed_badges(monkeypatch)
    entries = [
        {"channel_id": "111", "sender": "Gim", "message": "yo", "account_type": "group_ironman"},
        {"channel_id": "111", "sender": "Main", "message": "yo", "account_type": "normal"},
        {"channel_id": "111", "sender": "Hc", "message": "yo", "account_type": "hardcore_ironman"},
    ]
    # hardcore_ironman is not "seeded" here → no badge rather than a stand-in.
    assert bridge.batch_lines_by_channel(entries, _RANKS)["111"] == [
        "<:group_ironman:8> **Gim**: yo", "**Main**: yo", "**Hc**: yo",
    ]


def test_broadcast_badge_sits_before_the_subject_name(monkeypatch):
    _seed_badges(monkeypatch)
    monkeypatch.setattr(bridge, "broadcast_icon", lambda entry: "💰")
    entries = [
        {"channel_id": "111", "kind": "broadcast", "subject": "Mistyirons",
         "account_type": "ironman",
         "message": "Mistyirons received special loot from a raid: Elder maul."},
        # Subject not at the start of the line (expelled-style) → no badge.
        {"channel_id": "111", "kind": "broadcast", "subject": "Bob",
         "account_type": "ironman", "message": "Mod has expelled Bob from the clan."},
    ]
    assert bridge.batch_lines_by_channel(entries)["111"] == [
        "💰 <:ironman:7> Mistyirons received special loot from a raid: Elder maul.",
        "💰 Mod has expelled Bob from the clan.",
    ]


def test_badge_keys_are_registered_for_every_game_mode():
    from utils.account_types import ACCOUNT_TYPES_BY_VARBIT
    from utils.app_emojis import SPECS

    assert set(ACCOUNT_TYPES_BY_VARBIT) - {"normal"} <= set(SPECS)


# ── allowlisted bots (Discord → game) ───────────────────────────────────────

from types import SimpleNamespace as _NS

_BOT = "111111111111111111"
_HOOK = "222222222222222222"
_US = "999999999999999999"


def _msg(author_id=_BOT, bot=True, webhook_id=None, type=0, content="", embeds=None,
         components=None, application_id=None):
    return _NS(author=_NS(id=author_id, bot=bot), webhook_id=webhook_id, type=type,
               content=content, embeds=embeds or [], components=components,
               application_id=application_id)


def test_allowlist_parsing_is_forgiving_and_capped():
    assert bridge.parse_allowed_bots(f"{_BOT}, <@{_HOOK}>\n{_BOT} nonsense") == {_BOT, _HOOK}
    assert bridge.parse_allowed_bots(None) == frozenset()
    many = ",".join(str(10**17 + i) for i in range(15))
    assert len(bridge.parse_allowed_bots(many)) == bridge.MAX_ALLOWED_BOTS


def test_add_and_remove_keep_saved_order():
    raw, status = bridge.add_allowed_bot("", _HOOK)
    assert (raw, status) == (_HOOK, "added")
    raw, status = bridge.add_allowed_bot(raw, _BOT)
    assert (raw, status) == (f"{_HOOK},{_BOT}", "added")
    assert bridge.add_allowed_bot(raw, _BOT)[1] == "already"
    assert bridge.add_allowed_bot(raw, "MEE6")[1] == "invalid"
    full = ",".join(str(10**17 + i) for i in range(bridge.MAX_ALLOWED_BOTS))
    assert bridge.add_allowed_bot(full, _BOT)[1] == "full"
    assert bridge.remove_allowed_bot(raw, _HOOK) == (_BOT, True)
    assert bridge.remove_allowed_bot(raw, "123") == (raw, False)


def test_bots_are_ignored_unless_listed():
    assert bridge.allowed_bot_source(_msg(), frozenset()) is None
    assert bridge.allowed_bot_source(_msg(), frozenset({_HOOK})) is None
    assert bridge.allowed_bot_source(_msg(), frozenset({_BOT})) == _BOT


def test_webhooks_match_by_webhook_id():
    msg = _msg(author_id=_HOOK, webhook_id=_HOOK)
    assert bridge.allowed_bot_source(msg, frozenset({_HOOK})) == _HOOK


def test_our_own_application_is_never_admitted():
    """Our mirrored game lines are posted in this channel — admitting them
    would loop, whatever an admin typed into the list."""
    own = (_US,)
    assert bridge.allowed_bot_source(_msg(author_id=_US), frozenset({_US}), own) is None
    via_app = _msg(author_id=_HOOK, webhook_id=_HOOK, application_id=_US)
    assert bridge.allowed_bot_source(via_app, frozenset({_HOOK}), own) is None


def test_system_messages_are_not_speech():
    allowed = frozenset({_BOT})
    for relayable in (0, 19, 20, 23):
        assert bridge.allowed_bot_source(_msg(type=relayable), allowed) == _BOT
    for system in (6, 7, 8, 18):  # pin, join, boost, thread created
        assert bridge.allowed_bot_source(_msg(type=system), allowed) is None


def test_bot_text_prefers_content_and_strips_markdown():
    msg = _msg(content="**Bob**: check [the guide](https://x.y/z) `now`")
    assert bridge.bot_message_text(msg) == "Bob: check the guide now"
    assert bridge.bot_message_text(_msg(content="# Raid tonight")) == "Raid tonight"


def test_bot_text_falls_back_to_the_first_embed():
    embed = _NS(author=_NS(name="WOM"), title="Competition started", description="SOTW: *Mining*")
    assert bridge.bot_message_text(_msg(embeds=[embed])) == "WOM - Competition started - SOTW: Mining"
    as_dict = {"title": "Only a title", "description": None}
    assert bridge.bot_message_text(_msg(embeds=[as_dict])) == "Only a title"


def test_bot_text_reads_components_v2_text_blocks():
    tree = [{"type": 17, "components": [{"type": 10, "content": "Hello"},
                                        {"type": 9, "components": [{"type": 10, "content": "**clan**"}]}]}]
    assert bridge.bot_message_text(_msg(components=tree)) == "Hello clan"
    assert bridge.bot_message_text(_msg()) == ""


def test_echo_match_rules():
    norm = bridge.normalize_for_echo
    assert norm("**Bob**: Hi there!") == "bob hi there"
    recent = [norm("bob gz"), norm("gz"), norm("anyone up for a raid tonight")]
    assert bridge.matches_recent_mirror(norm("Bob: gz"), recent)               # exact
    assert bridge.matches_recent_mirror(norm("[Clan] Bob: gz"), recent)        # prefixed
    assert bridge.matches_recent_mirror(norm("Alice: anyone up for a raid tonight?"), recent)
    # A short line never matches inside an unrelated post.
    assert not bridge.matches_recent_mirror(norm("gz to everyone on the 99"), recent)
    assert not bridge.matches_recent_mirror("", recent)


def test_staged_lines_are_remembered_and_recognized_when_a_bot_reposts_them(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(bridge, "_redis", lambda: fake)
    import sys as _sys, types as _types
    mirror_ctx = _types.ModuleType("utils.mirror_context")
    mirror_ctx.is_mirrored_submission = lambda: False
    monkeypatch.setitem(_sys.modules, "utils.mirror_context", mirror_ctx)

    assert bridge.push_mirror_line(10, "555", "Iron Bob", "anyone for cox?") is True
    assert bridge.is_recent_mirror_echo("555", "**Iron Bob**: anyone for cox?") is True
    assert bridge.is_recent_mirror_echo("555", "Raid starting at 8") is False
    # Remembered per channel.
    assert bridge.is_recent_mirror_echo("556", "**Iron Bob**: anyone for cox?") is False


def test_echo_check_fails_open(monkeypatch):
    def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(bridge, "_redis", boom)
    assert bridge.is_recent_mirror_echo("555", "anything") is False
    assert bridge.bot_within_rate_limit("555", _BOT) is True


def test_bot_rate_limit_is_per_bot_and_channel(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(bridge, "_redis", lambda: fake)
    for _ in range(bridge.BOT_RELAY_RATE_LIMIT_PER_MIN):
        assert bridge.bot_within_rate_limit("555", _BOT) is True
    assert bridge.bot_within_rate_limit("555", _BOT) is False
    assert bridge.bot_within_rate_limit("555", _HOOK) is True
    assert bridge.bot_within_rate_limit("556", _BOT) is True


def test_bot_lines_carry_a_flag_humans_do_not(monkeypatch):
    import sys as _sys, types as _types
    sent = []
    notif = _types.ModuleType("services.plugin_notifications")
    notif.build_envelope = lambda kind, payload: (kind, payload)
    notif.push_to_inbox = lambda pid, env: sent.append(env) or True
    monkeypatch.setitem(_sys.modules, "services.plugin_notifications", notif)
    monkeypatch.setattr(bridge, "online_player_ids", lambda _slug: [1])

    assert bridge.fan_out_discord_message("clan", "WOM", "hi", from_bot=True) == 1
    assert bridge.fan_out_discord_message("clan", "Bob", "hi") == 1
    assert sent[0][1] == {"sender": "WOM", "message": "hi", "bot": True}
    assert sent[1][1] == {"sender": "Bob", "message": "hi"}


def test_level_broadcasts_carry_their_skill_for_the_icon(monkeypatch):
    from utils import app_emojis
    from utils.clan_broadcasts import parse_broadcast

    lines = {
        "Ann has reached Slayer level 99.": "Slayer",
        "Ann has reached combat level 100.": "combat",
        "Ann has reached a total level of 2,000.": "total",
        "Ann has reached 50,000,000 XP in Fishing.": "Fishing",
    }
    for line, skill in lines.items():
        hints = bridge.broadcast_hints(parse_broadcast(line), line)
        assert hints["bkind"] in ("level_up", "xp_milestone"), line
        assert hints["skill"] == skill, line

    monkeypatch.setattr(app_emojis, "load_map",
                        lambda path=None: {"core": {"skill_slayer": "<:skill_slayer:1>",
                                                    "stats": "<:stats:4>"}})
    monkeypatch.setattr(app_emojis, "current_profile", lambda: "core")
    assert bridge.broadcast_icon({"bkind": "level_up", "skill": "Slayer"}) == "<:skill_slayer:1>"
    # Unseeded skill: the generic stats icon, as before.
    assert bridge.broadcast_icon({"bkind": "level_up", "skill": "Fishing"}) == "<:stats:4>"


# ── plugin resends: same payload guid is one line, however late ─────────────

def test_a_resent_payload_is_not_a_second_line(monkeypatch):
    """The plugin retries a relay it thinks failed with the same embed guid,
    on a backoff that outlives the 60s line claim. A late resend of a sender's
    own line used to read as a fresh line nobody else heard, and the muted
    relay sent it to the whole clan a second time."""
    fake = _FakeRedis()
    monkeypatch.setattr(bridge, "_redis", lambda: fake)
    assert bridge.first_relay_delivery(42, "1729-55-9") is True
    assert bridge.first_relay_delivery(42, "1729-55-9") is False
    # A new line from the same client, and another relayer's guid, both pass.
    assert bridge.first_relay_delivery(42, "1729-55-10") is True
    assert bridge.first_relay_delivery(99, "1729-55-9") is True
    assert all(ttl == bridge.RELAY_GUID_TTL_SECONDS for ttl in fake.keys.values())


def test_relay_guid_check_fails_open(monkeypatch):
    def boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(bridge, "_redis", boom)
    assert bridge.first_relay_delivery(42, "1729-55-9") is True
    # No guid (old builds, hand-made payloads) is never a duplicate.
    monkeypatch.setattr(bridge, "_redis", lambda: _FakeRedis())
    assert bridge.first_relay_delivery(42, None) is True
    assert bridge.first_relay_delivery(42, "") is True


# --------------------------------------------------------------------------- #
# Guest broadcast echo (suggestion #234)
# --------------------------------------------------------------------------- #
class _PresenceRedis:
    """ZSET presence plus the SET NX claim."""

    def __init__(self):
        self.zsets = {}
        self.keys = {}

    def pipeline(self):
        return self

    def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update(mapping)

    def expire(self, *_a):
        return True

    def execute(self):
        return []

    def zremrangebyscore(self, key, _lo, hi):
        z = self.zsets.get(key, {})
        for member in [m for m, s in z.items() if s <= hi]:
            del z[member]

    def zrangebyscore(self, key, lo, _hi):
        return [m.encode() for m, s in self.zsets.get(key, {}).items() if s >= lo]

    def set(self, key, _value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = ex
        return True


def test_guest_presence_is_kept_apart_from_members(monkeypatch):
    fake = _PresenceRedis()
    monkeypatch.setattr(bridge, "_redis", lambda: fake)
    bridge.stamp_presence(11, "pegasus pvm")
    bridge.stamp_presence(22, "pegasus pvm", guest=True)
    assert bridge.online_player_ids("pegasus pvm") == [11]
    assert bridge.online_player_ids("pegasus pvm", guest=True) == [22]
    assert set(fake.zsets) == {"chatbridge:presence:pegasus pvm", "chatbridge:guests:pegasus pvm"}
    # Player 0 is a real id; a missing clan is a no-op.
    bridge.stamp_presence(0, "pegasus pvm", guest=True)
    assert 0 in bridge.online_player_ids("pegasus pvm", guest=True)
    bridge.stamp_presence(5, "", guest=True)
    assert bridge.online_player_ids("", guest=True) == []


def _echo_env(monkeypatch, groups, guests):
    import sys as _sys
    import types as _types

    fake = _PresenceRedis()
    pushed = []
    monkeypatch.setattr(bridge, "_redis", lambda: fake)
    monkeypatch.setattr(bridge, "guest_echo_groups", lambda *_a, **_k: groups)
    monkeypatch.setattr(bridge, "online_player_ids",
                        lambda slug, guest=False: list(guests) if guest else [99])
    # ``services`` is stubbed in unit tests: stand the envelope module in.
    notif = _types.ModuleType("services.plugin_notifications")
    notif.build_envelope = lambda kind, data: {"type": kind, "data": dict(data), "ts": 1}
    notif.push_to_inbox = lambda pid, env: pushed.append((pid, env)) or True
    monkeypatch.setitem(_sys.modules, "services.plugin_notifications", notif)
    return fake, pushed


def test_broadcast_echoes_once_to_every_present_guest(monkeypatch):
    fake, pushed = _echo_env(monkeypatch, [14], [201, 202])
    line = "Meivara has a funny feeling like she's being followed: Maggot marquess at 308 kills."
    assert bridge.echo_broadcast_to_guests(None, 1, "pegasus pvm", line) == 2
    assert [pid for pid, _ in pushed] == [201, 202]
    envelope = pushed[0][1]
    assert envelope["type"] == bridge.GUEST_ECHO_ENVELOPE_TYPE
    assert envelope["data"] == {"message": line}
    # A second relayer's copy of the same line is claimed away.
    assert bridge.echo_broadcast_to_guests(None, 2, "pegasus pvm", line) == 0
    assert len(pushed) == 2
    # Members (99) never get one.
    assert all(pid != 99 for pid, _ in pushed)


def test_broadcast_echo_needs_a_group_that_opted_in_and_a_guest(monkeypatch):
    _, pushed = _echo_env(monkeypatch, [], [201])
    assert bridge.echo_broadcast_to_guests(None, 1, "pegasus pvm", "X received a drop: Y.") == 0
    _, pushed = _echo_env(monkeypatch, [14], [])
    assert bridge.echo_broadcast_to_guests(None, 1, "pegasus pvm", "X received a drop: Y.") == 0
    assert pushed == []


def test_broadcast_echo_skips_suppressed_kinds_and_blank_lines(monkeypatch):
    _, pushed = _echo_env(monkeypatch, [14], [201])
    kind = next(iter(bridge.ECHO_SUPPRESSED_KINDS))
    presence = _NS(kind=kind)
    assert bridge.echo_broadcast_to_guests(None, 1, "pegasus pvm", "Bob has joined.", parsed=presence) == 0
    assert bridge.echo_broadcast_to_guests(None, 1, "pegasus pvm", "   ") == 0
    assert bridge.echo_broadcast_to_guests(None, 1, "", "X received a drop: Y.") == 0
    assert pushed == []


def test_broadcast_echo_caps_the_line(monkeypatch):
    _, pushed = _echo_env(monkeypatch, [14], [201])
    bridge.echo_broadcast_to_guests(None, 1, "pegasus pvm", "a" * 500)
    assert len(pushed[0][1]["data"]["message"]) == bridge.GUEST_ECHO_MAX_CHARS


# ── thousands separators on broadcast figures ───────────────────────────────
# The game prints broadcast figures bare ("(4600213 coins)"); the mirror adds
# separators. Display only, broadcasts only, and never digits in a name.

@pytest.mark.parametrize("raw, shown", [
    ("C1RO received a drop: Crystal armour seed (4600213 coins).",
     "C1RO received a drop: Crystal armour seed (4,600,213 coins)."),
    ("sbear received special loot from a raid: Twisted buckler (7575125 coins).",
     "sbear received special loot from a raid: Twisted buckler (7,575,125 coins)."),
    ("FarmerDan666 has been defeated by J4CK3DUP525 in The Wilderness and lost (117076 coins) worth of loot!",
     "FarmerDan666 has been defeated by J4CK3DUP525 in The Wilderness and lost (117,076 coins) worth of loot!"),
    ("Bob has reached 50000000 XP in Fishing.", "Bob has reached 50,000,000 XP in Fishing."),
    ("Bob has opened a loot key worth 1234567 coins!", "Bob has opened a loot key worth 1,234,567 coins!"),
    ("Bob has a funny feeling like he would have been followed: Dom at 5137 levels from Doom of Mokhaiotl.",
     "Bob has a funny feeling like he would have been followed: Dom at 5,137 levels from Doom of Mokhaiotl."),
    # Already separated by the game, or too small: unchanged.
    ("Alice received a drop: Hydra's claw (48,810,952 coins) from Alchemical Hydra.",
     "Alice received a drop: Hydra's claw (48,810,952 coins) from Alchemical Hydra."),
    ("Alice received a drop: Rune full helm (999 coins).", "Alice received a drop: Rune full helm (999 coins)."),
    # Digits in a name or a slot count are not figures.
    ("Tmoney 1345 has completed a quest: The Feud", "Tmoney 1345 has completed a quest: The Feud"),
    ("Haveanyco received a new collection log item: Piscarilius hood (974/1738)",
     "Haveanyco received a new collection log item: Piscarilius hood (974/1738)"),
])
def test_broadcast_figures_get_separators(raw, shown):
    assert bridge.format_broadcast_numbers(raw) == shown


def test_separators_render_on_broadcasts_but_never_on_chat():
    entries = [
        {"channel_id": "111", "kind": "broadcast",
         "message": "C1RO received a drop: Crystal armour seed (4600213 coins)."},
        {"channel_id": "111", "kind": "chat", "sender": "Bob", "message": "sold it for 4600213 coins"},
    ]
    assert bridge.batch_lines_by_channel(entries)["111"] == [
        "📢 C1RO received a drop: Crystal armour seed (4,600,213 coins).",
        "**Bob**: sold it for 4600213 coins",
    ]


def test_echo_check_treats_separated_and_bare_figures_alike():
    assert bridge.normalize_for_echo("Seed (4,600,213 coins).") == bridge.normalize_for_echo("Seed (4600213 coins).")
    # A comma that is not a digit group still splits words.
    assert bridge.normalize_for_echo("1,2 and 12,34") == "1 2 and 12 34"
