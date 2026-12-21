"""Soundtracks a clan can put on its Wrapped video.

A short, curated list of OSRS tracks (Jagex is fine with fan use). The files
are in-game recordings (OSRS Wiki), volume-matched and encoded once by
``scripts/wrapped_music_sync.py`` and stored in B2 under ``dt_img/wrapped/music/``
(a prefix no prune job touches). The website plays them in the designer and
the story; the render worker downloads the one a job names.
"""
from __future__ import annotations

MUSIC_PREFIX = "dt_img/wrapped/music/"   # the storage key only writes under dt_img/
MUSIC_EXT = "m4a"
DEFAULT_TRACK = "scape_main"
NO_MUSIC = "none"

# (slug, name, mood). Order is the designer's order.
TRACKS: tuple[tuple[str, str, str], ...] = (
    ("scape_main", "Scape Main", "Nostalgic"),
    ("harmony", "Harmony", "Nostalgic"),
    ("newbie_melody", "Newbie Melody", "Nostalgic"),
    ("autumn_voyage", "Autumn Voyage", "Nostalgic"),
    ("yesteryear", "Yesteryear", "Nostalgic"),
    ("dream", "Dream", "Nostalgic"),
    ("long_way_home", "Long Way Home", "Nostalgic"),
    ("flute_salad", "Flute Salad", "Chill"),
    ("sea_shanty_2", "Sea Shanty 2", "Chill"),
    ("garden", "Garden", "Chill"),
    ("expanse", "Expanse", "Chill"),
    ("book_of_spells", "Book of Spells", "Chill"),
    ("medieval", "Medieval", "Chill"),
    ("spirit", "Spirit", "Chill"),
    ("adventure", "Adventure", "Epic"),
    ("venture", "Venture", "Epic"),
    ("fanfare", "Fanfare", "Epic"),
    ("armadyl_alliance", "Armadyl Alliance", "Epic"),
    ("wilderness", "Wilderness", "Epic"),
    ("attack_1", "Attack 1", "Epic"),
    ("land_of_snow", "Land of Snow", "Festive"),
    ("scape_santa", "Scape Santa", "Festive"),
)
SLUGS = {slug for slug, _n, _m in TRACKS}


def slug_for_name(name: str | None) -> str | None:
    """The catalog slug of a track name ("Sea Shanty 2" -> "sea_shanty_2")."""
    return next((s for s, n, _m in TRACKS if name and n.lower() == name.lower()), None)


def wiki_file(slug: str) -> str:
    """The OSRS Wiki file name the recording comes from."""
    name = next(n for s, n, _m in TRACKS if s == slug)
    return name.replace(" ", "_") + ".ogg"


def object_key(slug: str) -> str:
    return f"{MUSIC_PREFIX}{slug}.{MUSIC_EXT}"


def track_url(slug: str | None) -> str | None:
    if not slug or slug not in SLUGS:
        return None
    from utils.b2_storage import get_public_video_url

    return get_public_video_url(object_key(slug))


def resolve(choice: str | None) -> str | None:
    """A design's choice as a track slug: None for no music, the default for
    an unknown or empty choice."""
    if choice == NO_MUSIC:
        return None
    return choice if choice in SLUGS else DEFAULT_TRACK


def catalogue() -> list[dict]:
    return [{"slug": s, "name": n, "mood": m, "url": track_url(s)} for s, n, m in TRACKS]
