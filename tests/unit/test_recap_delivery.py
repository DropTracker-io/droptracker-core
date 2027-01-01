"""Recap delivery timing and audience rules (services/recap_delivery.py).

The pure half — who is owed a card and when it may be sent. Both halves of that
have a failure mode worth a test rather than a comment:

* a send scheduled before its month closes produces a card for a month that is
  still running, which is the one mistake a recap cannot walk back;
* an entitlement rule that drifts either spams people who never asked, or
  silently denies someone the one card they were owed.

Loaded from the file path so the conftest ``services`` stub doesn't shadow it.
"""

import asyncio
import importlib.util
import os
import sys
from datetime import datetime, timedelta, timezone

_MODULE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "services", "recap_delivery.py",
)
_spec = importlib.util.spec_from_file_location("_recap_delivery_under_test", _MODULE_PATH)
delivery = importlib.util.module_from_spec(_spec)
sys.modules["_recap_delivery_under_test"] = delivery
_spec.loader.exec_module(delivery)


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


class TestPeriodSelection:
    def test_january_run_sends_decembers_card(self):
        assert delivery.last_completed_month(_utc(2027, 1, 1, 0, 30)) == "2026-12"

    def test_mid_month_run_still_targets_last_month(self):
        assert delivery.last_completed_month(_utc(2026, 7, 31, 12)) == "2026-06"

    def test_month_close_is_midnight_utc_on_the_first(self):
        assert delivery.month_close_utc("2026-06") == _utc(2026, 7, 1)

    def test_december_closes_into_the_new_year(self):
        assert delivery.month_close_utc("2026-12") == _utc(2027, 1, 1)


class TestDueTime:
    def test_utc_group_at_midnight_sends_at_the_close(self):
        assert delivery.due_at_utc("2026-06", "UTC", 0) == _utc(2026, 7, 1)

    def test_no_timezone_is_treated_as_utc(self):
        assert delivery.due_at_utc("2026-06", None, 9) == _utc(2026, 7, 1, 9)

    def test_zone_behind_utc_sends_later_in_utc_terms(self):
        # 09:00 in New York on 1 July is 13:00 UTC (EDT).
        assert delivery.due_at_utc("2026-06", "America/New_York", 9) == _utc(2026, 7, 1, 13)

    def test_zone_ahead_of_utc_is_clamped_to_the_month_close(self):
        # Auckland's local midnight on the 1st is 11:00 UTC on the 31st — a
        # moment when June has not finished and the card cannot be built.
        due = delivery.due_at_utc("2026-06", "Pacific/Auckland", 0)
        assert due == _utc(2026, 7, 1)
        assert due >= delivery.month_close_utc("2026-06")

    def test_zone_ahead_of_utc_keeps_a_later_hour(self):
        # 18:00 in Auckland is 06:00 UTC — after the close, so it stands.
        assert delivery.due_at_utc("2026-06", "Pacific/Auckland", 18) == _utc(2026, 7, 1, 6)

    def test_unknown_zone_falls_back_to_utc_rather_than_raising(self):
        assert delivery.due_at_utc("2026-06", "Mars/Olympus_Mons", 3) == _utc(2026, 7, 1, 3)

    def test_hour_is_clamped_into_range(self):
        assert delivery.due_at_utc("2026-06", "UTC", 99) == _utc(2026, 7, 1, 23)
        assert delivery.due_at_utc("2026-06", "UTC", -5) == _utc(2026, 7, 1)


class TestIsDue:
    def test_not_due_before_the_hour(self):
        assert not delivery.is_due(_utc(2026, 7, 1, 8), "2026-06", "UTC", 9)

    def test_due_at_the_hour(self):
        assert delivery.is_due(_utc(2026, 7, 1, 9), "2026-06", "UTC", 9)

    def test_still_due_inside_the_catch_up_window(self):
        # The bot being down on the 1st shouldn't cost a clan its card.
        assert delivery.is_due(_utc(2026, 7, 3, 9), "2026-06", "UTC", 9)

    def test_not_due_once_the_window_has_passed(self):
        # A "recap" arriving on the 20th is a surprise, not a recap.
        assert not delivery.is_due(_utc(2026, 7, 20, 9), "2026-06", "UTC", 9)

    def test_naive_now_is_assumed_utc(self):
        naive = datetime(2026, 7, 1, 9)
        assert delivery.is_due(naive, "2026-06", "UTC", 9)

    def test_grace_window_is_configurable(self):
        late = _utc(2026, 7, 1, 9) + timedelta(days=5)
        assert not delivery.is_due(late, "2026-06", "UTC", 9)
        assert delivery.is_due(late, "2026-06", "UTC", 9, grace_days=7)


