from io import BytesIO
import json
import os
import re
import time
from datetime import datetime
import aiohttp
import interactions
from dateutil.relativedelta import relativedelta
from PIL import Image, ImageFont, ImageDraw
from db import NpcList, session, models
# OSRS player-name equivalence lives in utils/rsn.py, which has no db imports
# (the Data API cannot import this module first -- see its docstring).
from utils.rsn import (  # noqa: F401  (re-exported)
    better_spelling,
    find_player_by_rsn,
    normalize_claim_rsn_input,
    normalize_player_display_equivalence,
    pick_player_by_rsn,
    player_name_search_expr,
    rsn_contains,
)

DOCS_FOLDER = os.path.join(os.getcwd(), 'templates/docs')

def format_time_since_update(datetime_object):
    """ 
        Returns a discord-formatted timestamp like '15 seconds ago' or 'in 3 days',
        which is non-timezone-specific.
    """
    # Convert the DateTime object to a Unix timestamp
    if datetime_object:
        unix_timestamp = int(datetime_object.timestamp())
    else:
        unix_timestamp = int(time.time())  # Default to current time if date_updated is None

    # Format the timestamp for Discord
    return f"<t:{unix_timestamp}:R>"

def format_number(number):
    if not number:
        return "0"
    try:
        number = number.decode('utf-8')
    except:
        pass
    try:
        number = int(float(number))
    except:
        number = int(number)
    if number >= 1_000_000_000:
        return f"{number / 1_000_000_000:.3f}B"
    elif number >= 1_000_000:
        return f"{number / 1_000_000:.2f}M"
    elif number >= 1_000:
        return f"{number / 1_000:.2f}K"
    else:
        return f"{number:,}"



def format_exact_value(number) -> str:
    """A GP amount in full with thousands separators: 20091 -> "20,091".

    What the embed editor documents and previews for {total_value}; the short
    form ("20.09K") is format_number, behind {item_value}.
    """
    try:
        return f"{int(float(number or 0)):,}"
    except (TypeError, ValueError):
        return "0"

def get_current_partition() -> int:
    """
        Returns the naming scheme for a partition of drops
        Based on the current month
    """
    now = datetime.now()
    return now.year * 100 + now.month

def normalize_npc_name(npc_name: str):
    return npc_name.replace(" ", "_").strip()

def get_true_boss_name(npc_name: str):
    """
        Returns the name of the NPC we are storing in the database for a given npc name passed;
        generally coming from an adventure log message.

        Runs on its OWN short-lived session. These are pure reads, but a read
        on the module-global scoped session autobegins a transaction that this
        function never ends — and its caller (adventure_log) runs inside the
        long-lived webhook consumer, whose only scoped-session cleanup is gated
        on the worker being idle and fires at most once a minute. Each lookup
        therefore pinned a pooled connection with an idle transaction.
    """
    from db.models.base import Session

    if npc_name == "Theatre of Blood Hard Mode":
        npc_name = "Theatre of Blood: Hard Mode"
    with Session() as session:
        return _lookup_boss_name(session, npc_name)


