"""A clan's Wrapped design (services/wrapped_design.py): what a clan may store,
and the spares/available-pages halves of services/wrapped_group.py it relies on.

Loaded by path; the ``services`` stub gets the real wrapped_music for the load.
"""

import importlib.util
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


music = _load("_wrapped_music_under_test", "services/wrapped_music.py")
_services = sys.modules["services"]
_saved = getattr(_services, "wrapped_music", None)
_services.wrapped_music = music
try:
    design = _load("_wrapped_design_under_test", "services/wrapped_design.py")
finally:
    _services.wrapped_music = _saved

AVAILABLE = ["total_loot", "moments", "grind", "pets", "deaths", "event:0", "event:1", "persona"]


def test_empty_or_junk_input_is_a_valid_empty_design():
    for raw in (None, [], "x", {"order": "nope", "text": [], "exclude": 3}):
        d = design.normalize(raw, AVAILABLE)
        assert d["order"] == [] and d["hidden"] == [] and d["music"] is None
        assert d["text"] == {} and d["custom"] == {} and d["exclude"] == {}


def test_order_keeps_known_pages_once_and_never_the_ends():
    d = design.normalize({"order": ["grind", "intro", "moments", "grind", "summary",
                                    "nonsense", "event:1", "event:9", "drop table x"]},
                         AVAILABLE)
    assert d["order"] == ["grind", "moments", "event:1"]


def test_hidden_only_names_pages_in_the_order():
    d = design.normalize({"order": ["moments", "pets"], "hidden": ["pets", "deaths", "intro"]},
                         AVAILABLE)
    assert d["hidden"] == ["pets"]


def test_custom_pages_are_capped_cleaned_and_never_lost():
    d = design.normalize({
        "order": ["moments"],
        "custom": {
            "custom:1": {"title": "  Thanks \x00all  ", "body": "a\r\n\n\n\nb" + "x" * 900},
            "custom:2": {"title": "", "body": "", "highlight": ""},   # empty: dropped
            "custom:4": {"title": "over the cap"},
            "custom:x": {"title": "bad id"},
        }}, AVAILABLE)
    assert list(d["custom"]) == ["custom:1"]
    c = d["custom"]["custom:1"]
    assert c["title"] == "Thanks all"
    assert c["body"].startswith("a\n\nb") and len(c["body"]) == design.CUSTOM_LIMITS["body"]
    assert d["order"] == ["moments", "custom:1"]   # appended when the order left it out


def test_text_overrides_are_limited_and_only_for_real_pages():
    d = design.normalize({"order": ["moments"], "text": {
        "moments": {"kicker": "K" * 99, "note": "  hi  ", "other": "x"},
        "intro": {"kicker": "no"},
        "pets": {"kicker": "not available? it is"},
        "custom:1": {"kicker": "custom pages use their own fields"},
    }}, AVAILABLE)
    assert d["text"]["moments"] == {"kicker": "K" * design.TEXT_LIMITS["kicker"], "note": "hi"}
    assert "intro" not in d["text"] and "custom:1" not in d["text"]
    assert d["text"]["pets"] == {"kicker": "not available? it is"}


def test_exclusions_keep_only_wellformed_keys_per_known_list():
    d = design.normalize({"exclude": {
        "moments": ["11:27277", "11:27277", "x", "1:2:3"],
        "pets": [13262, "13225"],
        "nope": ["1"],
    }}, AVAILABLE)
    assert d["exclude"] == {"moments": ["11:27277"], "pets": ["13262", "13225"]}


def test_music_is_a_known_track_none_or_unset():
    assert design.normalize({"music": "harmony"})["music"] == "harmony"
    assert design.normalize({"music": "none"})["music"] == "none"
    assert design.normalize({"music": "my mixtape"})["music"] is None
    assert design.music_slug(None) == music.DEFAULT_TRACK
    assert design.music_slug({"music": "none"}) is None
    assert design.music_slug({"music": "sea_shanty_2"}) == "sea_shanty_2"


def test_page_ids():
    assert design.page_ids([{"kind": "intro"}, {"kind": "event", "index": 2}, {"kind": "pets"}]) == [
        "intro", "event:2", "pets"]


def test_every_track_has_a_wiki_file_and_storage_key():
    assert len(music.SLUGS) == len(music.TRACKS)
    for slug, name, mood in music.TRACKS:
        assert music.wiki_file(slug).endswith(".ogg") and " " not in music.wiki_file(slug)
        assert music.object_key(slug).startswith("dt_img/wrapped/music/")
        assert mood in {"Nostalgic", "Chill", "Epic", "Festive"}
    assert music.DEFAULT_TRACK in music.SLUGS
