"""Safe deaths are not announced unless a group asks for them.

Dying in Castle Wars, a raid wipe or your own house costs nothing, and a feed
full of those buries the deaths people care about. Dink filters them per-user
with ``deathIgnoreSafe``; this is the group-wide equivalent. Three things have
to hold, and all three are asserted here:

1. "is this death safe?" prefers the client's verdict and falls back to the
   region — but never guesses "safe" when it has neither, because that would
   silently swallow a real death;
2. the default is to withhold safe deaths, and each sort (raids, entry mode
   raids, Gauntlet, minigames, the rest) has a switch that turns it back on;
3. nothing here can reach a member's own submission DM.
"""

from unittest.mock import MagicMock, patch

import pytest

from db.death_filter import (
    ACTIVITY_CONFIG_KEYS,
    ACTIVITY_LABELS,
    HARDCORE_CONFIG_KEY,
    MIN_VALUE_CONFIG_KEY,
    SAFE_DEATH_CONFIG_KEY,
    SAFE_KIND_CONFIG_KEYS,
    SAFE_KIND_LABELS,
    death_skip_reason,
    is_safe_death,
    parse_flag,
)

# Region ids used below, so a renumbering shows up here rather than silently
# reclassifying every death.
CASTLE_WARS = 9520
CHAMBERS_OF_XERIC = 12889
INFERNO = 9043
FIGHT_CAVES = 9551
VORKATH = 9023
LMS_DESERTED_ISLAND = 13659
PK_TUTOR_ARENA = 10588
TOMBS = 15186
GAUNTLET = 7512
OWN_HOUSE = 7257

RAIDS_KEY = SAFE_KIND_CONFIG_KEYS["raid"]
MINIGAMES_KEY = SAFE_KIND_CONFIG_KEYS["minigame"]


@pytest.fixture
def group_config(monkeypatch):
    """Stub ``group_config.get`` with a ``{(group_id, key): value}`` map."""
    from utils import group_config as gc

    store: dict = {}

    def _get(_session, group_id, key, default=None):
        return store.get((group_id, key), default)

    monkeypatch.setattr(gc, "get", _get)
    return store


class TestParseFlag:
    @pytest.mark.parametrize("value", [True, "true", "True", " TRUE ", "1", 1, "yes"])
    def test_truthy_forms(self, value):
        assert parse_flag(value) is True

    @pytest.mark.parametrize("value", [False, "false", "False", "0", 0, "no"])
    def test_falsy_forms(self, value):
        assert parse_flag(value) is False

    @pytest.mark.parametrize("value", [None, "", "N/A", "maybe", "  "])
    def test_absent_is_neither(self, value):
        # The distinction that matters: a field the plugin had no value for
        # ("N/A") must not read as False, or an old client's death would be
        # treated as a confirmed dangerous one.
        assert parse_flag(value) is None


class TestIsSafeDeath:
    def test_client_verdict_wins(self):
        # The client can see account type and Pest Control; the server cannot.
        # A hardcore ironman dying in a raid is a real death, and only the
        # plugin knows that — so its "false" overrides the safe region.
        assert is_safe_death({"is_safe_death": "false", "region_id": CHAMBERS_OF_XERIC}) is False
        assert is_safe_death({"is_safe_death": "true", "region_id": VORKATH}) is True

    def test_falls_back_to_the_region_when_the_flag_is_missing(self):
        # A pre-6.0 client sends region_id and no verdict.
        assert is_safe_death({"region_id": CASTLE_WARS}) is True
        assert is_safe_death({"region_id": VORKATH}) is False

    def test_na_is_treated_as_missing_not_as_false(self):
        assert is_safe_death({"is_safe_death": "N/A", "region_id": CASTLE_WARS}) is True

    def test_a_death_with_no_signal_at_all_is_dangerous(self):
        # Nothing known about it, so it gets announced. Guessing "safe" here
        # would drop real deaths on the floor.
        assert is_safe_death({}) is False
        assert is_safe_death({"region_id": "N/A"}) is False

    @pytest.mark.parametrize("region_id", [INFERNO, FIGHT_CAVES])
    def test_inferno_and_fight_caves_are_never_treated_as_safe(self, region_id):
        # Mechanically safe, but losing the run is the whole point of the post.
        # This is Dink's default deathSafeExceptions, baked in; a group that
        # disagrees blacklists the region instead.
        assert is_safe_death({"region_id": region_id}) is False


