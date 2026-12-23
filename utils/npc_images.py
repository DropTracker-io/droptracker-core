"""NPC art: find it on the OSRS Wiki, save it, and pick a stand-in.

NPC art lives at ``static/assets/img/npcdb/{npc_id}.png`` and is served as
``{IMG_BASE}/npcdb/{npc_id}.png``. Every surface builds that link from the bare
id (the site, PB notification thumbnails, the drop feed, badges, the Hall of
Fame), so a missing file shows the DropTracker logo everywhere at once
(ticket 610: The Fractured Archive had no art for two months).

Three things kept art from appearing, and this module answers all three:

* **Where the picture is.** The old fetch guessed the wiki file from the NPC
  name (``Fractured_Archive.png``), which is wrong whenever the wiki names the
  file differently (``The_Fractured_Archive_logo.png``), needs an article
  (``The Leviathan``) or another capitalisation (``Deep sea trawling``).
  :func:`resolve_wiki_image` asks the wiki which picture a page shows
  (``prop=pageimages``) for a few title spellings instead.
* **Who may write it.** The bots run as ``user`` and the directory belonged to
  ``debian`` with 0755, so every save from a bot failed silently.
  :func:`fetch_npc_image` writes through ``ensure_public_dir`` and 0666 files.
* **What to show when there is no picture.** Variants without art of their own
  (awakened DT2 bosses, Doom levels, raid modes, Sepulchre floors, duplicate
  spellings such as ``Leviathan`` / ``The Leviathan``) borrow a sibling's art:
  :func:`fallback_npc_ids`. This used to live only in the Hall of Fame.

The image server (``web/front.py`` ``serve_img``) calls :func:`ensure_npc_image`
on a miss, so the first request for a new boss fetches its art.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import time
from io import BytesIO
from typing import Iterable, List, Optional

import aiohttp

from utils.item_images import ensure_public_dir

logger = logging.getLogger(__name__)

NPC_IMG_DIR = "/store/droptracker/disc/static/assets/img/npcdb"
# All thumbnails are contain-fit onto a square canvas of this size, so wiki
# pictures of very different aspect ratios render at a consistent size.
NPC_IMG_CANONICAL_SIZE = (280, 280)

WIKI_API = "https://oldschool.runescape.wiki/api.php"
WIKI_USER_AGENT = "DropTracker-npc-images/1.0 (+https://www.droptracker.io)"
# Ask the wiki for a picture larger than the canvas; normalize_npc_image
# shrinks it, which looks better than enlarging a small thumbnail.
_WIKI_THUMB_SIZE = 400
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)

#: NPC rows whose name is not a wiki page title. Rows we created ourselves for
#: sources the game has no NPC for (the 900xxx ids) need this most.
WIKI_TITLE_OVERRIDES = {
    "fractured archive": "The Fractured Archive",
    "deep sea trawling": "Deep sea trawling",
    "colossal wyrm agility course (basic)": "Colossal Wyrm Agility Course",
    "colossal wyrm agility course (advanced)": "Colossal Wyrm Agility Course",
}

#: Names that are never a wiki page and have no art to find. Asking anyway
#: costs a request per miss for nothing.
NO_WIKI_ART = frozenset({"clan broadcast", "unknown", "other", "none"})

# The wiki swaps some infobox pictures for a holiday version (Bork turns into
# "Bork (Christmas)" every December). Saving one would keep it all year.
_SEASONAL_RE = re.compile(
    r"\((?:christmas|halloween|easter|holiday|birthday|hallowe'en)\)", re.IGNORECASE,
)
# A picture this narrow is an item icon sharing the NPC's name (the
# "Manta ray" file is the fish), not the creature.
_MIN_ART_WIDTH = 100

# Ids the wiki has no picture for, and when to ask again. Without this every
# page view of an imageless NPC would cost wiki round trips.
_NEGATIVE_TTL_SECONDS = 6 * 3600
_MAX_NEGATIVE_ENTRIES = 20_000
_negative_cache: dict[int, float] = {}


def npc_image_path(npc_id) -> str:
    return os.path.join(NPC_IMG_DIR, f"{int(npc_id)}.png")


def npc_image_exists(npc_id) -> bool:
    try:
        return os.path.exists(npc_image_path(npc_id))
    except (TypeError, ValueError):
        return False


NPC_IMG_BASE_URL = "https://www.droptracker.io/img/npcdb"
# Art saved from this moment (2026-12-23 00:00 UTC, the ticket 610 backfill) on
# carries ``?v=<mtime>`` in the links the Hall of Fame posts. Discord's media
# proxy caches an embed picture by URL, so a message that once showed the
# placeholder logo keeps showing it until the link changes. Older art keeps its
# bare link: versioning all of it would re-edit every Hall of Fame message at
# once, a one-off burst of Discord 429s for nothing.
_VERSIONED_SINCE = 1797984000


def npc_art_url(npc_id) -> str:
    """Public link to an NPC's art, versioned when the art is recent."""
    base = f"{NPC_IMG_BASE_URL}/{int(npc_id)}.png"
    try:
        mtime = int(os.path.getmtime(npc_image_path(npc_id)))
    except OSError:
        return base
    return f"{base}?v={mtime}" if mtime >= _VERSIONED_SINCE else base