def _lookup_boss_name(session, npc_name: str):
    # Multi-boss encounters resolve to the encounter row BEFORE the exact-name
    # lookup: "Crystalline Hunllef" and "Corrupted Hunllef" have npc_list rows
    # of their own, so an exact match would store Gauntlet PBs on the boss id
    # while the loot path uses the activity id — the split PB boards the
    # adventure log kept re-creating.
    from utils.npc_names import canonical_encounter_name

    npc_name = canonical_encounter_name(npc_name)
    npc = session.query(NpcList).filter(NpcList.npc_name == npc_name).first()
    if npc:
        print("Found an exact match for", npc_name, "in the database:", npc.npc_name, npc.npc_id)
        return npc.npc_name, npc.npc_id
    else:
        # Normalized match (suggestion #50): same match key ⇒ same boss
        # (spelling, punctuation, "The " article and alias variants like
        # Crystalline Hunllef → The Gauntlet), preferring the encounter's own
        # spelling and then the id that already has tracked data — instead of
        # the prefix guess below.
        from sqlalchemy import bindparam
        from sqlalchemy import text as _text

        from utils.npc_names import (
            npc_match_variants,
            npc_primary_rank_sql_expr,
            npc_primary_variants,
            npc_slug_sql_expr,
        )

        variants = npc_match_variants(npc_name)
        if variants:
            row = session.execute(
                _text(
                    f"SELECT n.npc_id, n.npc_name, "
                    f"       EXISTS(SELECT 1 FROM player_npc_hourly_totals t "
                    f"              WHERE t.npc_id = n.npc_id) AS tracked "
                    f"FROM npc_list n WHERE {npc_slug_sql_expr('n.npc_name')} IN :variants "
                    f"ORDER BY {npc_primary_rank_sql_expr('n.npc_name')} ASC, "
                    f"         tracked DESC, n.npc_id ASC LIMIT 1"
                ).bindparams(
                    bindparam("variants", expanding=True),
                    bindparam("primary_variants", expanding=True),
                ),
                {"variants": variants, "primary_variants": npc_primary_variants(npc_name)},
            ).first()
            if row:
                print("Found a normalized match for", npc_name, "in the database:", row[1], row[0])
                return row[1], int(row[0])
        ## Try to find a more specific row that EXTENDS this name, e.g.
        ## "Doom of Mokhaiotl" → "Doom of Mokhaiotl (Level 3)". Anchored to the
        ## start on purpose: an unanchored "%name%" matched anything merely
        ## mentioning the boss, so "Wintertodt" resolved to "Reward cart
        ## (Wintertodt)" and "Hallowed Sepulchre" to "Coffin (Hallowed
        ## Sepulchre)" — storing kills against scenery instead of the boss.
        npc = session.query(NpcList).filter(NpcList.npc_name.ilike(f"{npc_name}%")).first()
        if npc:
            print("Found a close match for", npc_name, "in the database:", npc.npc_name, npc.npc_id)
            return npc.npc_name, npc.npc_id
        else:
            print("No match found for", npc_name, "in the database")
            return "Unknown", None


async def get_command_id(bot: interactions.Client, command_name: str):
    """
        Attempts to return the Discord ID for the passed 
        command name based on the context of the bot being used,
        incase the client is changed which would result in new command IDs
    """
    try:
        commands = bot.application_commands
        if commands:
            for command in commands:
                cmd_name = command.get_localised_name("en")
                if cmd_name == command_name:
                    return command.cmd_id[0]
        return "`command not yet added`"
    except Exception as e:
        print("Couldn't retrieve the ID for the command")
        print("Exception:", e)


def get_extension_from_content_type(content_type):
    if content_type and '/' in content_type:
        # Map common content types to standard extensions
        content_type_lower = content_type.lower()
        if 'jpeg' in content_type_lower or content_type_lower == 'image/jpg':
            return 'jpg'
        elif 'png' in content_type_lower:
            return 'png'
        elif 'gif' in content_type_lower:
            return 'gif'
        elif 'webp' in content_type_lower:
            return 'webp'
        else:
            # Default case - extract after the slash but ensure it's a valid extension
            ext = content_type.split('/')[-1]
            # Remove any additional parameters (e.g., "jpeg; charset=utf-8")
            ext = ext.split(';')[0].strip()
            return ext if ext in ['jpg', 'jpeg', 'png', 'gif', 'webp'] else 'jpg'
    return 'jpg'  # Default to jpg if content type is not provided


NPC_IMG_DIR = '/store/droptracker/disc/static/assets/img/npcdb'
# All HOF thumbnails are contain-fit onto a square canvas of this size so
# wildly different wiki thumbnail aspect ratios (174px-688px tall, all at a
# fixed 280px width) don't render as inconsistently-sized boss icons.
NPC_IMG_CANONICAL_SIZE = (280, 280)


def normalize_npc_image(image: Image.Image) -> Image.Image:
    """Contain-fit `image` onto a transparent NPC_IMG_CANONICAL_SIZE canvas, centered."""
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


async def get_npc_image_url(npc_name, npc_id):
    """
        Requires the EXACT npc name be passed, and may (oftentimes) fail due to different pathing on the RS wiki.
        Downloads the wiki thumbnail (if not already cached on disk), normalizes it to
        NPC_IMG_CANONICAL_SIZE, and returns the CDN URL. Returns None if the image
        could not be fetched.
    """
    os.makedirs(NPC_IMG_DIR, exist_ok=True)
    file_path = f"{NPC_IMG_DIR}/{npc_id}.png"
    cdn_url = f"https://www.droptracker.io/img/npcdb/{npc_id}.png"
    if os.path.exists(file_path):
        return cdn_url
    try:
        normalized_name = normalize_npc_name(npc_name)
        url = f"https://oldschool.runescape.wiki/images/thumb/{normalized_name}.png/280px-{normalized_name}.png"
        async with aiohttp.ClientSession() as http_session:
            async with http_session.get(url) as response:
                if response.status != 200:
                    print(f"Failed to fetch image for npc {npc_name}. HTTP status: {response.status}")
                    return None
                image_data = await response.read()
        image = Image.open(BytesIO(image_data))
        normalized_image = normalize_npc_image(image)
        normalized_image.save(file_path, "PNG")
        return cdn_url
    except Exception as e:
        print("We were unable to load the npc image:", e)
        return None