class TestDefaultHour:
    def test_default_is_midday_not_the_month_boundary(self):
        # 00:00 UTC is when the month closes, and the middle of the night across
        # Europe and the Americas — a recap nobody sees until it's buried.
        assert delivery.DEFAULT_POST_HOUR == 12

    def test_default_lands_at_midday_for_a_utc_subject(self):
        assert delivery.due_at_utc("2026-07", None, delivery.DEFAULT_POST_HOUR) == _utc(
            2026, 8, 1, 12
        )

    def test_default_lands_at_local_midday_behind_utc(self):
        # Noon in Los Angeles on 1 August is 19:00 UTC (PDT).
        assert delivery.due_at_utc(
            "2026-07", "America/Los_Angeles", delivery.DEFAULT_POST_HOUR
        ) == _utc(2026, 8, 1, 19)

    def test_far_ahead_of_utc_is_clamped_into_the_afternoon_not_the_night(self):
        # Kiritimati (UTC+14) noon on the 1st is 22:00 UTC on the 31st — before
        # the month closes — so it clamps to the close, which is 14:00 local.
        due = delivery.due_at_utc("2026-07", "Pacific/Kiritimati", delivery.DEFAULT_POST_HOUR)
        assert due == delivery.month_close_utc("2026-07")
        from zoneinfo import ZoneInfo

        assert due.astimezone(ZoneInfo("Pacific/Kiritimati")).hour == 14


class TestBestAccount:
    def test_picks_the_biggest_month(self):
        assert delivery.pick_best_account([(1, 50), (2, 900), (3, 100)]) == 2

    def test_ties_break_on_the_lower_id_so_reruns_agree(self):
        assert delivery.pick_best_account([(9, 100), (4, 100)]) == 4

    def test_zero_loot_accounts_are_still_candidates(self):
        # Someone whose only tracked account had a quiet month still gets a card.
        assert delivery.pick_best_account([(7, 0)]) == 7

    def test_no_accounts_means_no_card(self):
        assert delivery.pick_best_account([]) is None

    def test_none_loot_is_treated_as_zero(self):
        assert delivery.pick_best_account([(1, None), (2, 5)]) == 2


class TestAccountChoice:
    """`recap_accounts` — which of a multi-account user's accounts get a card."""

    ACCOUNTS = [(1, 50), (2, 900), (3, 100)]

    def test_no_preference_is_the_old_behaviour(self):
        assert delivery.select_recap_accounts("", self.ACCOUNTS) == [2]
        assert delivery.select_recap_accounts(None, self.ACCOUNTS) == [2]

    def test_a_named_account_overrides_the_biggest_month(self):
        assert delivery.select_recap_accounts("1", self.ACCOUNTS) == [1]

    def test_all_sends_one_card_per_account_biggest_first(self):
        assert delivery.select_recap_accounts("all", self.ACCOUNTS) == [2, 3, 1]

    def test_all_is_case_insensitive(self):
        assert delivery.select_recap_accounts("ALL", self.ACCOUNTS) == [2, 3, 1]

    def test_a_named_account_with_no_activity_gets_no_card(self):
        # Not a fallback to their best: the setting says which account's recap
        # they want, and another account's is what they ruled out.
        assert delivery.select_recap_accounts("99", self.ACCOUNTS) == []

    def test_the_free_first_card_is_still_one_card(self):
        # "All my accounts" is a request for more mail; someone who has not yet
        # opted in has not asked for any.
        assert delivery.select_recap_accounts(
            "all", self.ACCOUNTS, allow_multi=False
        ) == [2]

    def test_a_pick_is_honoured_before_opting_in(self):
        assert delivery.select_recap_accounts(
            "1", self.ACCOUNTS, allow_multi=False
        ) == [1]

    def test_no_active_accounts_means_no_cards(self):
        assert delivery.select_recap_accounts("all", []) == []

    def test_the_fan_out_is_capped(self):
        many = [(i, 1000 - i) for i in range(1, 30)]
        chosen = delivery.select_recap_accounts("all", many)
        assert len(chosen) == delivery.MAX_ACCOUNT_CARDS
        # Trimmed from the bottom, so what is dropped is the quietest month.
        assert chosen == list(range(1, delivery.MAX_ACCOUNT_CARDS + 1))

    def test_an_unparseable_value_falls_back_rather_than_sending_nothing(self):
        assert delivery.select_recap_accounts("banana", self.ACCOUNTS) == [2]

    def test_the_default_agrees_with_pick_best_account(self):
        # One ranking rule, so the two answers can never disagree about which
        # account is "theirs".
        assert delivery.select_recap_accounts("", self.ACCOUNTS) == [
            delivery.pick_best_account(self.ACCOUNTS)
        ]

    def test_several_named_accounts_send_biggest_first(self):
        # Ranked order, whichever way the list was written.
        assert delivery.select_recap_accounts("1,3", self.ACCOUNTS) == [3, 1]
        assert delivery.select_recap_accounts("3,1", self.ACCOUNTS) == [3, 1]
        assert delivery.select_recap_accounts("3, 1", self.ACCOUNTS) == [3, 1]

    def test_a_named_list_skips_the_inactive_ones(self):
        assert delivery.select_recap_accounts("1,99", self.ACCOUNTS) == [1]
        assert delivery.select_recap_accounts("98,99", self.ACCOUNTS) == []

    def test_the_free_first_card_from_a_list_is_their_biggest_pick(self):
        assert delivery.select_recap_accounts(
            "1,3", self.ACCOUNTS, allow_multi=False
        ) == [3]

    def test_a_list_is_capped_like_all(self):
        many = [(i, 1000 - i) for i in range(1, 30)]
        chosen = delivery.select_recap_accounts(
            ",".join(str(i) for i in range(1, 30)), many
        )
        assert chosen == list(range(1, delivery.MAX_ACCOUNT_CARDS + 1))

    def test_junk_inside_a_list_is_ignored(self):
        assert delivery.select_recap_accounts("1,banana", self.ACCOUNTS) == [1]
        assert delivery.select_recap_accounts("1,1", self.ACCOUNTS) == [1]


