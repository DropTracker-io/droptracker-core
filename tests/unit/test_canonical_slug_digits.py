"""A digits-only name must not get a pretty URL: the site reads a numeric URL
segment as an id, so `/players/222019` was somebody else's page or a 404
(bug #298)."""
import pytest

from web_api.common import canonical_slug_for


@pytest.mark.parametrize("kind", ["player", "group", "npc", "item"])
@pytest.mark.parametrize("name", ["222019", "114", " 007 "])
def test_digits_only_name_has_no_canonical_slug(kind, name):
    # No session is needed: the answer is decided before any lookup.
    assert canonical_slug_for(None, kind, 5762051, name) is None


def test_names_with_a_separator_or_letter_keep_their_slug():
    assert canonical_slug_for(None, "npc", 1, "2 0 9") == "2-0-9"
    assert canonical_slug_for(None, "item", 1, "3rd age bow") == "3rd-age-bow"