class TestDeathSkipReason:
    SAFE = {"is_safe_death": "true", "region_id": CASTLE_WARS, "region_name": "Castle Wars"}
    DANGEROUS = {"is_safe_death": "false", "region_id": VORKATH, "region_name": "Ungael"}

    def test_safe_deaths_are_withheld_by_default(self, group_config):
        reason = death_skip_reason(None, 303, "death", self.SAFE)
        assert reason == "minigame death (Castle Wars)"

    def test_a_group_can_turn_them_back_on(self, group_config):
        group_config[(303, MINIGAMES_KEY)] = "true"
        assert death_skip_reason(None, 303, "death", self.SAFE) is None

    def test_dangerous_deaths_are_never_withheld(self, group_config):
        assert death_skip_reason(None, 303, "death", self.DANGEROUS) is None

    def test_seasonal_deaths_read_the_seasonal_key(self, group_config):
        # A group can want safe deaths on Leagues and not on the main game.
        group_config[(303, f"seasonal_{MINIGAMES_KEY}")] = "true"
        seasonal = {**self.SAFE, "world_type": "seasonal"}
        assert death_skip_reason(None, 303, "death", seasonal) is None
        # …and the main-game key is untouched by that.
        assert death_skip_reason(None, 303, "death", self.SAFE) is not None

    def test_personal_dms_are_out_of_scope(self, group_config):
        # A group's settings must never reach a member's own submission DM.
        assert death_skip_reason(None, 303, "dm_death", self.SAFE) is None

    def test_other_notification_types_are_untouched(self, group_config):
        assert death_skip_reason(None, 303, "drop", self.SAFE) is None
        assert death_skip_reason(None, 303, "clog", self.SAFE) is None

    def test_no_group_means_no_filtering(self, group_config):
        assert death_skip_reason(None, None, "death", self.SAFE) is None

    def test_reason_omits_the_place_when_unknown(self, group_config):
        assert death_skip_reason(None, 303, "death", {"is_safe_death": True}) == "safe death"

    def test_a_config_fault_applies_the_default(self, monkeypatch, group_config):
        # Not fail-open: the alternative is that a database blip floods every
        # group's feed with exactly the deaths they configured away.
        from utils import group_config as gc

        def _boom(*_a, **_k):
            raise RuntimeError("database went away")

        monkeypatch.setattr(gc, "get", _boom)
        assert death_skip_reason(None, 303, "death", self.SAFE) is not None
        # A dangerous death is still sent — the config is never even consulted.
        assert death_skip_reason(None, 303, "death", self.DANGEROUS) is None

    def test_old_client_safe_death_is_still_withheld(self, group_config):
        # No is_safe_death field at all: the region fallback is what stops a
        # pre-6.0 member's Castle Wars deaths escaping the group's setting.
        assert death_skip_reason(None, 303, "death", {"region_id": CASTLE_WARS}) is not None