class TestPreferenceFormat:
    """`recap_accounts` on disk: parse and canonical form. The settings page
    and the Discord picker both write it, so one rule has to serve both."""

    def test_blank_is_the_default(self):
        assert delivery.parse_account_preference("") == (delivery.MODE_BEST, [])
        assert delivery.parse_account_preference(None) == (delivery.MODE_BEST, [])
        assert delivery.parse_account_preference("  ") == (delivery.MODE_BEST, [])

    def test_all_in_any_case(self):
        assert delivery.parse_account_preference("all") == (delivery.MODE_ALL, [])
        assert delivery.parse_account_preference(" ALL ") == (delivery.MODE_ALL, [])

    def test_one_id_and_many(self):
        assert delivery.parse_account_preference("12") == (delivery.MODE_SOME, [12])
        assert delivery.parse_account_preference("12,34") == (delivery.MODE_SOME, [12, 34])
        assert delivery.parse_account_preference("34, 12") == (delivery.MODE_SOME, [34, 12])

    def test_duplicates_and_junk_are_dropped(self):
        assert delivery.parse_account_preference("12,12,x,34") == (delivery.MODE_SOME, [12, 34])

    def test_nothing_usable_reads_as_the_default(self):
        # A value we don't understand is a bug upstream, not a reason to send
        # nothing.
        assert delivery.parse_account_preference("banana") == (delivery.MODE_BEST, [])
        assert delivery.parse_account_preference(",,") == (delivery.MODE_BEST, [])

    def test_canonical_form_is_sorted_and_deduplicated(self):
        assert delivery.format_account_preference(delivery.MODE_SOME, [34, 12, 34]) == "12,34"

    def test_a_single_id_stores_bare(self):
        # Exactly what the setting stored before lists existed.
        assert delivery.format_account_preference(delivery.MODE_SOME, [12]) == "12"

    def test_the_automatic_modes(self):
        assert delivery.format_account_preference(delivery.MODE_BEST) == ""
        assert delivery.format_account_preference(delivery.MODE_ALL) == "all"
        # No ids is the default, not an empty list.
        assert delivery.format_account_preference(delivery.MODE_SOME, []) == ""

    def test_round_trip(self):
        for value in ("", "all", "12", "12,34"):
            mode, ids = delivery.parse_account_preference(value)
            assert delivery.format_account_preference(mode, ids) == value
        # Unordered input canonicalises.
        mode, ids = delivery.parse_account_preference("34,12")
        assert delivery.format_account_preference(mode, ids) == "12,34"


