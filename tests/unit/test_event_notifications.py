"""Unit tests for the pure event-notification layer (Task 19):
channel-kind mapping / fallback resolution + embed content specs.

Loaded directly from the file path (like test_event_engine_matcher.py) so the
conftest sys.modules stubs for db/services never interfere — the module's
top-level imports are stdlib-only by design.
"""

import importlib.util
import os
import sys

import pytest

_MODULE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "services", "event_notifications.py",
)
_spec = importlib.util.spec_from_file_location("_event_notifications_under_test", _MODULE_PATH)
en = importlib.util.module_from_spec(_spec)
sys.modules["_event_notifications_under_test"] = en
_spec.loader.exec_module(en)

_lightning_spec = importlib.util.spec_from_file_location(
    "_event_lightning_notifications_ut",
    os.path.join(os.path.dirname(_MODULE_PATH), "event_lightning.py"))
_lightning = importlib.util.module_from_spec(_lightning_spec)
_lightning_spec.loader.exec_module(_lightning)


@pytest.fixture(autouse=True)
def _real_lightning(monkeypatch):
    """The spec builder imports it lazily; services is a stub package here."""
    monkeypatch.setitem(sys.modules, "services.event_lightning", _lightning)


ALL_TYPES = (
    "event_started", "event_ended",
    "event_window_opened", "event_window_closed",
    "event_completion",
    "event_line", "event_blackout", "event_lead_change", "event_pending",
    "event_activation_failed", "event_end_failed", "event_multi_clan_skipped",
    "event_recovery_notice",
    "event_signup_prompt", "event_task_progress",
    "event_board_turn", "event_pot", "event_board_roll_prompt",
    "event_board_action",
    "event_sweep_item", "event_sweep_group", "event_sweep_set",
    # Lifecycle reminders + SOTW/BOTW competition messages (web105a).
    "event_starting_soon", "event_ending_soon",
    "event_competition_bonus", "event_competition_milestone",
    # Conquest (web120a).
    "event_conquest_capture", "event_conquest_battle",
    "event_conquest_region", "event_conquest_summary",
    "event_conquest_alert", "event_conquest_news",
    # Lightning rounds (web194a).
    "event_lightning",
)


# ── channel-kind mapping ─────────────────────────────────────────────────────

class TestKindMapping:
    def test_spec_table(self):
        assert en.KIND_FOR_TYPE == {
            "event_started": "announcements",
            "event_ended": "announcements",
            # web82a — recurring-schedule window transitions.
            "event_window_opened": "announcements",
            "event_window_closed": "announcements",
            "event_completion": "completions",
            "event_line": "completions",
            "event_blackout": "completions",
            "event_lead_change": "leaderboard",
            "event_pending": "admin",
            "event_activation_failed": "admin",
            "event_end_failed": "admin",
            "event_multi_clan_skipped": "admin",
            "event_recovery_notice": "admin",
            "event_signup_prompt": "announcements",
            "event_pot": "announcements",
            "event_task_progress": "completions",
            "event_board_turn": "completions",
            "event_board_roll_prompt": "completions",
            "event_board_action": "completions",
            "event_sweep_item": "completions",
            "event_sweep_group": "completions",
            "event_sweep_set": "completions",
            # Lifecycle reminders + SOTW/BOTW competition messages (web105a).
            "event_starting_soon": "announcements",
            "event_ending_soon": "announcements",
            "event_competition_bonus": "completions",
            "event_competition_milestone": "completions",
            # Conquest (web120a): the map update is a standings post.
            "event_conquest_capture": "completions",
            "event_conquest_battle": "completions",
            "event_conquest_region": "completions",
            "event_conquest_summary": "leaderboard",
            "event_conquest_alert": "completions",
            "event_conquest_news": "leaderboard",
            "event_lightning": "announcements",
        }

    def test_all_families_covered(self):
        assert set(en.EVENT_NOTIFICATION_TYPES) == set(ALL_TYPES)

    def test_post_end_allowlist(self):
        # Once an event is "past" (scheduled OR manually cut short), the end
        # announcement must be the last player-facing message — only the end
        # post itself and the admin failure notices remain deliverable; the
        # sender skips everything else at send time.
        assert set(en.POST_END_ALLOWED_TYPES) == {
            "event_ended", "event_end_failed", "event_activation_failed",
            # t274: "ended while recovery was still running" / late arrivals.
            "event_recovery_notice",
        }
        assert set(en.POST_END_ALLOWED_TYPES) <= set(en.EVENT_NOTIFICATION_TYPES)


