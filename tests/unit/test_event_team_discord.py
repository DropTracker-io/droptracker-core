"""Unit tests for the pure config/routing layer of
services/event_team_discord.py (web53a per-team Discord channels & roles).

The module is loaded directly from its file path (module-level imports are
stdlib-only) so the conftest ``db``/``services`` stubs never interfere —
the same pattern as test_event_notifications.py.
"""

import importlib.util
import os
import sys

_MODULE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "services", "event_team_discord.py",
)
_spec = importlib.util.spec_from_file_location("_event_team_discord_under_test", _MODULE_PATH)
etd = importlib.util.module_from_spec(_spec)
sys.modules["_event_team_discord_under_test"] = etd
_spec.loader.exec_module(etd)


# ── effective_team_discord_config ────────────────────────────────────────────

class TestEffectiveConfig:
    def test_null_yields_defaults_off(self):
        config = etd.effective_team_discord_config(None)
        assert config["channels_enabled"] is False
        assert config["roles_enabled"] is False
        assert config["voice_enabled"] is False
        assert config["forum_channel_id"] is None
        assert config["retention"] == "delete_48h"
        assert config["captain_config"] is True
        assert config["teams"] == {}
        assert not etd.config_enabled(config)

    def test_corrupt_json_yields_defaults(self):
        assert etd.effective_team_discord_config("{not json") == \
            etd.effective_team_discord_config(None)
        assert etd.effective_team_discord_config('[1,2]') == \
            etd.effective_team_discord_config(None)

    def test_overrides_and_unknown_keys(self):
        config = etd.effective_team_discord_config(
            '{"channels_enabled": true, "retention": "keep", '
            '"forum_channel_id": 123456, "bogus": 1, '
            '"teams": {"9": {"role": false, "junk": 2, '
            '"toggles": {"event_lead_change": false, "unknown_toggle": true}, '
            '"task_progress": "milestones"}}}'
        )
        assert config["channels_enabled"] is True
        assert config["retention"] == "keep"
        assert config["forum_channel_id"] == "123456"
        assert "bogus" not in config
        team = config["teams"]["9"]
        assert team["role"] is False
        assert "junk" not in team
        assert team["toggles"] == {"event_lead_change": False}
        assert team["task_progress"] == "milestones"

    def test_bad_values_ignored(self):
        config = etd.effective_team_discord_config(
            '{"retention": "forever", "forum_channel_id": "abc", '
            '"channels_enabled": "yes"}'
        )
        assert config["retention"] == "delete_48h"
        assert config["forum_channel_id"] is None
        assert config["channels_enabled"] is False

    def test_category_channel_id_normalizes(self):
        # Per-team private channels live under this category (int or str id).
        assert etd.effective_team_discord_config(
            '{"category_channel_id": 987654}')["category_channel_id"] == "987654"
        assert etd.effective_team_discord_config(
            '{"category_channel_id": "111"}')["category_channel_id"] == "111"

    def test_category_channel_id_defaults_and_rejects_garbage(self):
        assert etd.effective_team_discord_config(None)["category_channel_id"] is None
        assert etd.effective_team_discord_config(
            '{"category_channel_id": "not-a-number"}')["category_channel_id"] is None


# ── per-team flags & toggles ─────────────────────────────────────────────────