class TestAccountPicker:
    """The pure half of the "Choose accounts" select on the recap DM."""

    PLAYERS = [(1, "Buzzyn", False), (2, "Buzzyn alt", False), (3, "Secret", True)]

    def test_automatic_choices_come_first(self):
        options = delivery.account_picker_options(self.PLAYERS, "")
        assert [o["value"] for o in options[:2]] == [delivery.PICK_BEST, delivery.PICK_ALL]
        assert [o["value"] for o in options[2:]] == ["1", "2", "3"]

    def test_the_default_shows_as_a_ticked_option(self):
        # Not an absence of ticks: the default is a thing you can see selected.
        options = delivery.account_picker_options(self.PLAYERS, "")
        assert [o["value"] for o in options if o["default"]] == [delivery.PICK_BEST]

    def test_all_ticks_only_all(self):
        options = delivery.account_picker_options(self.PLAYERS, "all")
        assert [o["value"] for o in options if o["default"]] == [delivery.PICK_ALL]

    def test_named_accounts_are_ticked(self):
        options = delivery.account_picker_options(self.PLAYERS, "2,1")
        assert [o["value"] for o in options if o["default"]] == ["1", "2"]

    def test_hidden_accounts_say_so(self):
        options = delivery.account_picker_options(self.PLAYERS, "")
        by_value = {o["value"]: o for o in options}
        assert "Hidden" in by_value["3"]["description"]
        assert by_value["1"]["description"] is None

    def test_the_option_count_stays_inside_discords_limit(self):
        many = [(i, f"Alt {i}", False) for i in range(1, 60)]
        assert len(delivery.account_picker_options(many, "")) <= 25

    def test_nothing_ticked_is_the_opt_out(self):
        assert delivery.preference_from_selection([], [1, 2]) is None

    def test_all_wins_over_everything(self):
        assert delivery.preference_from_selection(["1", "all", "best"], [1, 2]) == "all"

    def test_named_accounts_win_over_the_default(self):
        # Someone who ticks an account and leaves the default ticked meant the
        # account.
        assert delivery.preference_from_selection(["best", "2", "1"], [1, 2]) == "1,2"

    def test_the_default_alone_is_the_default(self):
        assert delivery.preference_from_selection(["best"], [1, 2]) == ""

    def test_accounts_that_are_not_theirs_are_ignored(self):
        assert delivery.preference_from_selection(["1", "99"], [1, 2]) == "1"

    def test_a_submission_of_only_foreign_accounts_is_refused_not_an_opt_out(self):
        import pytest

        with pytest.raises(ValueError):
            delivery.preference_from_selection(["99"], [1, 2])

    def test_selection_matches_the_stored_form(self):
        # What the picker writes is what the settings page would write for the
        # same set, so either surface can tell "changed" from "same".
        chosen = delivery.preference_from_selection(["2", "1"], [1, 2])
        mode, ids = delivery.parse_account_preference(chosen)
        assert delivery.format_account_preference(mode, ids) == chosen == "1,2"

    def test_phrase_names_the_accounts(self):
        assert delivery.preference_phrase("1,2", self.PLAYERS) == "**Buzzyn** and **Buzzyn alt**"
        assert delivery.preference_phrase("1,2,3", self.PLAYERS) == (
            "**Buzzyn**, **Buzzyn alt** and **Secret**"
        )
        assert delivery.preference_phrase("1", self.PLAYERS) == "**Buzzyn**"

    def test_phrase_for_the_automatic_modes(self):
        assert "biggest month" in delivery.preference_phrase("", self.PLAYERS)
        assert "every account" in delivery.preference_phrase("all", self.PLAYERS)

    def test_phrase_survives_an_unlinked_account(self):
        assert delivery.preference_phrase("1,99", self.PLAYERS) == "**Buzzyn** and **account #99**"

    def test_summary_states_the_new_choice(self):
        text = delivery.preference_summary("1,2", self.PLAYERS, opted_in=True)
        assert text.startswith("✅ **Recap preferences updated**")
        assert "**Buzzyn** and **Buzzyn alt**" in text
        assert "1st of every month" in text
        assert "Choose accounts" in text

    def test_summary_warns_about_a_hidden_pick(self):
        text = delivery.preference_summary("1,3", self.PLAYERS, opted_in=True)
        assert "**Secret** is hidden" in text
        assert "hidden" not in delivery.preference_summary("1,2", self.PLAYERS, opted_in=True)

    def test_summary_for_the_opt_out(self):
        text = delivery.preference_summary("1,2", self.PLAYERS, opted_in=False)
        assert text.startswith("🔕")
        assert "off" in text
        # Their picks are kept for later, so the off message never lists them.
        assert "Buzzyn" not in text

    def test_summary_for_the_automatic_modes(self):
        assert "every account you play" in delivery.preference_summary(
            "all", self.PLAYERS, opted_in=True
        )
        assert "biggest month" in delivery.preference_summary("", self.PLAYERS, opted_in=True)


class TestEntitlement:
    def test_first_card_is_unsolicited(self):
        assert delivery.user_is_entitled(opted_in=False, had_prior=False)

    def test_second_card_requires_opting_in(self):
        assert not delivery.user_is_entitled(opted_in=False, had_prior=True)

    def test_opted_in_users_keep_receiving(self):
        assert delivery.user_is_entitled(opted_in=True, had_prior=True)

    def test_opting_in_before_the_first_card_is_harmless(self):
        assert delivery.user_is_entitled(opted_in=True, had_prior=False)

    def test_never_ping_skips_the_unsolicited_card(self):
        assert not delivery.user_is_entitled(
            opted_in=False, had_prior=False, never_ping=True
        )

    def test_explicit_opt_in_beats_never_ping(self):
        # Pings off is a mention setting; it must not cancel a recap the
        # user asked for on the settings page.
        assert delivery.user_is_entitled(opted_in=True, had_prior=True, never_ping=True)
        assert delivery.user_is_entitled(opted_in=True, had_prior=False, never_ping=True)