# Discord renders an embed *title* as plain text — masked links, bold, code
# ticks and the rest all show up with their markers intact. Descriptions and
# field values DO render markdown, so this flattening is title-only.
#
# The masked-link case is the one that bites: {player_name} resolves to
# `[Name](profile_url)` (utils/site_urls.player_link), which reads fine in a
# description but lands in a title as literal brackets and a raw URL.
_TITLE_MD_LINK = re.compile(r"\[([^\[\]]*)\]\(\s*<?[^)\s]*>?(?:\s+\"[^\"]*\")?\s*\)")

# Paired emphasis markers only, so a lone marker character survives. Single
# `_underscore_` is deliberately absent: OSRS display names legitimately
# contain underscores (the plugin submits `Beast_Owned`), and stripping them
# would corrupt names for the sake of an italic nobody writes in a title.
_TITLE_MD_MARKERS = (
    re.compile(r"\*\*\*(.+?)\*\*\*", re.S),
    re.compile(r"\*\*(.+?)\*\*", re.S),
    re.compile(r"\*(.+?)\*", re.S),
    re.compile(r"___(.+?)___", re.S),
    re.compile(r"__(.+?)__", re.S),
    re.compile(r"~~(.+?)~~", re.S),
    re.compile(r"`+([^`]+)`+"),
)


def strip_title_markdown(text):
    """Flatten Discord markdown that an embed title cannot render.

    ``[Name](url)`` becomes ``Name``; ``**bold**``, ``~~strike~~`` and
    `` `code` `` lose their markers. Everything else is left alone.
    """
    if not text:
        return text
    out = _TITLE_MD_LINK.sub(r"\1", str(text))
    for pattern in _TITLE_MD_MARKERS:
        out = pattern.sub(r"\1", out)
    return out


def _wiki_url(name) -> str:
    return f"https://oldschool.runescape.wiki/w/{str(name or '').replace(' ', '_')}"


_URL_TOKEN = re.compile(r"\{[A-Za-z0-9_]+\}")
# Reserved characters a template's own text may use as URL syntax. Anything
# else that cannot appear in a URL (a space, a quote, a backtick) is escaped.
_URL_TEMPLATE_SAFE = "!#$%&'()*+,/:;=?@[]~"
_STRAY_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")


def _escape_url_text(text) -> str:
    from urllib.parse import quote

    return quote(_STRAY_PERCENT.sub("%25", str(text)), safe=_URL_TEMPLATE_SAFE)


def fill_url_template(template, value_dict, schemes=("http", "https")) -> str:
    """Substitute placeholders into an embed URL, keeping the result a URL.

    Returns a well-formed URL, or "" when there is none to send: an empty
    ``{image_url}``, a token this sender has no value for, a scheme outside
    ``schemes``. Discord refuses the whole message for an embed URL it cannot
    parse (400 URL_TYPE_INVALID_URL), so a bad link must cost only the link.

    Values are percent-encoded: ``{item_name}`` is "Bandos chestplate", and a
    space in the link is exactly that 400. A group's edited drop Title URL
    kept every one of its drops out of Discord from 2026-09-23 this way
    (AstralStar, group 126). A value that is itself the whole URL
    (``{image_url}`` on its own) goes in as it is.
    """
    from urllib.parse import quote, urlparse

    template = str(template or "").strip()
    if not template:
        return ""
    parts = []
    pos = 0
    for match in _URL_TOKEN.finditer(template):
        parts.append(_escape_url_text(template[pos:match.start()]))
        value = value_dict.get(match.group(0))
        if value is None:
            return ""
        value = str(value).strip()
        if match.start() == 0 and value.lower().startswith(("http://", "https://")):
            parts.append(_escape_url_text(value))
        else:
            # A markdown value ({player_name} is a link) contributes its text.
            parts.append(quote(strip_title_markdown(value) or "", safe=""))
        pos = match.end()
    parts.append(_escape_url_text(template[pos:]))
    url = "".join(parts)
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in schemes or not parsed.netloc:
        return ""
    return url


# Discord cannot show a video as an embed image; the senders that map
# {image_url} to the clip's URL keep posting the clip as a file instead.
_VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov", ".m4v")