def _model_tuple(name):
    """A string tuple from db/models/events.py, read with ``ast`` (conftest
    stubs ``db`` as a MagicMock, so importing it would compare against a mock)."""
    import ast

    path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "db", "models", "events.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and getattr(node.targets[0], "id", None) == name):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in db/models/events.py")


class TestToggleKeyParity:
    def test_default_toggles_match_the_validated_keys(self):
        # PUT /events/{id}/discord rejects any toggle outside
        # EVENT_MESSAGE_TOGGLE_KEYS, and GET returns every default toggle —
        # so a default missing from the tuple makes EVERY event's messages
        # save 422 (web123a added event_conquest_alert/news to the defaults
        # only, and no event could save its Discord config).
        assert set(en.DEFAULT_MESSAGE_TOGGLES) == set(
            _model_tuple("EVENT_MESSAGE_TOGGLE_KEYS"))


# ── channel resolution + fallbacks ───────────────────────────────────────────

class TestResolveEventChannel:
    FULL = {
        "announcements": "100",
        "completions": "200",
        "leaderboard": "300",
        "admin": "400",
    }

    def test_direct_hits(self):
        assert en.resolve_event_channel(self.FULL, "event_started") == "100"
        assert en.resolve_event_channel(self.FULL, "event_ended") == "100"
        assert en.resolve_event_channel(self.FULL, "event_completion") == "200"
        assert en.resolve_event_channel(self.FULL, "event_line") == "200"
        assert en.resolve_event_channel(self.FULL, "event_blackout") == "200"
        assert en.resolve_event_channel(self.FULL, "event_lead_change") == "300"
        assert en.resolve_event_channel(self.FULL, "event_pending") == "400"
        assert en.resolve_event_channel(self.FULL, "event_activation_failed") == "400"

    def test_fallback_to_announcements(self):
        only_ann = {"announcements": "100"}
        for t in ("event_completion", "event_line",
                  "event_blackout", "event_lead_change", "event_pending",
                  "event_activation_failed"):
            assert en.resolve_event_channel(only_ann, t) == "100"

    def test_announcements_has_no_fallback(self):
        assert en.resolve_event_channel({"completions": "200"}, "event_started") is None

    def test_nothing_configured_skips_silently(self):
        for t in ALL_TYPES:
            assert en.resolve_event_channel({}, t) is None
            assert en.resolve_event_channel(None, t) is None

    def test_specific_kind_wins_over_announcements(self):
        both = {"announcements": "100", "admin": "400"}
        assert en.resolve_event_channel(both, "event_pending") == "400"

    def test_unknown_type_is_none(self):
        assert en.resolve_event_channel(self.FULL, "drop") is None

    def test_channel_id_coerced_to_string(self):
        assert en.resolve_event_channel({"announcements": 123}, "event_started") == "123"


# ── role pings (web_events.ping_config) ─────────────────────────────────────

class TestPingRoles:
    def test_unset_config_pings_nobody(self):
        assert en.event_ping_role_ids(None, "event_started") == []
        assert en.event_ping_role_ids("", "event_started") == []

    def test_corrupt_config_pings_nobody(self):
        assert en.event_ping_role_ids("not json", "event_started") == []
        assert en.event_ping_role_ids('["list"]', "event_started") == []
        assert en.event_ping_role_ids('{"event_started": "123"}', "event_started") == []

    def test_configured_key_returns_role_strings(self):
        raw = '{"event_started": ["111", 222], "event_ended": ["333"]}'
        assert en.event_ping_role_ids(raw, "event_started") == ["111", "222"]
        assert en.event_ping_role_ids(raw, "event_ended") == ["333"]
        # Types without a configured key stay silent.
        assert en.event_ping_role_ids(raw, "event_completion") == []

    def test_ping_content_mentions(self):
        assert en.ping_content(["1", "2"]) == "<@&1> <@&2>"
        assert en.ping_content([]) is None


class TestFormatGp:
    def test_plain_below_threshold(self):
        assert en.format_gp(0) == "0"
        assert en.format_gp(5000) == "5,000"
        assert en.format_gp(100_000) == "100,000"

    def test_abbreviated_above_threshold(self):
        assert en.format_gp(100_001) == "100.00K"
        assert en.format_gp(10_000_000) == "10.00M"
        assert en.format_gp(2_500_000_000) == "2.50B"

    def test_negative_and_non_numeric(self):
        assert en.format_gp(-10_000_000) == "-10.00M"
        assert en.format_gp("n/a") == "n/a"