def _negatively_cached(npc_id: int) -> bool:
    expires = _negative_cache.get(npc_id)
    if expires is None:
        return False
    if expires <= time.monotonic():
        _negative_cache.pop(npc_id, None)
        return False
    return True


# After the wiki fails to answer (429s, outages) wait this long before asking
# again for the same id, so a busy page cannot turn into a stream of retries.
_RETRY_AFTER_ERROR_SECONDS = 300


def _remember_missing(npc_id: int, ttl: float = _NEGATIVE_TTL_SECONDS) -> None:
    if len(_negative_cache) >= _MAX_NEGATIVE_ENTRIES:
        _negative_cache.clear()
    _negative_cache[npc_id] = time.monotonic() + ttl


def normalize_npc_image(image):
    """Contain-fit ``image`` onto a transparent NPC_IMG_CANONICAL_SIZE canvas, centered."""
    from PIL import Image

    image = image.convert("RGBA")
    fitted = image.copy()
    fitted.thumbnail(NPC_IMG_CANONICAL_SIZE, Image.LANCZOS)
    canvas = Image.new("RGBA", NPC_IMG_CANONICAL_SIZE, (0, 0, 0, 0))
    offset = (
        (NPC_IMG_CANONICAL_SIZE[0] - fitted.width) // 2,
        (NPC_IMG_CANONICAL_SIZE[1] - fitted.height) // 2,
    )
    canvas.paste(fitted, offset, fitted)
    return canvas


def wiki_title_candidates(npc_name: str) -> List[str]:
    """Wiki page titles to try for an NPC name, most likely first.

    The wiki only cares about the case of the first letter, so the name as
    stored, with/without "The", and in sentence case cover nearly every row.
    """
    name = (npc_name or "").strip()
    if not name or name.casefold() in NO_WIKI_ART:
        return []
    candidates: List[str] = []
    override = WIKI_TITLE_OVERRIDES.get(name.casefold())
    if override:
        candidates.append(override)
    candidates.append(name)
    if name.casefold().startswith("the "):
        candidates.append(name[4:])
    else:
        candidates.append(f"The {name}")
    sentence = name[:1] + name[1:].lower()
    candidates.append(sentence)
    # "Cow (hard)", "Vardorvis (Awakened)": the base creature's page, last,
    # since its picture is a stand-in rather than this variant's own.
    base = re.sub(r"\s*\([^)]*\)\s*$", "", name)
    if base and base != name:
        candidates.append(base)
    seen: set[str] = set()
    unique: List[str] = []
    for candidate in candidates:
        key = candidate.replace("_", " ")
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


async def _wiki_query(http: aiohttp.ClientSession, **params) -> dict:
    params = {"action": "query", "format": "json", "formatversion": "2", **params}
    async with http.get(WIKI_API, params=params, timeout=_HTTP_TIMEOUT) as response:
        if response.status != 200:
            raise _WikiUnavailable(f"wiki answered {response.status}")
        return await response.json(content_type=None)


class _WikiUnavailable(Exception):
    """The wiki could not answer (not "it has no picture")."""


async def _file_thumb(http: aiohttp.ClientSession, file_title: str) -> Optional[str]:
    """Thumbnail URL of a wiki file if it exists and is big enough to be art."""
    data = await _wiki_query(
        http, titles=file_title, prop="imageinfo", iiprop="url|size", iiurlwidth=str(_WIKI_THUMB_SIZE),
    )
    for page in data.get("query", {}).get("pages", []):
        if page.get("missing"):
            continue
        info = (page.get("imageinfo") or [{}])[0]
        if (info.get("width") or 0) < _MIN_ART_WIDTH:
            continue
        return info.get("thumburl") or info.get("url")
    return None