def fill_image_url(template, value_dict) -> str:
    """The embed's large image: ``fill_url_template`` minus video URLs."""
    from urllib.parse import urlparse

    url = fill_url_template(template, value_dict, schemes=("http", "https", "attachment"))
    if url and urlparse(url).path.lower().endswith(_VIDEO_EXTENSIONS):
        return ""
    return url


def embed_image_to_attachment(embed, filenames) -> bool:
    """Show an uploaded file inside ``embed`` instead of above it.

    A template whose large image is ``{image_url}`` comes out of
    ``replace_placeholders`` with the screenshot's public URL, while the
    sender also uploads that screenshot as a file, which Discord draws above
    the embed. When one of ``filenames`` is the file that URL names, the
    image is pointed at the upload (``attachment://name``) and Discord shows
    it once, inside the embed (suggestion #289). Any other image (a banner,
    say) is left alone. Returns whether it changed the embed.
    """
    from urllib.parse import unquote, urlparse

    image = getattr(embed, "image", None) if embed is not None else None
    url = str(getattr(image, "url", None) or "")
    if not url or url.startswith("attachment://"):
        return False
    try:
        name = os.path.basename(unquote(urlparse(url).path))
    except ValueError:
        return False
    if not name:
        return False
    for filename in filenames or ():
        if filename and str(filename) == name:
            image.url = f"attachment://{name}"
            return True
    return False


_TITLE_WHITESPACE = re.compile(r"\s+")


def tidy_title(text):
    """Collapse the whitespace an empty placeholder leaves behind.

    ``{item_emoji} {item_name}`` resolves to ``" Abyssal whip"`` for an item
    with no glyph — and Discord renders that leading space. A title is one line
    by construction, so collapsing runs and trimming can only remove whitespace
    no template meant to keep. Applied after substitution, never before: the
    template itself is what the editor round-trips.
    """
    return _TITLE_WHITESPACE.sub(" ", str(text or "")).strip()


_known_token_re = None


def _known_token_pattern():
    """Every documented token except the ``{group_points_*}`` family.

    Built lazily from ``services.component_layout.TOKEN_DOCS`` (the editor's
    catalogue) so a token added there is covered here without a second list.
    The group-points tokens are excluded on purpose: a leftover one is the
    signal ``_finalize_group_points_embed`` and the Modify Entry rebuild use to
    drop the whole field when no points were awarded.
    """
    global _known_token_re
    if _known_token_re is None:
        try:
            from services.component_layout import TOKEN_DOCS
            names = [n for n in TOKEN_DOCS if not n.startswith("group_points_")]
        except Exception:
            names = []
        _known_token_re = (
            re.compile("|".join(re.escape("{%s}" % n) for n in sorted(names, key=len, reverse=True)))
            if names else re.compile(r"(?!)")
        )
    return _known_token_re


def strip_known_tokens(text):
    """Blank any documented token the sender left unresolved.

    A template is shared across every path that sends its type, and not every
    path knows every value. Sending the literal ``{kill_count}`` is never what
    the group meant; an empty value is. Brace text that is not a documented
    token (a group's own prose) is left alone.
    """
    if not text or "{" not in str(text):
        return text
    return _known_token_pattern().sub("", str(text))


# What ``str(None)`` leaves behind once a sender has stringified (and maybe
# backticked) a missing value: "None", "`None`". Compared case-folded.
_MISSING_VALUE_TEXT = {"none", "null"}

# Tokens carrying text a player chose. An RSN can genuinely be "None", so these
# are only missing when the value really is None, never by its text.
_FREE_TEXT_TOKEN_PARTS = ("player_name", "rsn", "team_name", "group_name", "display_name")


def is_missing_value(token, value):
    """True when ``value`` stands for "no data" rather than something to show.

    Senders build their value maps by hand and many stringify blindly
    (``str(kill_count)``), so a clan-broadcast drop with no KC arrives as the
    text "None". Shown, that reads as a real value; it is never what the group
    meant.
    """
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    if any(part in str(token) for part in _FREE_TEXT_TOKEN_PARTS):
        return False
    return value.strip().strip("`").strip().lower() in _MISSING_VALUE_TEXT


def missing_tokens(value_dict):
    """The tokens in ``value_dict`` whose value is missing (see is_missing_value)."""
    return {k for k, v in (value_dict or {}).items() if is_missing_value(k, v)}


def _mentions_any(text, tokens):
    return bool(text) and any(t in str(text) for t in tokens)