# ── embed content specs ──────────────────────────────────────────────────────

def _spec(ntype, data=None, standings=None):
    base = {"event_id": 42, "event_name": "Summer Bingo"}
    base.update(data or {})
    return en.event_embed_spec(ntype, base, standings=standings)


class TestEmbedSpecs:
    def test_every_type_builds_a_titled_linked_spec(self):
        for t in ALL_TYPES:
            spec = _spec(t)
            assert isinstance(spec["title"], str) and spec["title"], t
            assert spec["url"] == "https://www.droptracker.io/events/42", t
            assert spec["author_name"] == "Summer Bingo", t
            assert isinstance(spec["fields"], list), t

    def test_activation_failed_card(self):
        spec = _spec("event_activation_failed", {
            "reason": "The event needs at least one team.",
            "starts_at": 1751700000,
        })
        assert "could not start" in spec["title"]
        assert "The event needs at least one team." in spec["description"]
        names = [f["name"] for f in spec["fields"]]
        assert "Scheduled start" in names
        assert "Fix it" in names

    def test_started_card(self):
        spec = _spec("event_started", {
            "description": "May the best team win",
            "starts_at": 1751700000, "ends_at": 1752300000, "team_count": 4,
        })
        assert "has started" in spec["title"]
        assert "May the best team win" in spec["description"]
        assert "https://www.droptracker.io/events/42" in spec["description"]
        names = [f["name"] for f in spec["fields"]]
        assert "Started" in names and "Ends" in names and "Teams" in names

    def test_ended_final_standings(self):
        spec = _spec("event_ended", standings=[
            {"name": "Red", "score": 30}, {"name": "Blue", "score": 20},
        ])
        assert "has ended" in spec["title"]
        standings = next(f for f in spec["fields"] if f["name"] == "Final standings")
        assert "\U0001F947" in standings["value"] and "**Red** — `30 pts`" in standings["value"]
        assert "\U0001F948" in standings["value"] and "Blue" in standings["value"]

    def test_completion_embed(self):
        spec = _spec("event_completion", {
            "task_label": "Get a whip", "team_name": "Red", "player_name": "Alpha One",
            "points": 10, "team_score": 30, "proof_url": "https://x/proof.png",
        })
        assert "Get a whip" in spec["title"]
        assert "**Red**" in spec["description"]
        fields = {f["name"]: f["value"] for f in spec["fields"]}
        assert fields["Points"] == "`+10`"
        assert fields["Team total"] == "`30 pts`"
        # No ledger-derived contributors were passed — falls back to the
        # single completer.
        assert fields["Completed by"] == "`Alpha One`"
        assert spec["thumbnail"] == "https://x/proof.png"

    def test_completion_contributors_list(self):
        spec = _spec("event_completion", {
            "task_label": "Get a whip", "team_name": "Red",
            "contributors": [
                {"player_name": "Alpha One", "quantity": 3},
                {"player_name": "Beta Two", "quantity": 12_000_000},
            ],
        })
        fields = {f["name"]: f["value"] for f in spec["fields"]}
        assert "Completed by" not in fields
        assert fields["Contributors"] == (
            "\U0001F947 `Alpha One` (3)\n\U0001F948 `Beta Two` (12.00M)")

    def test_completion_solo_contributor_collapses(self):
        # A single contributor is shown as "Completed by", not "Contributors".
        spec = _spec("event_completion", {
            "task_label": "Get a whip", "team_name": "Red",
            "contributors": [{"player_name": "Solo", "quantity": 1}],
        })
        fields = {f["name"]: f["value"] for f in spec["fields"]}
        assert fields["Completed by"] == "`Solo`"
        assert "Contributors" not in fields

    def test_completion_bingo_board_standing(self):
        spec = _spec("event_completion", {
            "task_label": "Any unique", "team_name": "Red", "points": 100,
            "team_score": 115, "tiles_completed": 7, "team_rank": 1, "team_count": 6,
        })
        fields = {f["name"]: f["value"] for f in spec["fields"]}
        assert fields["Total tiles completed"] == "`7`"
        assert fields["Total points earned"] == "`115 pts`"
        assert fields["Team position"] == "`#1/6 teams`"
        assert "Team total" not in fields  # bingo replaces the running total

    def test_completion_item_named_task_omits_received(self):
        spec = _spec("event_completion", {
            "task_label": "Twisted bow", "team_name": "Red",
            "received_item": "Twisted bow", "received_qty": 1,
            "contributed": 1, "target": 1,
        })
        assert "Received" not in {f["name"] for f in spec["fields"]}

    def test_progress_field_abbreviates_large_targets(self):
        spec = _spec("event_task_progress", {
            "task_label": "10M loot value", "team_name": "Red",
            "progress": 3_000_000, "target": 10_000_000,
        })
        fields = {f["name"]: f["value"] for f in spec["fields"]}
        assert fields["Progress"] == "`3.00M / 10.00M`"

    def test_progress_field_stays_exact_below_threshold(self):
        spec = _spec("event_task_progress", {
            "task_label": "5 whips", "team_name": "Red",
            "progress": 2, "target": 5,
        })
        fields = {f["name"]: f["value"] for f in spec["fields"]}
        assert fields["Progress"] == "`2 / 5`"

    def test_completion_zero_points_has_no_points_field(self):
        spec = _spec("event_completion", {"task_label": "Screenshot", "team_name": "Red"})
        assert "Points" not in {f["name"] for f in spec["fields"]}
        assert spec["thumbnail"] is None

    def test_completion_received_item_field(self):
        spec = _spec("event_completion", {
            "task_label": "Collect 100 Dragon bones", "team_name": "Red",
            "received_item": "Dragon bones", "received_qty": 3,
            "contributed": 3, "target": 100,
        })
        fields = {f["name"]: f["value"] for f in spec["fields"]}
        assert fields["Received"] == "**3× Dragon bones** (+3 of 100)"

    def test_completion_received_field_absent_for_non_item(self):
        spec = _spec("event_completion", {"task_label": "T", "team_name": "Red"})
        assert "Received" not in {f["name"] for f in spec["fields"]}

    def test_line_blackout(self):
        line = _spec("event_line", {"team_name": "Red", "bonus_points": 25})
        assert "line" in line["description"]
        assert {f["name"]: f["value"] for f in line["fields"]}["Bonus"] == "`+25 pts`"
        blackout = _spec("event_blackout", {"team_name": "Red", "bonus_points": 100})
        assert "BLACKOUT" in blackout["title"]
        assert {f["name"]: f["value"] for f in blackout["fields"]}["Bonus"] == "`+100 pts`"

    def test_lead_change_top3(self):
        spec = _spec("event_lead_change",
                     {"team_name": "Blue", "task_label": "Get a whip"},
                     standings=[{"name": "Blue", "score": 40},
                                {"name": "Red", "score": 30},
                                {"name": "Green", "score": 10}])
        assert "New leader" in spec["title"] and "Blue" in spec["title"]
        assert "Get a whip" in spec["description"]
        standings = next(f for f in spec["fields"] if f["name"] == "Standings")
        assert standings["value"].count("\n") == 2  # exactly three lines

    def test_pending_review_deep_link(self):
        spec = _spec("event_pending", {
            "task_label": "Screenshot task", "player_name": "Alpha One",
            "team_name": "Red", "review_url": "https://www.droptracker.io/groups/9/events/42",
            "proof_url": "https://x/p.png",
        })
        assert "awaiting review" in spec["title"]
        fields = {f["name"]: f["value"] for f in spec["fields"]}
        assert fields["Player"] == "`Alpha One`"
        assert fields["Team"] == "**Red**"
        assert "https://www.droptracker.io/groups/9/events/42" in fields["Review"]
        assert spec["thumbnail"] == "https://x/p.png"

    def test_pending_names_what_counted(self):
        spec = _spec("event_pending", {"task_label": "T", "matched_target": "Fire light"})
        fields = {f["name"]: f["value"] for f in spec["fields"]}
        assert fields["Counted"] == "**Fire light**"
        assert "Counted" not in {f["name"] for f in _spec("event_pending", {"task_label": "T"})["fields"]}

    def test_pending_falls_back_to_event_url(self):
        spec = _spec("event_pending", {"task_label": "T"})
        fields = {f["name"]: f["value"] for f in spec["fields"]}
        assert "https://www.droptracker.io/events/42" in fields["Review"]

    def test_team_id_placeholder_when_name_missing(self):
        spec = _spec("event_completion", {"task_label": "T", "team_id": 7})
        assert "Team 7" in spec["description"]

    def test_unknown_type_generic_card(self):
        spec = _spec("event_something_new")
        assert spec["title"] == "Summer Bingo"
        assert "https://www.droptracker.io/events/42" in (spec["description"] or "")