class TestTeamFlags:
    def test_scope_toggle_ands_with_per_team(self):
        config = etd.effective_team_discord_config(
            '{"channels_enabled": true, "roles_enabled": true, '
            '"teams": {"5": {"role": false}}}'
        )
        assert etd.team_flags(config, 5) == {
            "role": False, "channel": True, "voice": False}
        # Absent team entry = everything the scope enables.
        assert etd.team_flags(config, 6) == {
            "role": True, "channel": True, "voice": False}

    def test_disabled_scope_beats_per_team_on(self):
        config = etd.effective_team_discord_config(
            '{"roles_enabled": false, "teams": {"5": {"role": true}}}'
        )
        assert etd.team_flags(config, 5)["role"] is False

    def test_voice_scope_toggle_ands_with_per_team(self):
        config = etd.effective_team_discord_config(
            '{"voice_enabled": true, "teams": {"5": {"voice": false}}}'
        )
        assert etd.config_enabled(config)  # voice alone counts as enabled
        assert etd.team_flags(config, 5)["voice"] is False
        assert etd.team_flags(config, 6)["voice"] is True
        # Voice off at the scope beats a per-team on.
        config = etd.effective_team_discord_config(
            '{"teams": {"5": {"voice": true}}}')
        assert etd.team_flags(config, 5)["voice"] is False

    def test_message_toggles_merge_defaults(self):
        config = etd.effective_team_discord_config(
            '{"teams": {"5": {"toggles": {"event_board_turn": false}}}}'
        )
        toggles = etd.team_message_toggles(config, 5)
        assert toggles["event_board_turn"] is False
        assert toggles["event_completion"] is True
        assert toggles["event_board_roll_prompt"] is True  # team-channel default ON

    def test_task_progress_static_default_milestones(self):
        config = etd.effective_team_discord_config(None)
        assert etd.team_task_progress_mode(config, 1) == "milestones"
        config = etd.effective_team_discord_config(
            '{"teams": {"1": {"task_progress": "off"}}}')
        assert etd.team_task_progress_mode(config, 1) == "off"


# ── channel naming ───────────────────────────────────────────────────────────

class TestChannelName:
    def test_slugified_with_icon_prefix(self):
        # Colorless, first team: the site shows it in the palette's red.
        assert etd.channel_name_for_team("The Reds!") == "🔴┃the-reds"
        assert etd.channel_name_for_team("  A  B  ") == "🔴┃a-b"

    def test_empty_falls_back(self):
        assert etd.channel_name_for_team("") == "🔴┃team"
        assert etd.channel_name_for_team("!!!") == "🔴┃team"

    def test_capped_length(self):
        assert len(etd.channel_name_for_team("x" * 300)) <= 90

    def test_colorless_team_takes_the_site_palette_default(self):
        # The site draws a colorless team in TEAM_PALETTE[ordinal]; its
        # Discord circle must be the one for that same color, not an
        # unrelated rotation (7 of 8 teams in a live event disagreed).
        icons = [etd.channel_name_for_team("t", None, i)[0] for i in range(8)]
        assert icons == ["🔴", "🔵", "🟢", "🟡", "🟣", "🟠", "🔵", "🟣"]
        for i in range(len(etd.TEAM_PALETTE)):
            assert etd.team_channel_icon(None, i) == \
                etd.team_channel_icon(etd.TEAM_PALETTE[i])
        # Wraps past the palette exactly as the site's modulo does.
        assert etd.team_channel_icon(None, len(etd.TEAM_PALETTE)) == \
            etd.team_channel_icon(None, 0)

    def test_icon_matches_the_team_accent_color(self):
        # The four colors real events actually use, named as a person would.
        assert etd.channel_name_for_team("Blue Team", "#0000e0") == "🔵┃blue-team"
        assert etd.channel_name_for_team("Red Team", "#e00000") == "🔴┃red-team"
        assert etd.channel_name_for_team("Green Team", "#00b900") == "🟢┃green-team"
        assert etd.channel_name_for_team("Yellow Team", "#ffff00") == "🟡┃yellow-team"

    def test_color_beats_the_palette_default(self):
        # Index 1 would have said 🔵 (the palette's blue); the team's own
        # color wins.
        assert etd.channel_name_for_team("Purple", "#8000ff", 1) == "🟣┃purple"