class TestActivitySwitches:
    """LMS and the PK tutor have switches of their own, decided by region."""

    LMS = {"is_safe_death": "true", "region_id": LMS_DESERTED_ISLAND, "region_name": "LMS - Deserted Island"}
    # Clients before 6.1.5 flag a hardcore account's LMS death as dangerous.
    LMS_HARDCORE = {"is_safe_death": "false", "region_id": LMS_DESERTED_ISLAND}
    PK_TUTOR = {"is_safe_death": "false", "region_id": PK_TUTOR_ARENA, "source": "Pete Kayer"}

    def test_both_are_withheld_by_default(self, group_config):
        assert death_skip_reason(None, 303, "death", self.LMS) == "Last Man Standing death"
        assert death_skip_reason(None, 303, "death", self.PK_TUTOR) == "PK tutor death"

    def test_the_client_verdict_does_not_matter(self, group_config):
        # The hardcore LMS death and every PK tutor death arrive flagged
        # dangerous, which used to carry them past "safe deaths off".
        assert death_skip_reason(None, 303, "death", self.LMS_HARDCORE) is not None
        assert death_skip_reason(None, 303, "death", {"region_id": str(PK_TUTOR_ARENA)}) is not None

    def test_the_other_switches_do_not_bring_lms_back(self, group_config):
        # The case that prompted this: raid wipes wanted, LMS not.
        for key in SAFE_KIND_CONFIG_KEYS.values():
            group_config[(303, key)] = "1"
        assert death_skip_reason(None, 303, "death", self.LMS) is not None
        assert death_skip_reason(None, 303, "death", self.PK_TUTOR) is not None
        raid_wipe = {"is_safe_death": "true", "region_id": CHAMBERS_OF_XERIC}
        assert death_skip_reason(None, 303, "death", raid_wipe) is None

    def test_each_switch_turns_its_own_activity_on(self, group_config):
        group_config[(303, ACTIVITY_CONFIG_KEYS["lms"])] = "1"
        assert death_skip_reason(None, 303, "death", self.LMS) is None
        assert death_skip_reason(None, 303, "death", self.LMS_HARDCORE) is None
        assert death_skip_reason(None, 303, "death", self.PK_TUTOR) is not None

        group_config[(303, ACTIVITY_CONFIG_KEYS["pk_tutor"])] = "true"
        assert death_skip_reason(None, 303, "death", self.PK_TUTOR) is None

    def test_seasonal_deaths_read_the_seasonal_key(self, group_config):
        group_config[(303, f"seasonal_{ACTIVITY_CONFIG_KEYS['lms']}")] = "1"
        assert death_skip_reason(None, 303, "death", {**self.LMS, "world_type": "seasonal"}) is None
        assert death_skip_reason(None, 303, "death", self.LMS) is not None

    def test_dms_are_still_out_of_scope(self, group_config):
        assert death_skip_reason(None, 303, "dm_death", self.PK_TUTOR) is None

    def test_a_config_fault_applies_the_default(self, monkeypatch, group_config):
        from utils import group_config as gc

        def _boom(*_a, **_k):
            raise RuntimeError("database went away")

        monkeypatch.setattr(gc, "get", _boom)
        assert death_skip_reason(None, 303, "death", self.PK_TUTOR) is not None

    def test_every_activity_has_a_label(self):
        assert set(ACTIVITY_LABELS) == set(ACTIVITY_CONFIG_KEYS)


# ── The chokepoint ──────────────────────────────────────────────────────────