class TestLineLabels:
    def test_row_column_labels_are_one_indexed(self):
        assert en.line_label("line:r0") == "Row 1"
        assert en.line_label("line:r3") == "Row 4"
        assert en.line_label("line:c1") == "Column 2"
        assert en.line_label("line:c11") == "Column 12"

    def test_diagonals_and_blackout(self):
        assert en.line_label("line:d0") == "Diagonal ↘"
        assert en.line_label("line:d1") == "Diagonal ↙"
        assert en.line_label("blackout") == "Blackout"

    def test_unknown_shapes_fall_back_to_the_raw_note(self):
        assert en.line_label("line:zz") == "line:zz"
        assert en.line_label(None) == ""

    def test_lines_list_wins_over_legacy_single(self):
        assert en.line_bonus_lines({"lines": ["line:r0", "line:c2"],
                                    "line": "line:r0"}) == ["line:r0", "line:c2"]
        assert en.line_bonus_lines({"line": "line:r0"}) == ["line:r0"]
        assert en.line_bonus_lines({}) == []

    def test_summary_single_names_the_line(self):
        text = en.line_bonus_summary({"lines": ["line:r1"]})
        assert text == "completed a full line — **Row 2**"

    def test_summary_multi_counts_and_names(self):
        text = en.line_bonus_summary({"lines": ["line:r0", "line:c0", "line:d0"]})
        assert text.startswith("completed **3** full lines at once — ")
        assert "**Row 1**" in text and "**Column 1**" in text and "**Diagonal ↘**" in text

    def test_summary_legacy_payload_keeps_old_wording(self):
        assert en.line_bonus_summary({}) == "completed a full line"


