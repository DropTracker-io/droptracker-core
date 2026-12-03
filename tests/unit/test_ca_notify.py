"""Suggestion #269: ca_notify_mode = all | tier_unlocks."""

from utils.ca_notify import notify_mode, tier_unlock_wanted


def test_mode_defaults_to_all():
    assert notify_mode(None) == "all"
    assert notify_mode("bogus") == "all"
    assert notify_mode(" Tier_Unlocks ") == "tier_unlocks"


def test_no_tier_reached_never_posts():
    assert not tier_unlock_wanted(None, "EASY")
    assert not tier_unlock_wanted("", None)


def test_minimum_applies_to_the_tier_reached():
    assert tier_unlock_wanted("Elite", "ELITE")
    assert tier_unlock_wanted("Grandmaster", "ELITE")
    assert not tier_unlock_wanted("Hard", "ELITE")


def test_unset_minimum_lets_every_tier_through():
    assert tier_unlock_wanted("Easy", None)
    assert tier_unlock_wanted("Easy", "disabled")