async def resolve_wiki_image(npc_name: str, http: aiohttp.ClientSession) -> Optional[str]:
    """The URL of the wiki's picture for ``npc_name``, or None if it has none.

    For each title candidate, the page's own picture (what its infobox shows),
    unless that is a holiday swap, then ``File:<Title>.png``. Raises
    ``_WikiUnavailable`` when the wiki could not be asked, so a network blip is
    not remembered as "no picture".
    """
    for title in wiki_title_candidates(npc_name):
        data = await _wiki_query(
            http, titles=title, redirects="1", prop="pageimages",
            piprop="name|thumbnail", pithumbsize=str(_WIKI_THUMB_SIZE),
        )
        pages = data.get("query", {}).get("pages", [])
        page = pages[0] if pages else {}
        if page.get("missing") or page.get("invalid"):
            continue
        resolved_title = page.get("title") or title
        image_name = page.get("pageimage") or ""
        thumb = (page.get("thumbnail") or {}).get("source")
        size = page.get("thumbnail") or {}
        big_enough = max(size.get("width") or 0, size.get("height") or 0) >= _MIN_ART_WIDTH
        if thumb and image_name and big_enough and not _SEASONAL_RE.search(image_name):
            return thumb
        # The page exists but its picture is seasonal or missing: the file
        # named after the page is usually the everyday infobox picture.
        direct = await _file_thumb(http, f"File:{resolved_title}.png")
        if direct:
            return direct
    return None


def _write_png(image, path: str) -> bool:
    ensure_public_dir(os.path.dirname(path))
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        image.save(tmp_path, "PNG")
        try:
            os.chmod(tmp_path, 0o666)
        except OSError:
            pass
        os.replace(tmp_path, path)
        return True
    except OSError as exc:
        # The failure that matters: an unwritable directory degrades to the
        # placeholder silently, which is how ticket 610's gap went unseen.
        logger.warning("Could not write NPC art %s: %s", path, exc)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False


async def fetch_npc_image(
    npc_id: int, npc_name: str, http: aiohttp.ClientSession | None = None,
) -> Optional[bool]:
    """Download, normalize and save the wiki's picture for one NPC.

    True: saved (or already on disk). False: the wiki has no picture for it
    (remembered for a while). None: the wiki could not be asked; try again
    later. Never raises.
    """
    npc_id = int(npc_id)
    if npc_image_exists(npc_id):
        return True
    if _negatively_cached(npc_id):
        return False
    owns = http is None
    try:
        if owns:
            http = aiohttp.ClientSession(headers={"User-Agent": WIKI_USER_AGENT})
        try:
            url = await resolve_wiki_image(npc_name, http)
        except (_WikiUnavailable, aiohttp.ClientError, TimeoutError) as exc:
            logger.info("NPC art lookup for %s (%r) failed: %s", npc_id, npc_name, exc)
            _remember_missing(npc_id, _RETRY_AFTER_ERROR_SECONDS)
            return None
        if not url:
            _remember_missing(npc_id)
            return False
        async with http.get(url, timeout=_HTTP_TIMEOUT) as response:
            if response.status != 200:
                return None
            data = await response.read()
        from PIL import Image

        image = normalize_npc_image(Image.open(BytesIO(data)))
        return _write_png(image, npc_image_path(npc_id))
    except Exception as exc:  # noqa: BLE001 - art is never worth an error
        logger.warning("NPC art fetch for %s (%r) failed: %s", npc_id, npc_name, exc)
        return None
    finally:
        if owns and http is not None:
            await http.close()


def fallback_names(npc_name: str) -> List[str]:
    """Names of sibling rows whose art may stand in for ``npc_name``, best first.

    An awakened boss borrows its parent; a Doom level the boss; a raid mode
    the raid's normal mode; a Sepulchre floor the Sepulchre; a row spelled
    without its article ("Leviathan") the row spelled with it; a row sharing
    its name with others ("Mummy") any of them. May include ``npc_name``
    itself: callers skip the row by id.
    """
    from utils.hof import (
        DOOM_CANONICAL, RAID_GROUPS, awakened_parent, canonical_display_name,
        is_doom_variant, npc_name_candidates,
    )

    name = (npc_name or "").strip()
    if not name:
        return []
    names: List[str] = []
    parent = awakened_parent(name)
    if parent:
        names.append(parent)
    if is_doom_variant(name):
        names.append(DOOM_CANONICAL)
    canonical = canonical_display_name(name)
    names.extend(RAID_GROUPS.get(canonical) or [])
    names.append(canonical)
    names.extend(npc_name_candidates(name))
    # Other rows with the very same name ("Mummy" has fourteen ids): the
    # caller skips the row itself by id.
    names.append(name)
    out: List[str] = []
    for candidate in names:
        for spelling in npc_name_candidates(candidate):
            if spelling not in out:
                out.append(spelling)
    return out