class TestCoalescedLineSpec:
    def test_multi_line_spec_names_every_line(self):
        spec = _spec("event_line", {
            "team_name": "Red", "bonus_points": 20,
            "lines": ["line:r0", "line:c4"],
        })
        assert "**2** full lines at once" in spec["description"]
        assert "**Row 1**" in spec["description"]
        assert "**Column 5**" in spec["description"]
        assert {f["name"]: f["value"] for f in spec["fields"]}["Bonus"] == "`+20 pts`"

    def test_single_line_spec_names_the_line(self):
        spec = _spec("event_line", {
            "team_name": "Red", "bonus_points": 10, "line": "line:d1",
        })
        assert "**Diagonal ↙**" in spec["description"]


class TestPointsBasedReceived:
    def test_point_task_shows_item_name_and_points(self):
        # A single Bandos chestplate worth 2 points toward "10 Godwars
        # Points" must NOT render as "2× Bandos chestplate".
        spec = _spec("event_completion", {
            "task_label": "10 Godwars Points", "team_name": "Green",
            "points_based": True, "received_item": "Bandos chestplate",
            "received_qty": 2, "contributed": 2, "target": 10,
        })
        fields = {f["name"]: f["value"] for f in spec["fields"]}
        assert fields["Received"] == "**Bandos chestplate** (+2 of 10 pts)"

    def test_item_count_tasks_keep_the_multiplier(self):
        spec = _spec("event_completion", {
            "task_label": "Collect 100 Dragon bones", "team_name": "Green",
            "received_item": "Dragon bones",
            "received_qty": 3, "contributed": 3, "target": 100,
        })
        fields = {f["name"]: f["value"] for f in spec["fields"]}
        assert fields["Received"] == "**3× Dragon bones** (+3 of 100)"

    def test_points_based_contributor_quantities_are_labelled(self):
        spec = _spec("event_completion", {
            "task_label": "10 Godwars Points", "team_name": "Green",
            "points_based": True,
            "contributors": [
                {"player_name": "Iron_Slora", "quantity": 8},
                {"player_name": "Last Paul", "quantity": 2},
            ],
        })
        contrib = {f["name"]: f["value"] for f in spec["fields"]}["Contributors"]
        assert "(8 pts)" in contrib and "(2 pts)" in contrib