class TestMessages:
    def _target(self, **kw):
        base = dict(
            user_id=1, discord_id="123", player_id=5,
            player_name="Buzzyn", period="2026-06",
        )
        base.update(kw)
        return delivery.UserTarget(**base)

    def test_first_card_offers_both_choices(self):
        msg = delivery.build_dm_message(self._target(opted_in=False), {}, None)
        labels = [c["label"] for c in msg["components"][0]["components"]]
        assert "Keep sending these" in labels and "No thanks" in labels

    def test_repeat_card_only_offers_the_way_out(self):
        # Nobody should have to re-confirm a choice they already made.
        msg = delivery.build_dm_message(self._target(opted_in=True), {}, None)
        labels = [c["label"] for c in msg["components"][0]["components"]]
        assert "Stop sending these" in labels
        assert "Keep sending these" not in labels

    def test_every_card_greets_the_recipient_by_mention(self):
        for opted_in in (True, False):
            msg = delivery.build_dm_message(self._target(opted_in=opted_in), {}, None)
            assert msg["content"].startswith("Hey, <@123>!")

    def test_card_names_the_month_and_the_account(self):
        msg = delivery.build_dm_message(self._target(opted_in=False), {}, None)
        assert "**Buzzyn**" in msg["content"]
        assert "month of **June" in msg["content"]

    def test_first_card_explains_why_it_arrived(self):
        msg = delivery.build_dm_message(self._target(opted_in=False), {}, None)
        content = msg["content"]
        assert "keep receiving these each month" in content
        # Discord subtext, so the housekeeping doesn't compete with the card.
        assert "-# P.S." in content

    def test_repeat_card_drops_the_opt_in_footnote(self):
        # They already chose; the only thing left to say is on the button.
        content = delivery.build_dm_message(self._target(opted_in=True), {}, None)["content"]
        assert "P.S." not in content
        assert "keep receiving" not in content

    def test_a_single_card_says_nothing_about_accounts(self):
        content = delivery.build_dm_message(self._target(opted_in=True), {}, None)["content"]
        assert "Account 1 of" not in content

    def test_one_of_several_cards_says_which_and_why(self):
        # Three DMs in a row with no explanation reads as a bug.
        msg = delivery.build_dm_message(
            self._target(opted_in=True, card_index=2, card_total=3), {}, None
        )
        assert "Account 2 of 3" in msg["content"]
        assert "Choose accounts" in msg["content"]

    def test_every_card_offers_the_account_picker(self):
        # The message is where the account question is prompted, so the choice
        # is made there too — on the free card and on the ones they asked for.
        for opted_in in (True, False):
            msg = delivery.build_dm_message(self._target(opted_in=opted_in), {}, None)
            buttons = msg["components"][0]["components"]
            picker = [c for c in buttons if c.get("label") == "Choose accounts"]
            assert len(picker) == 1
            # The card's own account rides in the id, so the picker can say
            # what "the biggest month" resolved to this month.
            assert picker[0]["custom_id"] == "recap_accounts:pick:5"
            # Discord allows five buttons per row; the link button stays last.
            assert len(buttons) <= 5
            assert buttons[-1]["style"] == 5

    def test_first_card_points_at_the_picker(self):
        content = delivery.build_dm_message(self._target(opted_in=False), {}, None)["content"]
        assert "Choose accounts" in content

    def test_opt_in_ids_are_the_ones_the_handler_listens_for(self):
        msg = delivery.build_dm_message(self._target(opted_in=False), {}, None)
        ids = {c.get("custom_id") for c in msg["components"][0]["components"]}
        assert delivery.OPT_IN_ID in ids and delivery.OPT_OUT_ID in ids

    def test_image_is_attached_when_rendered(self):
        msg = delivery.build_dm_message(self._target(), {}, "https://img/card.png")
        assert msg["embeds"][0]["image"]["url"] == "https://img/card.png"

    def test_missing_image_still_sends_a_card(self):
        # A render failure costs the picture, not the message.
        msg = delivery.build_dm_message(self._target(), {}, None)
        assert "image" not in msg["embeds"][0]

    def test_summary_omits_figures_the_payload_lacks(self):
        # Same omit-never-zero rule the card itself follows.
        line = delivery._summary_line({"totals": {"loot": 1_000_000_000}})
        assert "1.00B" in line and "drops" not in line

    def test_summary_is_empty_for_an_empty_payload(self):
        assert delivery._summary_line({}) == ""

    def test_summary_carries_ehb_when_it_was_harvested(self):
        line = delivery._summary_line({"totals": {"loot": 1_000, "ehb": 41.27}})
        assert "41.3 EHB" in line

    def test_summary_omits_ehb_on_a_card_that_predates_it(self):
        # Every card written before web83a, and every subject the harvest
        # hasn't reached.
        assert "EHB" not in delivery._summary_line({"totals": {"loot": 1_000}})

    def _group(self):
        return delivery.GroupTarget(
            group_id=14, name="Pegasus PvM", channel_id="1", period="2026-06"
        )

    def test_group_card_carries_no_opt_in_buttons(self):
        # A channel post isn't one person's to decide, so the opt-in lives in
        # group settings — but the leaderboard button is fair game.
        msg = delivery.build_channel_message(self._group(), {}, None)
        ids = [c.get("custom_id") or "" for c in msg["components"][0]["components"]]
        assert not any(i.startswith("recap_optin") for i in ids)

    def test_group_card_offers_the_monthly_leaderboard(self):
        msg = delivery.build_channel_message(self._group(), {}, None)
        buttons = msg["components"][0]["components"]
        lb = [c for c in buttons if (c.get("custom_id") or "").startswith("recap_lb:")]
        assert len(lb) == 1
        # The subject travels in the id, so a button pressed months later still
        # knows which clan and month it belongs to.
        assert lb[0]["custom_id"] == "recap_lb:14:2026-06"

    def test_group_post_is_a_heading_and_nothing_else(self):
        # The card carries the story; a channel that sees every drop already
        # doesn't need it narrated.
        content = delivery.build_channel_message(self._group(), {}, None)["content"]
        # month_phrase adds the year once June 2026 is last year's.
        assert content == f"# Pegasus PvM — {delivery.month_phrase('2026-06')} in review"

    def test_group_post_stays_a_heading_however_full_the_payload(self):
        content = delivery.build_channel_message(
            self._group(), {"totals": {"members_active": 28, "members_total": 269}}, None
        )["content"]
        # month_phrase adds the year once June 2026 is last year's.
        assert content == f"# Pegasus PvM — {delivery.month_phrase('2026-06')} in review"

    def test_configure_hint_lives_in_the_footer(self):
        # Worded as an invitation, not as management of an existing
        # subscription: by default a clan receives exactly one card.
        footer = delivery.build_channel_message(self._group(), {}, None)["embeds"][0]["footer"]
        assert footer["text"] == (
            "DropTracker.io · configure receiving recaps every month in your group settings"
        )

    def test_test_banner_names_the_real_recipient(self):
        msg = delivery.build_dm_message(self._target(opted_in=True), {}, None)
        banner = delivery.with_test_banner(msg, "someone else")
        assert "Test" in banner["content"] and "someone else" in banner["content"]

    def test_test_banner_keeps_the_original_content(self):
        msg = delivery.build_dm_message(self._target(opted_in=False), {}, None)
        banner = delivery.with_test_banner(msg, "someone else")
        # The banner prefixes; it must not replace the message under test.
        assert "keep receiving these each month" in banner["content"]
        assert "Hey, <@123>!" in banner["content"]