class TestCreateNotificationHonoursSafeDeaths:
    """The gate as the death processor actually hits it."""

    @pytest.fixture
    def common(self):
        import data.submissions.common as common

        return common

    async def _create(self, common, reason, *, notification_type="death"):
        db = MagicMock()
        with patch.object(common, "group_has_notification_channel", return_value=True), \
             patch.object(common, "player_hidden_for_group", return_value=False), \
             patch.object(common, "notification_blacklisted", return_value=None), \
             patch.object(common, "safe_death_filtered", return_value=reason), \
             patch.object(common, "NotificationQueue", MagicMock()):
            common.stored_notifications = {}
            result = await common.create_notification(
                notification_type,
                77,
                {"is_safe_death": True, "region_id": CASTLE_WARS},
                303,
                existing_session=db,
            )
        return result, db

    async def test_a_withheld_safe_death_enqueues_nothing(self, common):
        result, db = await self._create(common, "safe death (Castle Wars)")
        assert result is None
        db.add.assert_not_called()

    async def test_a_dangerous_death_still_enqueues(self, common):
        _, db = await self._create(common, None)
        assert db.add.called

    async def test_the_real_rule_is_wired_in_not_just_the_patch(self, common, group_config):
        # Guards the wiring itself: patch only the blacklist and let the real
        # safe-death filter run, so removing the call from create_notification
        # fails here rather than passing on a mocked return value.
        db = MagicMock()
        with patch.object(common, "group_has_notification_channel", return_value=True), \
             patch.object(common, "player_hidden_for_group", return_value=False), \
             patch.object(common, "notification_blacklisted", return_value=None), \
             patch.object(common, "NotificationQueue", MagicMock()):
            common.stored_notifications = {}
            result = await common.create_notification(
                "death", 77, {"is_safe_death": "true", "region_id": CASTLE_WARS},
                303, existing_session=db,
            )
        assert result is None
        db.add.assert_not_called()


class TestMinimumValueLost:
    """death_minimum_value (suggestion #289): free deaths stay out of the feed."""

    WILDY = {"is_safe_death": "false", "region_id": 12345, "region_name": "Wilderness", "value_lost": "0"}
    DRAGON = {"is_safe_death": "false", "region_id": VORKATH, "region_name": "Ungael", "value_lost": "3026815"}

    def test_unset_posts_every_death(self, group_config):
        assert death_skip_reason(None, 463, "death", self.WILDY) is None

    def test_a_cheap_death_is_withheld_with_a_readable_reason(self, group_config):
        group_config[(463, MIN_VALUE_CONFIG_KEY)] = "100000"
        assert death_skip_reason(None, 463, "death", self.WILDY) == (
            "lost 0 GP, below the 100,000 minimum")

    def test_a_death_at_or_above_it_is_posted(self, group_config):
        group_config[(463, MIN_VALUE_CONFIG_KEY)] = "100000"
        assert death_skip_reason(None, 463, "death", self.DRAGON) is None
        assert death_skip_reason(None, 463, "death", {**self.WILDY, "value_lost": "100000"}) is None

    def test_an_unknown_value_is_posted(self, group_config):
        group_config[(463, MIN_VALUE_CONFIG_KEY)] = "100000"
        for missing in (None, "N/A", ""):
            assert death_skip_reason(None, 463, "death", {**self.WILDY, "value_lost": missing}) is None

    def test_zero_and_junk_settings_mean_no_minimum(self, group_config):
        for raw in ("0", "", "abc", "-5"):
            group_config[(463, MIN_VALUE_CONFIG_KEY)] = raw
            assert death_skip_reason(None, 463, "death", self.WILDY) is None

    def test_it_never_judges_a_safe_death(self, group_config):
        # They always lose 0 GP, so any minimum used to cancel the switch.
        group_config[(463, MIN_VALUE_CONFIG_KEY)] = "25000"
        raid = {"is_safe_death": "true", "region_id": CHAMBERS_OF_XERIC, "value_lost": "0"}
        assert death_skip_reason(None, 463, "death", raid) == "raid death"
        group_config[(463, RAIDS_KEY)] = "1"
        assert death_skip_reason(None, 463, "death", raid) is None
        # A free death in the open world is still what it is for.
        assert death_skip_reason(None, 463, "death", self.WILDY) is not None

    def test_activity_switches_decide_alone(self, group_config):
        group_config[(463, ACTIVITY_CONFIG_KEYS["lms"])] = "true"
        group_config[(463, MIN_VALUE_CONFIG_KEY)] = "1000"
        lms = {"is_safe_death": "true", "region_id": LMS_DESERTED_ISLAND, "value_lost": "0"}
        assert death_skip_reason(None, 463, "death", lms) is None

    def test_seasonal_reads_its_own_minimum(self, group_config):
        group_config[(463, MIN_VALUE_CONFIG_KEY)] = "100000"
        seasonal = {**self.WILDY, "world_type": "seasonal"}
        assert death_skip_reason(None, 463, "death", seasonal) is None
        group_config[(463, f"seasonal_{MIN_VALUE_CONFIG_KEY}")] = "5"
        assert death_skip_reason(None, 463, "death", seasonal) is not None