class TestContributorListStyles:
    def _contributors(self, n):
        return [{"player_name": f"P{i}", "quantity": n - i} for i in range(n)]

    def test_five_or_fewer_get_one_row_each(self):
        spec = _spec("event_completion", {
            "task_label": "T", "team_name": "Red",
            "contributors": self._contributors(5),
        })
        contrib = {f["name"]: f["value"] for f in spec["fields"]}["Contributors"]
        assert contrib.count("\n") == 4  # five rows
        assert contrib.startswith("\U0001F947 ")

    def test_more_than_five_fall_back_to_the_compact_list(self):
        spec = _spec("event_completion", {
            "task_label": "T", "team_name": "Red",
            "contributors": self._contributors(6),
        })
        contrib = {f["name"]: f["value"] for f in spec["fields"]}["Contributors"]
        assert "\n" not in contrib
        assert contrib.count("`P") == 6
        assert "\U0001F947" not in contrib


class TestBoardTurnEmbed2026:
    """Legacy embed twin of the 2026-09 layout tokens: the roll-less turns
    and the extra lines say the same thing as the V2 layout."""

    def test_dice_turn_appends_the_extra_lines(self):
        spec = _spec("event_board_turn", {
            "team_name": "Reds", "dice": [6], "tile_from": 0, "tile_to": 4, "turn": 1,
            "next_task_label": "Zulrah x5",
            "required_line": "⛔ Stopped at required tile `4` — it must be "
                             "completed before moving on."})
        assert spec["title"].endswith("rolled the dice")
        assert "required tile `4`" in spec["description"]
        assert any(f["name"] == "Next task" for f in spec["fields"])

    def test_earned_ladder_turn(self):
        spec = _spec("event_board_turn", {
            "team_name": "Reds", "dice": [], "tile_from": 3, "tile_to": 7,
            "jump": {"kind": "ladder", "from": 3, "to": 7},
            "jump_line": "\U0001FA9C Climbed a ladder from tile `3` to tile `7`!"})
        assert "climbed a ladder" in spec["title"]
        assert "`3` → `7`" in spec["description"]

    def test_win_by_the_finish_task(self):
        spec = _spec("event_board_turn", {
            "team_name": "Reds", "dice": [], "won": True, "won_by_task": True})
        assert "reached the finish" in spec["title"]
        assert "completed the final tile's task" in spec["description"]


class TestSignupPromptCloseTime:
    """Bug #254: the post must say when sign-ups close (the start unless late
    sign-ups are on), not when the event ends."""

    def test_uses_signup_close_at(self):
        spec = _spec("event_signup_prompt",
                     {"ends_at": 1796014740, "signup_close_at": 1795669200})
        values = " ".join(str(f.get("value")) for f in spec.get("fields", []))
        assert "1795669200" in values and "1796014740" not in values

    def test_legacy_payload_falls_back_to_ends_at(self):
        spec = _spec("event_signup_prompt", {"ends_at": 1796014740})
        values = " ".join(str(f.get("value")) for f in spec.get("fields", []))
        assert "1796014740" in values


# --------------------------------------------------------------------------- #
# Awaiting-review fallback (2026-11-22): an event with no Admin/Announcements
# channel sends its event_pending cards to the host clan's review channel.
# --------------------------------------------------------------------------- #
class TestPendingReviewFallback:
    from types import SimpleNamespace as _NS

    @staticmethod
    def _call(event, value, monkeypatch):
        import utils.group_config as gc

        monkeypatch.setattr(gc, "get", lambda s, gid, key, default=None:
                            value if key == "channel_id_to_post_manual_review" else default)
        return en.pending_review_fallback_channel(object(), event)

    def test_host_clan_review_channel_is_used(self, monkeypatch):
        event = self._NS(group_id=190, message_config=None)
        assert self._call(event, "1569018156968714321", monkeypatch) == "1569018156968714321"

    def test_no_host_clan_no_fallback(self, monkeypatch):
        assert self._call(self._NS(group_id=None, message_config=None), "1", monkeypatch) is None

    def test_no_or_junk_channel_no_fallback(self, monkeypatch):
        event = self._NS(group_id=190, message_config=None)
        assert self._call(event, None, monkeypatch) is None
        assert self._call(event, "general", monkeypatch) is None

    def test_muted_review_pings_stay_muted(self, monkeypatch):
        import json

        event = self._NS(group_id=190, message_config=json.dumps(
            {"toggles": {"event_pending": False}}))
        assert self._call(event, "1569018156968714321", monkeypatch) is None