def _drop_missing_value_parts(embed, missing):
    """Skip the embed parts that exist to show a value this notification lacks.

    A field referencing a missing token goes entirely ("Kill count: None" is
    worse than no field), and so does a description line ("They currently have
    `None` kc at Zulrah"). Title, footer and author are single strings with no
    smaller unit to drop; the caller blanks the token there instead.
    """
    if embed.fields:
        embed.fields = [
            f for f in embed.fields
            if not (_mentions_any(f.name, missing) or _mentions_any(f.value, missing))
        ]
    if embed.description and _mentions_any(embed.description, missing):
        lines = [ln for ln in str(embed.description).split("\n") if not _mentions_any(ln, missing)]
        embed.description = "\n".join(lines).strip() or None


def replace_placeholders(embed: interactions.Embed, value_dict: dict, global_server: bool = False):
    from utils.game_emojis import with_derived_tokens

    value_dict = with_derived_tokens(value_dict)
    missing = missing_tokens(value_dict)
    if missing:
        _drop_missing_value_parts(embed, missing)
        value_dict = {**value_dict, **{k: "" for k in missing}}
    embed = _replace_placeholders(embed, value_dict, global_server)

    # Safety net: whatever this sender could not fill renders as nothing rather
    # than as the raw token (the Modify Entry rebuild once printed
    # "{item_emoji} Elidinis' ward"). URLs are not touched here; a blanked
    # token would leave a half-URL, and those have their own checks.
    if embed.title:
        stripped = strip_known_tokens(embed.title)
        if stripped != embed.title:
            embed.title = tidy_title(stripped) or None
    if embed.description:
        stripped = strip_known_tokens(embed.description)
        if stripped != embed.description:
            embed.description = stripped.strip() or None
    if embed.footer and embed.footer.text:
        embed.footer.text = strip_known_tokens(embed.footer.text)
    author = getattr(embed, "author", None)
    if author and getattr(author, "name", None):
        author.name = strip_known_tokens(author.name)
    if embed.fields:
        kept = []
        for field in embed.fields:
            name = strip_known_tokens(field.name or "")
            value = strip_known_tokens(field.value or "")
            if str(value).strip() == "":
                continue
            # Discord rejects the whole embed for a field with an empty name.
            field.name = name if str(name).strip() else "​"
            field.value = value
            kept.append(field)
        embed.fields = kept
    return embed


def _replace_placeholders(embed: interactions.Embed, value_dict: dict, global_server: bool = False):

    # Replace placeholders in the embed title
    #print("replace_placeholders called with value_dict:", value_dict)
    if embed.title:
        # A stored template url (group_embeds.url) wins and may carry its own
        # placeholders. Only when it is blank do we fall back to the historical
        # behaviour: link the title at the wiki page for whichever of
        # {npc_name}/{item_name} the *template* mentioned.
        custom_url = embed.url
        title_has_npc = "{npc_name}" in embed.title
        title_has_item = "{item_name}" in embed.title

        embed.title = tidy_title(
            strip_title_markdown(replace_placeholders_in_text(embed.title, value_dict))
        )

        # Discord rejects the whole embed for a malformed url, so a template
        # url that does not come out as one is dropped rather than sent.
        resolved_url = fill_url_template(custom_url, value_dict) if custom_url else ""

        if resolved_url:
            embed.url = resolved_url
        elif title_has_npc:
            embed.url = _wiki_url(value_dict.get("{npc_name}", ""))
        elif title_has_item:
            embed.url = _wiki_url(value_dict.get("{item_name}", ""))
        else:
            embed.url = None
    elif embed.url:
        # No title to hang it on, but Discord still validates it.
        embed.url = fill_url_template(embed.url, value_dict) or None

    # Replace placeholders in the embed description
    if embed.description:
        if "{kc_received}" in embed.description:
            if (value_dict.get("{kc_received}", None) == "n/a" or value_dict.get("{npc_name}", None) == "unknown"):
                embed.description = None
            else:
                embed.description = replace_placeholders_in_text(embed.description, value_dict)
        else:
            embed.description = replace_placeholders_in_text(embed.description, value_dict)
    
    # Replace placeholders in the embed footer
    if embed.footer and embed.footer.text:
        embed.footer.text = replace_placeholders_in_text(embed.footer.text, value_dict)
    
    # Replace placeholders in each field's name and value.
    # Build a new field list to avoid index/pop skipping issues.
    if embed.fields:
        kept_fields = []
        group_point_placeholders = (
            "{group_points_awarded}",
            "{group_points_receiver_total}",
            "{group_points_member_count}",
            "{group_points_members_awarded}",
        )
        for field in embed.fields:
            field_name = field.name or ""
            field_value = field.value or ""

            if global_server and "Group" in field_name:
                continue

            if field_name:
                field_name = replace_placeholders_in_text(field_name, value_dict)

            if field_name == "Source:" and value_dict.get("{kill_count}", None) in (None, ""):
                continue

            if field_value:
                field_values = value_dict
                if field_value == "{team_size}":
                    team_size = value_dict.get("{team_size}", None)
                    # Suffix in a local copy: mutating value_dict would compound
                    # into "4 players players" on a second field that references
                    # {team_size}, and a template can carry one even when the
                    # caller supplies no team size at all.
                    if team_size is not None and team_size != "Solo":
                        field_values = {**value_dict, "{team_size}": f"{team_size} players"}
                field_value = replace_placeholders_in_text(field_value, field_values)

            # If group-point placeholders are still present after replacement,
            # data was unavailable for this event; suppress that field.
            combined = f"{field_name} {field_value}"
            if any(placeholder in combined for placeholder in group_point_placeholders):
                continue

            if str(field_value).strip() == "":
                continue

            field.name = field_name
            field.value = field_value
            kept_fields.append(field)
        embed.fields = kept_fields
    
    # Replace placeholders in the embed's thumbnail URL
    if embed.thumbnail and embed.thumbnail.url:
        if "{item_id}" in embed.thumbnail.url:
            item_id = value_dict.get("{item_id}", None)
            if item_id: 
                embed.thumbnail.url = f"https://static.runelite.net/cache/item/icon/{item_id}.png"
        else:
            thumbnail_url = fill_url_template(
                embed.thumbnail.url, value_dict, schemes=("http", "https", "attachment")
            )
            if thumbnail_url:
                embed.thumbnail.url = thumbnail_url
            else:
                embed.thumbnail = None

    # The large image, as the group's template sets it ("Large image URL").
    # Usually {image_url}: the senders then point it at the uploaded
    # screenshot (embed_image_to_attachment) so it shows inside the embed.
    # A token with no value, or a video, leaves no image rather than a
    # broken one.
    if embed.image and embed.image.url:
        image_url = fill_image_url(embed.image.url, value_dict)
        if image_url:
            embed.image.url = image_url
        else:
            embed.image = None
    return embed