class TestEhbHarvest:
    """The harvest has to finish before the first card is computed.

    EHB is read back out of a cache the card computation cannot fill itself, so
    the ordering *is* the feature: harvest second and every card that month
    silently ships without the stat, with nothing in the logs to say so.
    """

    def _run(self, monkeypatch, *, harvest_raises=False):
        import types

        events: list = []

        async def fake_harvest(session, period, **kwargs):
            events.append(("harvest", sorted(kwargs.get("group_ids") or []),
                           sorted(kwargs.get("player_ids") or [])))
            if harvest_raises:
                raise RuntimeError("WOM unreachable")
            return {}

        ehb_stub = types.ModuleType("services.recap_ehb")
        ehb_stub.harvest_month_ehb = fake_harvest
        recap_stub = types.ModuleType("services.recap")
        recap_stub.load_snapshot = lambda *a, **k: None

        class _Rest:
            def __init__(self, token):
                pass

        rest_stub = types.ModuleType("utils.discord_rest")
        rest_stub.DiscordRest = _Rest
        write_stub = types.ModuleType("utils.discord_write")
        write_stub.DiscordWriter = lambda **kwargs: None

        for name, module in (("services.recap_ehb", ehb_stub),
                             ("services.recap", recap_stub),
                             ("utils.discord_rest", rest_stub),
                             ("utils.discord_write", write_stub)):
            monkeypatch.setitem(sys.modules, name, module)

        async def fake_render(stamps, period):
            return {}

        async def fake_board(group_id, period):
            return False

        def fake_snapshot(session, scope, subject_id, period):
            events.append(("card", scope, subject_id))
            return None

        monkeypatch.setattr(delivery, "collect_group_targets", lambda *a, **k: [
            delivery.GroupTarget(group_id=14, name="Pegasus PvM",
                                 channel_id="1", period="2026-07"),
        ])
        monkeypatch.setattr(delivery, "collect_user_targets", lambda *a, **k: [
            delivery.UserTarget(user_id=1, discord_id="2", player_id=795,
                                player_name="Buzzyn", period="2026-07"),
        ])
        monkeypatch.setattr(delivery, "ensure_snapshot", fake_snapshot)
        monkeypatch.setattr(delivery, "render_all", fake_render)
        monkeypatch.setattr(delivery, "ensure_group_lootboard", fake_board)
        monkeypatch.delenv(delivery.ENV_TEST_TARGET, raising=False)

        outcome = asyncio.run(delivery.run_delivery(
            None, period="2026-07", apply=False, log=lambda m: None,
        ))
        return events, outcome

    def test_harvest_runs_before_any_card_is_built(self, monkeypatch):
        events, _ = self._run(monkeypatch)
        assert events[0][0] == "harvest"
        assert [e[0] for e in events[1:]] == ["card", "card"]

    def test_harvest_is_asked_about_exactly_this_run_s_audience(self, monkeypatch):
        # Not "every group" — the harvest is scoped to the subjects whose cards
        # are actually being built, which is what keeps the call count down.
        events, _ = self._run(monkeypatch)
        assert events[0] == ("harvest", [14], [795])

    def test_a_failing_harvest_does_not_stop_the_run(self, monkeypatch):
        # Losing EHB costs the cards one stat. It must not cost the delivery.
        events, outcome = self._run(monkeypatch, harvest_raises=True)
        assert [e[0] for e in events[1:]] == ["card", "card"]
        assert outcome.skipped == 2


class TestMonthPhrase:
    def test_current_year_is_left_unsaid(self):
        assert delivery.month_phrase("2026-07", this_year=2026) == "July"

    def test_other_years_are_named(self):
        # A re-send of an old month must not read as if it were this one.
        assert delivery.month_phrase("2025-07", this_year=2026) == "July 2025"

    def test_annual_period_is_the_year(self):
        assert delivery.month_phrase("2025", this_year=2026) == "2025"