class TestTeamChannelIcon:
    def test_named_hues(self):
        assert etd.team_channel_icon("#ff8000") == "🟠"
        assert etd.team_channel_icon("#ff0080") == "🟣"   # magenta reads purple
        assert etd.team_channel_icon("#00ffff") == "🔵"   # cyan reads blue

    def test_gold_reads_yellow_not_orange(self):
        # The palette's gold (41.8°) sits on Twemoji's own 🟡 hue; at the old
        # 45° edge it landed on 🟠 beside the palette's orange team.
        assert etd.team_channel_icon("#e0b34c") == "🟡"
        assert etd.team_channel_icon("#e07f4c") == "🟠"   # palette orange
        assert etd.team_channel_icon("#ffa500") == "🟠"   # CSS orange, 38.8°

    def test_grays_and_unusable_values_fall_back(self):
        assert etd.team_channel_icon("#ffffff") == "⚪"
        assert etd.team_channel_icon("#000000") == "⚪"
        assert etd.team_channel_icon("#808080") == "⚪"
        # Junk / missing color drops to the palette default for the index
        # (index 2 = the palette's green), never raises.
        assert etd.team_channel_icon(None, 2) == "🟢"
        assert etd.team_channel_icon("not-a-color", 2) == "🟢"
        assert etd.team_channel_icon("#zzzzzz", 2) == "🟢"


class TestEffectiveTeamColor:
    def test_accent_wins_and_is_normalized(self):
        assert etd.effective_team_color("#3355CC", 4) == "#3355cc"
        assert etd.effective_team_color(" 3355cc ", 4) == "#3355cc"

    def test_missing_or_junk_takes_the_palette_default(self):
        assert etd.effective_team_color(None, 0) == etd.TEAM_PALETTE[0]
        assert etd.effective_team_color("", 1) == etd.TEAM_PALETTE[1]
        assert etd.effective_team_color("#zzzzzz", 2) == etd.TEAM_PALETTE[2]
        assert etd.effective_team_color("#fff", 3) == etd.TEAM_PALETTE[3]

    def test_wraps_like_the_site(self):
        size = len(etd.TEAM_PALETTE)
        assert etd.default_team_color(size + 3) == etd.TEAM_PALETTE[3]


class TestPaletteMirrorsTheSite:
    def test_palette_is_well_formed(self):
        assert len(etd.TEAM_PALETTE) == 16
        assert len(set(etd.TEAM_PALETTE)) == 16
        for color in etd.TEAM_PALETTE:
            assert etd._normalize_hex(color) == color

    def test_matches_the_web_repo_when_checked_out_beside_it(self):
        # CI checks out this repo alone; on the production box the web repo
        # sits next to it and this catches the two palettes drifting apart.
        import re

        import pytest

        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))))),
            "web", "apps", "web", "lib", "events.ts")
        if not os.path.exists(path):
            pytest.skip("web repo not checked out beside this one")
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        block = re.search(r"export const TEAM_COLORS = \[(.*?)\];", source, re.S)
        assert block, "TEAM_COLORS not found in lib/events.ts"
        site = re.findall(r'"(#[0-9a-fA-F]{6})"', block.group(1))
        assert tuple(c.lower() for c in site) == etd.TEAM_PALETTE


class TestThreadName:
    def test_keeps_the_real_name(self):
        # Forum threads aren't slugified by Discord — only the icon is added.
        assert etd.thread_name_for_team("Blue Team", "#0000e0") == "🔵┃Blue Team"
        assert etd.thread_name_for_team("  A  B  ", None, 1) == "🔵┃A  B"

    def test_empty_falls_back_and_caps(self):
        assert etd.thread_name_for_team("") == "🔴┃Team"
        assert len(etd.thread_name_for_team("x" * 300)) <= 100

    def test_voice_name_matches_thread_treatment(self):
        # Voice channels keep the real name too — same icon treatment.
        assert etd.voice_name_for_team("Blue Team", "#0000e0") == "🔵┃Blue Team"
        assert etd.voice_name_for_team("") == "🔴┃Team"


# ── notification-destination gating (pure parts) ─────────────────────────────