_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"(?<!`)`[^`\n]+`(?!`)")


def _replace_inside_code(text, placeholder, value, inline=False):
    """``placeholder`` -> ``value`` only where it sits inside code: fenced
    blocks, or with ``inline`` single-backtick spans."""
    pattern = _INLINE_CODE_RE if inline else _FENCED_CODE_RE
    return pattern.sub(lambda m: m.group(0).replace(placeholder, value), text)


# Discord markdown that a line starts with: quote, small text, header, list,
# stacked in any order ("> ## ", "- **", ">>> ## "). A ">>> " is matched but
# never repeated: it already quotes everything after it.
_LINE_MARKER_RE = re.compile(r"^\s*(?:(?:>>>|>|-#|#{1,3}|[-*]|\d+\.)\s+)+$")
_BLOCK_QUOTE_RE = re.compile(r"^\s*>>>\s+")
# Markdown that wraps text, longest first so "**" is not read as "*".
_LINE_WRAPPERS = ("***", "**", "__", "~~", "||", "*", "_", "`")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(<?https?://[^)\s>]*>?\)")
_CUSTOM_EMOJI_RE = re.compile(r"<a?:\w+:\d+>\s?")


def plain_markdown(text):
    """``text`` as it should read inside code: links become their label,
    custom emoji and backticks go (code shows them raw)."""
    text = _CUSTOM_EMOJI_RE.sub("", str(text or ""))
    text = _MD_LINK_RE.sub(lambda m: m.group(1), text)
    return text.replace("`", "")


def _spread_multiline(text, placeholder, value):
    """Put a multi-line value in with the template's markdown on every line.

    Discord formatting does not carry over a line break: "> {item_list}"
    quotes the first item only, and "**{item_list}**" or "`{item_list}`"
    breaks at the first newline. So the markdown the template put around the
    placeholder is repeated per line: a line marker ("> ", "-# ", "- ") starts
    every line, a wrapper ("**", "__", "||", "`") wraps every line. Markers
    and wrappers stack: ">>> ## {item_list}" makes every line a heading, and
    "||**{item_list}**||" wraps every line in both (suggestion #292). Inside
    code (a fenced block, or the "`" wrapper) the lines go in as plain text,
    since code shows links and emoji raw.

    A fence that follows other text on its line ("## ```{item_list}```")
    cannot open a code block in Discord, which then shows the backticks, so
    there each line becomes inline code instead.
    """
    def fence(match):
        block = match.group(0)
        if placeholder not in block:
            return block
        line_start = match.string.rfind("\n", 0, match.start()) + 1
        if (match.string[line_start:match.start()].strip()
                and block[3:-3].strip() == placeholder):
            return f"`{placeholder}`"
        plain = plain_markdown(value)
        inner = block[3:-3]
        if inner.startswith(placeholder):
            # "```{item_list}```": the first line right after the fence would
            # be read as the code language and vanish.
            inner = "\n" + inner
        if inner.endswith(placeholder):
            inner = inner + "\n"
        return "```" + inner.replace(placeholder, plain) + "```"

    text = _FENCED_CODE_RE.sub(fence, text)
    if placeholder not in text:
        return text
    items = value.split("\n")
    out = []
    for line in text.split("\n"):
        done = ""
        while placeholder in line:
            idx = line.index(placeholder)
            before, line = line[:idx], line[idx + len(placeholder):]
            # Peel wrappers inside out: "||**{x}**||" -> "**", then "||".
            wrappers = []
            while True:
                wrapper = next((w for w in _LINE_WRAPPERS
                                if before.endswith(w) and line.startswith(w)), "")
                if not wrapper:
                    break
                wrappers.append(wrapper)
                before, line = before[:-len(wrapper)], line[len(wrapper):]
            pieces = list(items)
            if "`" in wrappers:
                pieces = [plain_markdown(p) for p in pieces]
            for wrapper in wrappers:
                pieces = [f"{wrapper}{p}{wrapper}" if p.strip() else p for p in pieces]
            prefix = done + before
            marker = _BLOCK_QUOTE_RE.sub("", prefix) if _LINE_MARKER_RE.match(prefix) else ""
            done = prefix + ("\n" + marker).join(pieces)
        out.append(done + line)
    return "\n".join(out)


def replace_placeholders_in_text(text, value_dict):
    for placeholder, value in value_dict.items():
        try:
            # Missing data renders as nothing, never as the word "None".
            value = "" if is_missing_value(placeholder, value) else str(value)
            if "\n" in value and placeholder in text:
                # A list ({item_list}, {task_list}): the template's markdown
                # around it applies to every line, not just the first.
                text = _spread_multiline(text, placeholder, value)
            if "`" in value and placeholder in text:
                # The value is already inline code: the drop sender's
                # {item_value} is "`1.2M`", or "`3.6M` (3 x `1.2M`)" for a
                # stack. Inside a template's own code (a "```{item_value}```"
                # block, or "`{item_value} gp`") its backticks would close the
                # template's and spill the rest out, so there it goes in bare
                # (suggestion #289). This runs first: "```{x}```" also
                # contains "`{x}`".
                bare = value.replace("`", "")
                text = _replace_inside_code(text, placeholder, bare)
                # A template that just wraps it again, like the stock drop
                # embed's "G/E Value: `{item_value}`", would nest the
                # backticks. The value's own formatting wins, so the
                # template's pair goes.
                text = text.replace(f"`{placeholder}`", value)
                text = _replace_inside_code(text, placeholder, bare, inline=True)
            text = text.replace(placeholder, value)
        except Exception as e:
            text = text
            print("Couldn't replace placeholders in", text, f"using placeholder/value {placeholder}/{value}")
    
    return text

def convert_to_ms(kill_time: str):
    """
    Converts an incoming time from the RuneLite plugin 
    (i.e, 1:33.00 or 00:50.40) to the total milliseconds.
    """
    total_splits = kill_time.count(":")
    
    if total_splits == 1:
        mins, seconds = kill_time.split(":")
        mins = int(mins)
        seconds, ticks = seconds.split(".") if "." in seconds else (seconds, 0)
        seconds = int(seconds)
        ticks = int(ticks)
        total_seconds = seconds + (mins * 60)
        # ticks are in hundredths of a second when present, so multiply by 10 to convert to ms
        ms = (ticks * 10) + (total_seconds * 1000)
        return ms
    
    elif total_splits == 2:
        hours, mins, seconds = kill_time.split(":")
        hours = int(hours)
        mins = int(mins)
        seconds, ticks = seconds.split(".") if "." in seconds else (seconds, 0)
        seconds = int(seconds)
        ticks = int(ticks)
        total_seconds = seconds + (mins * 60) + (hours * 3600)
        ms = (ticks * 10) + (total_seconds * 1000)
        return ms

    return None  # in case of invalid input
    
def convert_from_ms(ms: int):
    """
    Converts a time from total milliseconds to a human-readable format
    (HH:MM:SS.t) where t is tenths of a second.
    """
    # Calculate total hours, minutes, and seconds
    hours = ms // (3600 * 1000)
    ms %= (3600 * 1000)

    minutes = ms // (60 * 1000)
    ms %= (60 * 1000)

    seconds = ms // 1000
    ms %= 1000

    # Remaining ms are tenths of a second
    ticks = ms // 100  # tenths of a second

    # Format based on whether we have hours or just minutes
    if hours > 0:
        return f"{hours}:{minutes:02}:{seconds:02}.{ticks}"
    else:
        return f"{minutes}:{seconds:02}.{ticks}"
    
def parse_authed_users(config):
    authed_users = config.get('authed_users', '[]')  # Default to an empty list if not set
    if isinstance(authed_users, str):
        # Replace single quotes with double quotes to make it valid JSON
        cleaned_authed_users = authed_users.replace("'", '"')
        try:
            authed_users = json.loads(cleaned_authed_users)
        except json.JSONDecodeError:
            # If parsing fails, fallback to an empty list
            authed_users = []
    elif not isinstance(authed_users, list):
        authed_users = []  # Ensure it's a list

    config['authed_users'] = authed_users
    return config

def parse_redis_data(redis_data):
    parsed_data = {}
    for key, value in redis_data.items():
        # Decode the key from bytes to a string
        key = key.decode('utf-8')

        # Try to decode the value based on its format
        try:
            value = value.decode('utf-8')
            
            # If the value is a JSON string (like a list), parse it as JSON
            if value.startswith('[') or value.startswith('{'):
                value = json.loads(value)
            
            # Convert "boolean-like" strings to actual booleans
            elif value in ['true', 'false']:
                value = value == 'true'
            
            # Convert "integer-like" strings to integers
            elif value.isdigit():
                value = int(value)
            
        except Exception as e:
            pass
            # print(f"Error decoding value for {key}: {e}")
        
        # Add the properly decoded key-value pair to the parsed data
        parsed_data[key] = value

    return parsed_data


def parse_stored_sheet(sheet_id_or_url):
    """
    Accepts either a Google Sheet URL or a Sheet ID and returns the sheet ID.
    
    :param sheet_id_or_url: A string that can either be a full Google Sheets URL or just the sheet ID.
    :return: The Google Sheet ID as a string.
    """
    # Regex to match the Google Sheet URL format and capture the ID
    url_pattern = r"https://docs.google.com/spreadsheets/d/([a-zA-Z0-9-_]+)"
    
    match = re.match(url_pattern, sheet_id_or_url)
    
    if match:
        # If it's a URL, extract the ID from the matched group
        return match.group(1)
    else:
        # If it's not a URL, assume it's already a sheet ID
        return sheet_id_or_url
    
def human_readable_time_difference(timestamp_str):
    # Parse the timestamp string into a datetime object
    timestamp = datetime.strptime(timestamp_str, "%Y-%m-%d %H:%M:%S")
    
    # Get the current time
    now = datetime.now()
    
    # Calculate the difference between now and the timestamp
    delta = relativedelta(now, timestamp)
    
    # Create a human-readable format for the time difference
    if delta.years > 0:
        return f"{delta.years} years ago" if delta.years == 1 else f"{delta.years} years ago"
    elif delta.months > 0:
        return f"{delta.months} months ago" if delta.months == 1 else f"{delta.months} months ago"
    elif delta.days > 0:
        return f"{delta.days} days ago" if delta.days == 1 else f"{delta.days} days ago"
    elif delta.hours > 0:
        return f"{delta.hours} hours ago" if delta.hours == 1 else f"{delta.hours} hours ago"
    elif delta.minutes > 0:
        return f"{delta.minutes} minutes ago" if delta.minutes == 1 else f"{delta.minutes} minutes ago"
    else:
        return "just now"


def get_sorted_doc_files():
    doc_files = []
    ## show these files first
    priority_files = ['getting-started.md', 'runelite.md']
    for root, dirs, files in os.walk(DOCS_FOLDER):
        if root == DOCS_FOLDER:
            for file in files:
                if file.endswith('.md'):
                    doc_files.append(file)
        else:
            break
    # Extract priority files
    sorted_doc_files = [file for file in priority_files if file in doc_files]

    # Add the rest of the files (excluding priority files)
    sorted_doc_files += [file for file in doc_files if file.lower() not in priority_files]
    
    return sorted_doc_files