def is_variant_name(npc_name: str) -> bool:
    """A mode or level of another row (awakened boss, Doom level, raid mode,
    Sepulchre floor), whose art should match that row's rather than whatever
    the wiki shows for it."""
    from utils.hof import DOOM_CANONICAL, awakened_parent, canonical_display_name, is_doom_variant

    name = (npc_name or "").strip()
    if not name:
        return False
    if awakened_parent(name):
        return True
    if is_doom_variant(name):
        return name.casefold() != DOOM_CANONICAL.casefold()
    return canonical_display_name(name).casefold() != name.casefold()


def fallback_npc_id(session, npc_id: int, npc_name: str) -> Optional[int]:
    """The id of a sibling NPC row that has art on disk, or None."""
    from db.models import NpcList

    for name in fallback_names(npc_name):
        rows = session.query(NpcList.npc_id).filter(NpcList.npc_name == name).all()
        for (other_id,) in rows:
            if other_id is not None and int(other_id) != int(npc_id) and npc_image_exists(other_id):
                return int(other_id)
    return None


def copy_fallback_image(source_id: int, npc_id: int) -> bool:
    """Save a sibling's art as this NPC's own file."""
    path = npc_image_path(npc_id)
    ensure_public_dir(NPC_IMG_DIR)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        shutil.copyfile(npc_image_path(source_id), tmp_path)
        try:
            os.chmod(tmp_path, 0o666)
        except OSError:
            pass
        os.replace(tmp_path, path)
        return True
    except OSError as exc:
        logger.warning("Could not copy NPC art %s -> %s: %s", source_id, npc_id, exc)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False


async def ensure_npc_image(
    npc_id, npc_name: str | None = None, session=None,
    http: aiohttp.ClientSession | None = None,
) -> bool:
    """Make sure ``npcdb/{npc_id}.png`` exists. Returns whether it does now.

    Order: on disk; the wiki's picture; a sibling row's art (only when the wiki
    answered that it has none, so a wiki outage never pins a stand-in over
    real art). Never raises.
    """
    try:
        npc_id = int(npc_id)
    except (TypeError, ValueError):
        return False
    if npc_image_exists(npc_id):
        return True
    owns_session = False
    try:
        if npc_name is None or session is None:
            from db.models import NpcList, Session

            if session is None:
                session = Session()
                owns_session = True
            if npc_name is None:
                npc_name = session.query(NpcList.npc_name).filter(NpcList.npc_id == npc_id).scalar()
        if not npc_name:
            return False
        if is_variant_name(npc_name):
            source = fallback_npc_id(session, npc_id, npc_name)
            if source is not None:
                return copy_fallback_image(source, npc_id)
        fetched = await fetch_npc_image(npc_id, npc_name, http)
        if fetched:
            return True
        if fetched is None:
            return False
        source = fallback_npc_id(session, npc_id, npc_name)
        if source is not None:
            return copy_fallback_image(source, npc_id)
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("ensure_npc_image(%s) failed: %s", npc_id, exc)
        return False
    finally:
        if owns_session:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass


async def ensure_npc_images(npcs: Iterable[tuple[int, str]], session, concurrency: int = 4) -> dict:
    """Backfill helper: ensure art for many (npc_id, npc_name) pairs.

    Returns {"present", "fetched", "fallback", "missing", "unavailable"} counts
    and the ids in each bucket.
    """
    import asyncio

    names = {int(i): n for i, n in npcs}
    result = {k: [] for k in ("present", "fetched", "fallback", "missing", "unavailable")}
    sem = asyncio.Semaphore(concurrency)
    # Variants take their sibling's art when it is already on disk.
    for npc_id, name in names.items():
        if not npc_image_exists(npc_id) and is_variant_name(name):
            source = fallback_npc_id(session, npc_id, name)
            if source is not None and copy_fallback_image(source, npc_id):
                result["fallback"].append(npc_id)
    async with aiohttp.ClientSession(headers={"User-Agent": WIKI_USER_AGENT}) as http:
        async def one(npc_id, name):
            if npc_image_exists(npc_id):
                if npc_id not in result["fallback"]:
                    result["present"].append(npc_id)
                return
            async with sem:
                fetched = await fetch_npc_image(npc_id, name, http)
            if fetched:
                result["fetched"].append(npc_id)
            elif fetched is None:
                result["unavailable"].append(npc_id)
            else:
                result["missing"].append(npc_id)

        await asyncio.gather(*(one(i, n) for i, n in names.items()))
    # Stand-ins second, so a sibling fetched in this same run can lend its art.
    for npc_id in list(result["missing"]):
        source = fallback_npc_id(session, npc_id, names[npc_id])
        if source is not None and copy_fallback_image(source, npc_id):
            result["missing"].remove(npc_id)
            result["fallback"].append(npc_id)
    return result