class TestSafeKindSwitches:
    """Suggestion #313: one switch per sort of safe death."""

    KINDS = {
        "raid": {"region_id": TOMBS},
        "raid_entry": {"region_id": TOMBS, "death_kind": "raid_entry"},
        "gauntlet": {"region_id": GAUNTLET},
        "minigame": {"region_id": CASTLE_WARS},
        "other": {"region_id": OWN_HOUSE},
    }

    @pytest.mark.parametrize("kind", KINDS)
    def test_each_switch_opens_its_own_sort_and_nothing_else(self, group_config, kind):
        group_config[(303, SAFE_KIND_CONFIG_KEYS[kind])] = "1"
        posted = {k for k, d in self.KINDS.items()
                  if death_skip_reason(None, 303, "death", {"is_safe_death": "true", **d}) is None}
        assert posted == {kind}

    def test_a_place_only_the_client_knew_was_safe_is_other(self, group_config):
        death = {"is_safe_death": "true", "region_id": VORKATH}
        assert death_skip_reason(None, 303, "death", death) == "safe death"
        group_config[(303, SAFE_DEATH_CONFIG_KEY)] = "1"
        assert death_skip_reason(None, 303, "death", death) is None

    def test_every_kind_has_a_key_and_a_label(self):
        assert set(SAFE_KIND_CONFIG_KEYS) == set(SAFE_KIND_LABELS) == set(self.KINDS)


class TestHardcoreLosses:
    """A lost status or group life posts whatever the other settings say."""

    LOSS = {"is_safe_death": "false", "costs_hardcore": True, "death_kind": "raid",
            "region_id": TOMBS, "value_lost": "0"}

    def test_posted_by_default_even_below_the_minimum(self, group_config):
        group_config[(303, MIN_VALUE_CONFIG_KEY)] = "1000000"
        assert death_skip_reason(None, 303, "death", self.LOSS) is None
        assert death_skip_reason(None, 303, "death", {
            "costs_hardcore": True, "region_id": VORKATH, "value_lost": "5"}) is None

    def test_switched_off_it_follows_everyone_elses_rules(self, group_config):
        group_config[(303, HARDCORE_CONFIG_KEY)] = "0"
        assert death_skip_reason(None, 303, "death", self.LOSS) == "raid death"
        group_config[(303, RAIDS_KEY)] = "1"
        assert death_skip_reason(None, 303, "death", self.LOSS) is None

    def test_an_older_client_calling_a_raid_dangerous_means_hardcore(self, group_config):
        old = {"is_safe_death": "false", "region_id": TOMBS, "value_lost": "9"}
        group_config[(303, MIN_VALUE_CONFIG_KEY)] = "1000"
        assert death_skip_reason(None, 303, "death", old) is None
        group_config[(303, HARDCORE_CONFIG_KEY)] = "0"
        assert death_skip_reason(None, 303, "death", old) == "raid death"

    def test_an_ordinary_dangerous_death_is_not_a_hardcore_loss(self, group_config):
        group_config[(303, MIN_VALUE_CONFIG_KEY)] = "1000"
        death = {"is_safe_death": "false", "costs_hardcore": False, "region_id": VORKATH, "value_lost": "5"}
        assert death_skip_reason(None, 303, "death", death) is not None

    def test_lms_keeps_its_own_switch(self, group_config):
        assert death_skip_reason(None, 303, "death", {
            "is_safe_death": "false", "region_id": LMS_DESERTED_ISLAND}) is not None
