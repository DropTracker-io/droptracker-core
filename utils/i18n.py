"""Bot translations: same model as the website (web repo lib/i18n/core.ts).

**The English text is the key.** Code keeps its English, wrapped:

    tr("You have no linked accounts.", loc)
    tr("{player} received a drop:", loc, player=mention)
    tr_plural(n, "{count} point", "{count} points", loc)

and ``locales/nl.json`` maps that English to Dutch. A string with no entry
comes out in English, so nothing is ever blank, only untranslated.

Which language a message is in depends on who reads it:

* A reply only one person sees (ephemeral replies, DMs, their own panels):
  that person's language, from :func:`user_locale`. Their stored choice
  (user_configurations ``language``, set on the website's language switch or
  with ``/language``) wins. Otherwise it's the language of their Discord
  client (``ctx.locale``).
* A post to a channel (drop, PB, clog, event posts, boards): the group's
  ``language`` setting, from :func:`group_locale`. The whole server reads it.

Only DEFAULT wording is translated: code constants and the template group's
default designs. Text a group or member wrote themselves (custom embeds,
message variants, event layouts they edited) goes out exactly as written.
Item, NPC and boss names are data and never pass through ``tr``.

Mark strings defined in constants with ``msg("...")`` so the checker
(``scripts/i18n_check.py``) finds them, and translate them where they're used:
``tr(LABELS[kind], loc)``.
"""
from __future__ import annotations

import json
import os
import re
import threading
from typing import Any, Mapping, Optional

LOCALES = ("en", "nl")
DEFAULT_LOCALE = "en"
LOCALE_NAMES = {"en": "English", "nl": "Nederlands"}

#: user_configurations / group_configurations key holding the choice.
LANGUAGE_KEY = "language"

PLURAL_SEP = "|"

_LOCALES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "locales")
_lock = threading.Lock()
_dicts: dict[str, dict[str, str]] = {}
_mtimes: dict[str, float] = {}


def normalize_locale(raw: Any) -> str:
    """Any stored value or Discord locale (``nl``, ``en-US``, ``en-GB``) → a supported locale."""
    if not raw:
        return DEFAULT_LOCALE
    base = re.split(r"[-_]", str(raw).strip().lower())[0]
    return base if base in LOCALES else DEFAULT_LOCALE