class TestMonthlyLootboard:
    def test_path_and_url_agree(self):
        # The button resolves the same artifact the delivery run froze; if these
        # two ever disagree the button silently shows nothing.
        assert delivery.group_lootboard_path(14, "2026-06").endswith(
            "/clans/14/recap/lootboard-2026-06.png"
        )
        assert delivery.group_lootboard_url(14, "2026-06").endswith(
            "/img/clans/14/recap/lootboard-2026-06.png"
        )

    def test_stored_beside_the_card_not_in_the_generator_tree(self):
        # lb/timeframes/ belongs to the on-demand board feature and is free to be
        # pruned or renamed; a recap may be read years later.
        path = delivery.group_lootboard_path(14, "2026-06")
        assert "/recap/" in path and "timeframes" not in path


class TestTestModeCap:
    def test_cap_is_small_enough_to_be_harmless(self):
        # An unattended run in test mode re-addresses every card to one person;
        # the cap is what stops a thousand of them landing in one inbox.
        assert 0 < delivery.TEST_MODE_TARGET_CAP <= 10


class TestFlags:
    def test_disabled_by_default(self, monkeypatch):
        monkeypatch.delenv(delivery.ENV_ENABLED, raising=False)
        assert not delivery.delivery_enabled()

    def test_enabled_by_truthy_values(self, monkeypatch):
        for value in ("true", "1", "yes", "on", "TRUE"):
            monkeypatch.setenv(delivery.ENV_ENABLED, value)
            assert delivery.delivery_enabled()

    def test_blank_test_target_is_no_test_target(self, monkeypatch):
        monkeypatch.setenv(delivery.ENV_TEST_TARGET, "   ")
        assert delivery.test_target() is None


class TestBlankImageReprobe:
    """Discord stores an embed image it couldn't fetch at post time as 0x0, and
    the card then shows no image anywhere (8 of the 2026-10 clan posts). The
    run reads each card back and re-edits those to a URL Discord hasn't seen."""

    URL = "https://www.droptracker.io/img/clans/227/recap/group-2026-10.png"

    def _msg(self, width, url=None):
        return {"embeds": [{"title": "t", "image": {"url": url or self.URL, "width": width, "height": width}}]}

    def test_zero_width_image_is_blank(self):
        assert not delivery.image_was_probed(self._msg(0))
        assert delivery.image_was_probed(self._msg(2200))

    def test_message_without_image_is_not_blank(self):
        assert delivery.image_was_probed({"embeds": [{"title": "t"}]})
        assert delivery.image_was_probed({})

    def test_probe_param_replaces_a_previous_attempt(self):
        assert delivery.with_probe_param(self.URL, 1) == self.URL + "?v=1"
        assert delivery.with_probe_param(self.URL + "?v=1", 2) == self.URL + "?v=2"

    def test_reprobe_keeps_the_embed_and_does_not_mutate_it(self):
        sent = [{"title": "t", "footer": {"text": "f"}, "image": {"url": self.URL}}]
        out = delivery.reprobe_embeds(sent, 1)
        assert out == [{"title": "t", "footer": {"text": "f"}, "image": {"url": self.URL + "?v=1"}}]
        assert sent[0]["image"]["url"] == self.URL

    class _Writer:
        async def write(self, bucket, factory, expect_result=False):
            return await factory()

    class _Rest:
        """Discord stand-in: a message reads as probed after N edits."""

        def __init__(self, fixed_after):
            self.fixed_after = dict(fixed_after)  # message_id -> edits needed (None = never)
            self.edits = []

        async def get_message(self, channel_id, message_id):
            done = sum(1 for _, m, _ in self.edits if m == message_id)
            need = self.fixed_after[message_id]
            width = 2200 if need is not None and done >= need else 0
            return {"embeds": [{"image": {"url": "u", "width": width}}]}

        async def edit_message(self, channel_id, message_id, message):
            self.edits.append((channel_id, message_id, message))

    def _run(self, rest):
        sent = [
            delivery.SentImage(channel_id="c", message_id=m, label=m,
                               embeds=[{"title": m, "image": {"url": self.URL}}])
            for m in rest.fixed_after
        ]

        async def no_sleep(_):
            return None

        return asyncio.run(delivery.reprobe_blank_images(
            rest, self._Writer(), sent, log=lambda *_: None, sleep=no_sleep,
        ))

    def test_loaded_images_are_left_alone(self):
        rest = self._Rest({"a": 0, "b": 0})
        assert self._run(rest) == (0, 0)
        assert rest.edits == []

    def test_blank_image_is_re_edited_with_embeds_only(self):
        rest = self._Rest({"a": 0, "b": 1})
        assert self._run(rest) == (1, 0)
        assert rest.edits == [("c", "b", {"embeds": [{"title": "b", "image": {"url": self.URL + "?v=1"}}]})]

    def test_second_attempt_uses_a_new_url_then_gives_up(self):
        rest = self._Rest({"a": 2, "b": None})
        assert self._run(rest) == (1, 1)
        urls = [(m, e["embeds"][0]["image"]["url"][-4:]) for _, m, e in rest.edits]
        assert urls == [("a", "?v=1"), ("b", "?v=1"), ("a", "?v=2"), ("b", "?v=2")]

    def test_unreadable_message_is_skipped(self):
        class Gone(self._Rest):
            async def get_message(self, channel_id, message_id):
                raise RuntimeError("404")

        rest = Gone({"a": 0})
        assert self._run(rest) == (0, 0)
        assert rest.edits == []

    def _deliver(self, monkeypatch, target, image_url):
        monkeypatch.setattr(delivery, "record_delivery", lambda *a, **k: None)
        monkeypatch.setattr(delivery, "set_dm_delivery_issue", lambda *a, **k: None)
        # conftest stubs `interactions` as a plain module; deliver_one imports
        # its two error types from the real package path.
        import types

        errors = types.ModuleType("interactions.client.errors")
        errors.Forbidden = type("Forbidden", (Exception,), {})
        errors.NotFound = type("NotFound", (Exception,), {})
        monkeypatch.setitem(sys.modules, "interactions.client.errors", errors)

        class Session:
            def commit(self):
                pass

        class Rest:
            async def post_message(self, channel_id, message):
                return "m1"

            async def send_dm(self, discord_id, message):
                return "m2"

            async def open_dm(self, discord_id):
                return f"dm-{discord_id}"

        collected = []
        status = asyncio.run(delivery.deliver_one(
            Session(), target, rest=Rest(), writer=self._Writer(),
            payload={}, image_url=image_url, test_discord_id=None, apply=True,
            sent_images=collected,
        ))
        return status, collected

    def test_deliver_one_collects_sent_cards_with_images(self, monkeypatch):
        group = delivery.GroupTarget(group_id=227, name="Renatus", channel_id="707", period="2026-10")
        status, collected = self._deliver(monkeypatch, group, self.URL)
        assert status == "sent"
        assert [(c.channel_id, c.message_id) for c in collected] == [("707", "m1")]
        assert collected[0].embeds[0]["image"] == {"url": self.URL}

    def test_deliver_one_skips_cards_without_an_image(self, monkeypatch):
        group = delivery.GroupTarget(group_id=227, name="Renatus", channel_id="707", period="2026-10")
        assert self._deliver(monkeypatch, group, None)[1] == []