class TestTeamScopedTypes:
    def test_roll_prompt_and_progress_are_team_scoped(self):
        assert "event_board_roll_prompt" in etd.TEAM_SCOPED_TYPES
        assert "event_task_progress" in etd.TEAM_SCOPED_TYPES
        # Lead change deliberately NOT team-scoped (goes to every team channel).
        assert "event_lead_change" not in etd.TEAM_SCOPED_TYPES

    def test_board_actions_reach_both_teams_quietly(self):
        # An item used on a rival posts to the attacker's AND the victim's
        # channel; item posts post but never ping @TeamRole by default.
        assert "event_board_action" in etd.TEAM_SCOPED_TYPES
        assert "event_board_action" in etd.BOTH_TEAMS_TYPES
        assert etd.DEFAULT_TEAM_MESSAGE_TOGGLES["event_board_action"] is True
        assert etd.DEFAULT_TEAM_MESSAGE_PINGS["event_board_action"] is False

    def test_defaults_cover_every_routable_type(self):
        # Every type load_team_destinations can route must have a default.
        for t in etd.TEAM_SCOPED_TYPES + ("event_lead_change",):
            assert t in etd.DEFAULT_TEAM_MESSAGE_TOGGLES


# ── inherited defaults (event verbosity is the team baseline) ────────────────

class TestInheritedDefaults:
    def _event_cfg(self, **over):
        base = {
            "toggles": {
                "event_completion": True,
                "event_task_progress": True,
                "event_line": False,
                "event_blackout": True,
                "event_lead_change": False,
                "event_board_turn": True,
                # The group left roll prompts at their main-channel default
                # (off) — teams must NOT inherit that (team-channel-native).
                "event_board_roll_prompt": False,
            },
            "task_progress": "milestones",
        }
        base.update(over)
        return base

    def test_group_verbosity_becomes_team_baseline(self):
        inherited = etd.inherited_team_defaults(self._event_cfg())
        assert inherited["toggles"]["event_line"] is False
        assert inherited["toggles"]["event_lead_change"] is False
        assert inherited["toggles"]["event_completion"] is True
        assert inherited["task_progress"] == "milestones"

    def test_roll_prompt_never_inherited(self):
        inherited = etd.inherited_team_defaults(self._event_cfg())
        assert inherited["toggles"]["event_board_roll_prompt"] is True

    def test_none_config_falls_back_to_static_defaults(self):
        inherited = etd.inherited_team_defaults(None)
        assert inherited["toggles"] == etd.DEFAULT_TEAM_MESSAGE_TOGGLES
        assert inherited["task_progress"] == etd.DEFAULT_TEAM_TASK_PROGRESS

    def test_explicit_team_choice_beats_inheritance(self):
        inherited = etd.inherited_team_defaults(self._event_cfg())
        config = etd.effective_team_discord_config(
            '{"teams": {"5": {"toggles": {"event_line": true},'
            ' "task_progress": "all"}}}')
        toggles = etd.team_message_toggles(config, 5, inherited=inherited)
        assert toggles["event_line"] is True          # explicit override
        assert toggles["event_lead_change"] is False  # still inherited
        assert etd.team_task_progress_mode(config, 5, inherited=inherited) == "all"
        # A different team keeps the inherited baseline untouched.
        assert etd.team_task_progress_mode(config, 6, inherited=inherited) == "milestones"


# ── per-type @TeamRole pings ─────────────────────────────────────────────────

class TestTeamMessagePings:
    def test_defaults_quiet_for_noisy_types(self):
        config = etd.effective_team_discord_config(None)
        pings = etd.team_message_pings(config, 1)
        assert pings["event_task_progress"] is False
        assert pings["event_board_turn"] is False
        assert pings["event_completion"] is True
        assert pings["event_board_roll_prompt"] is True

    def test_explicit_ping_choice_wins_and_unknown_keys_dropped(self):
        config = etd.effective_team_discord_config(
            '{"teams": {"5": {"pings": {"event_task_progress": true,'
            ' "bogus_type": true}}}}')
        pings = etd.team_message_pings(config, 5)
        assert pings["event_task_progress"] is True
        assert "bogus_type" not in pings

    def test_every_toggle_type_has_a_ping_default(self):
        assert set(etd.DEFAULT_TEAM_MESSAGE_PINGS) == set(etd.DEFAULT_TEAM_MESSAGE_TOGGLES)