def _dictionary(locale: str) -> Mapping[str, str]:
    """The locale's dictionary, reloaded when the file changes (no restart needed for wording fixes)."""
    if locale == DEFAULT_LOCALE:
        return {}
    path = os.path.join(_LOCALES_DIR, f"{locale}.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    with _lock:
        if _mtimes.get(locale) != mtime:
            try:
                with open(path, encoding="utf-8") as fh:
                    _dicts[locale] = json.load(fh)
            except (OSError, ValueError):
                _dicts.setdefault(locale, {})
            _mtimes[locale] = mtime
        return _dicts.get(locale, {})


class _Keep(dict):
    """format_map helper: unknown {names} stay visible instead of raising."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def interpolate(template: str, vars: Mapping[str, Any] | None = None) -> str:
    """Fill ``{name}`` placeholders. Only bare ``{name}`` is touched, so a
    template that also carries the notification placeholder syntax
    (``{player_name}`` etc. filled later by utils/format) survives untouched
    when that name isn't passed here."""
    if not vars:
        return template
    return _PLACEHOLDER.sub(
        lambda m: str(vars[m.group(1)]) if vars.get(m.group(1)) is not None else m.group(0),
        template,
    )


def lookup(english: str, locale: str) -> str:
    """The raw translation (no interpolation); English when missing."""
    if not english or normalize_locale(locale) == DEFAULT_LOCALE:
        return english
    hit = _dictionary(normalize_locale(locale)).get(english)
    return hit if hit else english


def tr(english: str, locale: Optional[str], /, **vars: Any) -> str:
    return interpolate(lookup(english, locale or DEFAULT_LOCALE), vars)


def plural_key(one: str, other: str) -> str:
    return f"{one}{PLURAL_SEP}{other}"


def tr_plural(count: int, one: str, other: str, locale: Optional[str], /, **vars: Any) -> str:
    pair = lookup(plural_key(one, other), locale or DEFAULT_LOCALE)
    if PLURAL_SEP in pair:
        one_t, other_t = pair.split(PLURAL_SEP, 1)
    else:
        one_t, other_t = one, other
    return interpolate(one_t if count == 1 else other_t, {"count": count, **vars})


def msg(english: str) -> str:
    """Marks a string for translation where it's defined; returns it unchanged."""
    return english


def tr_default(text: Optional[str], locale: Optional[str]) -> Optional[str]:
    """Translate a DEFAULT template (a code constant or a template-group row)
    without filling it: its ``{placeholders}`` are left for the notification
    renderer. Never call this on a group's own custom text."""
    if text is None:
        return None
    return lookup(text, locale or DEFAULT_LOCALE)


# --- who reads it -----------------------------------------------------------

def stored_user_locale(session, user_id: Optional[int]) -> Optional[str]:
    """The language a user picked (website switch or /language), or None."""
    if user_id is None:
        return None
    try:
        from db.models import UserConfiguration

        row = (
            session.query(UserConfiguration.config_value)
            .filter(
                UserConfiguration.user_id == user_id,
                UserConfiguration.config_key == LANGUAGE_KEY,
            )
            .first()
        )
    except Exception:
        return None
    return normalize_locale(row[0]) if row and row[0] else None


def user_id_for_discord(session, discord_id: Any) -> Optional[int]:
    try:
        from db.models import User

        row = session.query(User.user_id).filter(User.discord_id == str(discord_id)).first()
    except Exception:
        return None
    return row[0] if row else None


def user_locale(session, *, user_id: Optional[int] = None, discord_id: Any = None, ctx: Any = None) -> str:
    """Language for something only this person reads.

    Stored choice → their Discord client language (``ctx.locale``) → English.
    Pass whatever is at hand: a DropTracker ``user_id``, a Discord id, and/or
    the interaction context.
    """
    if user_id is None and discord_id is None and ctx is not None:
        author = getattr(ctx, "author", None) or getattr(ctx, "user", None)
        discord_id = getattr(author, "id", None)
    if user_id is None and discord_id is not None and session is not None:
        user_id = user_id_for_discord(session, discord_id)
    stored = stored_user_locale(session, user_id) if session is not None else None
    if stored:
        return stored
    return normalize_locale(getattr(ctx, "locale", None)) if ctx is not None else DEFAULT_LOCALE


_ctx_cache: dict[str, tuple[Optional[str], float]] = {}
_CTX_TTL = 120.0


def ctx_locale(ctx: Any) -> str:
    """Language for an interaction reply, for handlers without a session.

    The stored choice is cached per Discord user for two minutes, so a busy
    command doesn't hit the DB on every reply.
    """
    import time

    author = getattr(ctx, "author", None) or getattr(ctx, "user", None)
    discord_id = str(getattr(author, "id", "") or "")
    stored: Optional[str] = None
    if discord_id:
        hit = _ctx_cache.get(discord_id)
        now = time.monotonic()
        if hit and hit[1] > now:
            stored = hit[0]
        else:
            try:
                from db.models.base import db_session

                with db_session() as session:
                    stored = stored_user_locale(session, user_id_for_discord(session, discord_id))
            except Exception:
                stored = None
            _ctx_cache[discord_id] = (stored, now + _CTX_TTL)
    return stored or normalize_locale(getattr(ctx, "locale", None))


def forget_user_locale(discord_id: Any) -> None:
    """Drop the cached choice after the user changes it."""
    _ctx_cache.pop(str(discord_id), None)


def group_locale(session, group_id: Optional[int]) -> str:
    """Language for a post the whole server reads: the group's setting."""
    if not group_id:
        return DEFAULT_LOCALE
    try:
        from utils import group_config as gc

        return normalize_locale(gc.get(session, int(group_id), LANGUAGE_KEY, DEFAULT_LOCALE))
    except Exception:
        return DEFAULT_LOCALE


# --- slash command descriptions -----------------------------------------------

#: Discord caps command and option descriptions at 100 characters.
DESCRIPTION_MAX = 100


def ldesc(english: str) -> Any:
    """A slash command/option description in every language we have.

    ``@slash_command(name="help", description=ldesc("View helpful commands"))``.
    Discord shows each person the description in their client's language;
    command NAMES stay English for everyone (so docs and tickets match).
    Falls back to the plain string when there's no translation (or it would
    break Discord's length limit).
    """
    dutch = lookup(english, "nl")
    if dutch == english or len(dutch) > DESCRIPTION_MAX:
        return english
    try:
        from interactions import LocalisedDesc

        return LocalisedDesc(english_us=english, dutch=dutch)
    except Exception:  # pragma: no cover - interactions missing in some tools
        return english