class TestReviewHold:
    """A clan that holds its recap for review (web154a, suggestion #224)."""

    def _targets(self, monkeypatch, mode, approved=()):
        import types

        gc = types.ModuleType("utils.group_config")
        gc.get_bulk = lambda session, ids, keys: {
            (14, delivery.CFG_ENABLED): "1",
            (14, delivery.CFG_CHANNEL): "123",
            (14, delivery.CFG_REVIEW): mode,
        }
        gc.is_truthy = lambda v: str(v or "").lower() in ("1", "true", "yes", "on")
        designs = types.ModuleType("services.recap_design")
        designs.approved_group_ids = lambda session, period: set(approved)
        import utils

        monkeypatch.setitem(sys.modules, "utils.group_config", gc)
        monkeypatch.setattr(utils, "group_config", gc, raising=False)
        monkeypatch.setitem(sys.modules, "services.recap_design", designs)
        monkeypatch.setattr(delivery, "already_delivered", lambda *a, **k: False)

        class _Rows:
            def fetchall(self):
                return [(14, "Pegasus PvM")]

        class _Session:
            def execute(self, *a, **k):
                return _Rows()

        return delivery.collect_group_targets(
            _Session(), "2026-10", _utc(2026, 11, 1, 13), ignore_due=True)

    def test_off_and_notify_post_as_scheduled(self, monkeypatch):
        assert len(self._targets(monkeypatch, "off")) == 1
        assert len(self._targets(monkeypatch, "notify")) == 1
        assert len(self._targets(monkeypatch, "")) == 1

    def test_approve_holds_until_an_admin_approves(self, monkeypatch):
        assert self._targets(monkeypatch, "approve") == []
        assert len(self._targets(monkeypatch, "approve", approved={14})) == 1

    def test_unknown_modes_mean_off(self):
        assert delivery.review_mode("APPROVE") == "approve"
        assert delivery.review_mode("sometimes") == "off"
        assert delivery.review_mode(None) == "off"

    def test_review_dm_says_whether_it_waits(self):
        held = delivery.build_review_message(14, "Pegasus PvM", "2026-10", "approve", {}, None)
        told = delivery.build_review_message(14, "Pegasus PvM", "2026-10", "notify", {}, None)
        assert "not** be posted until an admin approves" in held["embeds"][0]["description"]
        assert "will be posted at" in told["embeds"][0]["description"]
        button = held["components"][0]["components"][0]
        assert button["url"].endswith("/groups/14/recaps?period=2026-10")

    def test_review_ledger_kinds_fit_the_column(self):
        # recap_deliveries.kind is VARCHAR(16).
        assert len(f"{delivery.REVIEW_KIND_PREFIX}{2**31}") <= 16