# ── LIVE_CHANNEL_STATUSES ────────────────────────────────────────────────────

class TestLiveChannelStatuses:
    """Which rows may be WRITTEN TO. Distinct from which rows the reconciler
    provisions — conflating the two blacked out a whole team channel for a
    fortnight (event 46, 2026-08-17 → 2026-09-01)."""

    def test_failed_rows_still_get_their_messages(self):
        # 'failed' means role/channel PROVISIONING failed — most often the
        # DropTracker role sitting below the team roles. It says nothing about
        # whether the bot can post, and the channel usually already exists.
        assert "failed" in etd.LIVE_CHANNEL_STATUSES

    def test_pending_and_synced_are_live(self):
        assert "pending" in etd.LIVE_CHANNEL_STATUSES
        assert "synced" in etd.LIVE_CHANNEL_STATUSES

    def test_channels_on_their_way_out_are_excluded(self):
        # The only genuine reason to stop writing: the channel is being torn
        # down (event ended / team removed).
        assert "delete_pending" not in etd.LIVE_CHANNEL_STATUSES


# ── mark_player_teams_dirty (claims re-sync team roles) ──────────────────────

class TestMarkPlayerTeamsDirty:
    """An RSN claim changes who should hold a team role, but is not a roster
    edit. Without this, players who registered after their team's last sync
    never got the role (event 196, 2026-12-02)."""

    def _db(self, monkeypatch):
        import types

        import sqlalchemy as sa
        from sqlalchemy.orm import declarative_base, sessionmaker

        Base = declarative_base()

        class Event(Base):
            __tablename__ = "web_events"
            id = sa.Column(sa.Integer, primary_key=True)
            status = sa.Column(sa.String(16))

        class EventTeamMember(Base):
            __tablename__ = "web_event_team_members"
            team_id = sa.Column(sa.Integer, primary_key=True)
            player_id = sa.Column(sa.Integer, primary_key=True)
            event_id = sa.Column(sa.Integer)

        class EventTeamDiscord(Base):
            __tablename__ = "web_event_team_discord"
            id = sa.Column(sa.Integer, primary_key=True)
            team_id = sa.Column(sa.Integer)
            members_dirty = sa.Column(sa.Boolean, default=False)

        engine = sa.create_engine("sqlite://")
        Base.metadata.create_all(engine)
        models = types.SimpleNamespace(Event=Event, EventTeamMember=EventTeamMember,
                                       EventTeamDiscord=EventTeamDiscord)
        monkeypatch.setitem(sys.modules, "db.models", models)
        s = sessionmaker(bind=engine)()
        s.add_all([
            Event(id=1, status="draft"), Event(id=2, status="past"),
            Event(id=3, status="active"),
            EventTeamMember(team_id=10, player_id=100, event_id=1),
            EventTeamMember(team_id=20, player_id=100, event_id=2),
            EventTeamMember(team_id=30, player_id=200, event_id=3),
            EventTeamDiscord(id=1, team_id=10, members_dirty=False),
            EventTeamDiscord(id=2, team_id=20, members_dirty=False),
            EventTeamDiscord(id=3, team_id=30, members_dirty=False),
        ])
        s.commit()
        return s, EventTeamDiscord

    def _dirty(self, s, model):
        s.expire_all()
        return {r.id for r in s.query(model).filter(model.members_dirty.is_(True))}

    def test_flags_only_live_events_of_that_player(self, monkeypatch):
        s, model = self._db(monkeypatch)
        assert etd.mark_player_teams_dirty(s, [100]) == 1
        s.commit()
        assert self._dirty(s, model) == {1}  # past event 2 and player 200 untouched

    def test_no_teams_is_a_no_op(self, monkeypatch):
        s, model = self._db(monkeypatch)
        assert etd.mark_player_teams_dirty(s, [999]) == 0
        assert etd.mark_player_teams_dirty(s, []) == 0
        assert etd.mark_player_teams_dirty(s, [None]) == 0
        assert self._dirty(s, model) == set()
