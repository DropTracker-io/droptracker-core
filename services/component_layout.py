"""Group-editable Components V2 layouts for notifications.

Groups can already customise the *embed* a notification uses. This is the same
idea for Discord's Components V2, which can do things an embed cannot — put an
image beside text rather than under it, stack several images, add link buttons.

Both systems coexist deliberately. A notification type either has a components
layout marked active for that group, or it falls through to the embed path
exactly as before, so nothing changes for a group that never opts in. Discord
also forbids mixing them: a message carrying the V2 flag may not carry `content`
or `embeds`, so the choice is genuinely either/or per message.

**The layout document.** A flat list of blocks inside one container, rather than
an arbitrary tree. Discord's nesting rules are fiddly (sections take one
accessory, containers cannot hold containers) and a tree would put those rules
in front of a user editing a notification. A flat list covers what these
messages actually look like, and every block maps to exactly one Discord
component::

    {
      "accent_color": "#c8aa6e",
      "blocks": [
        {"type": "text",      "content": "**{player_name}** did a thing"},
        {"type": "separator", "divider": true},
        {"type": "section",   "content": "### {npc_name}", "thumbnail": "{gear_image_url}"},
        {"type": "media",     "urls": ["{image_url}"]},
        {"type": "buttons",   "buttons": [{"label": "Profile", "url": "{player_url}"}]}
      ]
    }

Placeholders are the same ones the embed templates use, resolved with the same
function, so a group moving a template across does not have to relearn anything.

**Empty resolution removes the block.** If ``{gear_image_url}`` resolves to
nothing — most players have no character model — the thumbnail is dropped and
the section renders as plain text, rather than emitting a component with an
empty URL that Discord would reject and thereby losing the whole notification.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

# Discord message flag selecting the V2 renderer.
IS_COMPONENTS_V2 = 1 << 15

# Component type ids.
TYPE_ACTION_ROW = 1
TYPE_BUTTON = 2
TYPE_SECTION = 9
TYPE_TEXT_DISPLAY = 10
TYPE_THUMBNAIL = 11
TYPE_MEDIA_GALLERY = 12
TYPE_SEPARATOR = 14
TYPE_CONTAINER = 17

# ── Discord's limits ─────────────────────────────────────────────────────────
# Exceeding any of these makes Discord reject the whole message, which for a
# notification means the player silently never hears about their achievement.
# They are enforced on save (so the editor can explain) and again on render (so
# a template written before a limit changed cannot break sending).
MAX_BLOCKS = 30
MAX_TEXT_LENGTH = 3500
MAX_TOTAL_TEXT = 3900
MAX_MEDIA_ITEMS = 10
MAX_BUTTONS = 5
MAX_LABEL_LENGTH = 80

BLOCK_TYPES = {"text", "separator", "section", "media", "buttons"}

# Buttons in a notification are links out; interactive styles would need a
# handler on the other end, which a user-authored template cannot provide.
BUTTON_STYLE_LINK = 5

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_PLACEHOLDER_RE = re.compile(r"\{[a-z0-9_]+\}", re.IGNORECASE)


def _substitute_line(text: str, replacements: Dict[str, Any]) -> str:
    """Resolve placeholders the same way the embed templates do."""
    if not text:
        return ""
    try:
        from utils.format import replace_placeholders_in_text

        return replace_placeholders_in_text(text, replacements)
    except Exception:
        # Keeps this module usable (and testable) without the wider app; the
        # semantics are the same simple substitution.
        for key, value in replacements.items():
            try:
                value = str(value)
                if "`" in value:
                    # Already inline code: drop the template's own pair, as
                    # replace_placeholders_in_text does.
                    text = text.replace(f"`{key}`", value)
                text = text.replace(key, value)
            except Exception:
                continue
        return text


def _line_values_are_all_blank(line: str, replacements: Dict[str, Any]) -> bool:
    """True when every placeholder on this line resolves to nothing.

    A line exists to carry a value, so "**Location** {location}" with no
    location should disappear rather than render a heading with nothing under
    it. This is what `replace_placeholders` does for an embed field whose value
    resolves empty, and the reason a label always belongs on the same line as
    the value it introduces.

    Lines carrying a token this notification never defines are left alone —
    the unresolved-token rule below already drops those.
    """
    tokens = _PLACEHOLDER_RE.findall(line)
    if not tokens:
        return False
    saw_known = False
    for token in tokens:
        if token in replacements:
            saw_known = True
            try:
                if str(replacements[token]).strip():
                    return False
            except Exception:
                return False
    return saw_known


def _substitute(text: str, replacements: Dict[str, Any]) -> str:
    """Substitute per line, dropping any line left holding an unresolved token.

    Matches how the event layouts and `replace_placeholders` behave: a template
    line about a value this notification does not have (no group points, no
    previous best) disappears instead of rendering "Previous best: {best_time}".
    Losing a line is right; losing the block would throw away the lines that did
    resolve.
    """
    if not text:
        return ""
    kept = []
    for line in text.split("\n"):
        if _line_values_are_all_blank(line, replacements):
            continue
        resolved = _substitute_line(line, replacements)
        if line.strip() and not resolved.strip():
            continue
        if _PLACEHOLDER_RE.search(resolved):
            continue
        kept.append(resolved)
    return "\n".join(kept).strip()


def _is_resolved_url(url: str) -> bool:
    """True when a URL is usable — non-empty and not a leftover placeholder.

    A placeholder that had no value stays in the string verbatim, and sending
    Discord ``{gear_image_url}`` as a URL fails the whole message.
    """
    if not url or not url.strip():
        return False
    if _PLACEHOLDER_RE.search(url):
        return False
    return url.startswith("http://") or url.startswith("https://") or url.startswith("attachment://")


def parse_accent(value: Any) -> Optional[int]:
    """``"#c8aa6e"`` or an int, to Discord's integer colour. None if unusable."""
    if isinstance(value, int) and 0 <= value <= 0xFFFFFF:
        return value
    if isinstance(value, str):
        match = _HEX_RE.match(value.strip())
        if match:
            return int(match.group(1), 16)
    return None


# ── Validation ───────────────────────────────────────────────────────────────

def validate_layout(layout: Any) -> Tuple[bool, List[str]]:
    """Check a layout document, returning ``(ok, human-readable errors)``.

    Errors are phrased for the person editing the template, not for a log.
    """
    errors: List[str] = []

    if not isinstance(layout, dict):
        return False, ["The layout must be an object."]

    blocks = layout.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        return False, ["Add at least one block to the layout."]
    if len(blocks) > MAX_BLOCKS:
        errors.append(f"Too many blocks ({len(blocks)}); Discord allows up to {MAX_BLOCKS}.")

    if layout.get("accent_color") not in (None, "") and parse_accent(layout.get("accent_color")) is None:
        errors.append("Accent colour must be a hex value like #c8aa6e.")

    total_text = 0
    for index, block in enumerate(blocks[:MAX_BLOCKS], start=1):
        where = f"Block {index}"
        if not isinstance(block, dict):
            errors.append(f"{where} is not a valid block.")
            continue

        block_type = block.get("type")
        if block_type not in BLOCK_TYPES:
            errors.append(f"{where} has an unknown type '{block_type}'.")
            continue

        if block_type in ("text", "section"):
            content = block.get("content")
            if not isinstance(content, str) or not content.strip():
                errors.append(f"{where} ({block_type}) needs some text.")
                continue
            if len(content) > MAX_TEXT_LENGTH:
                errors.append(
                    f"{where} text is {len(content)} characters; the limit is {MAX_TEXT_LENGTH}."
                )
            total_text += len(content)

        if block_type == "section":
            thumbnail = block.get("thumbnail")
            if thumbnail is not None and (not isinstance(thumbnail, str) or not thumbnail.strip()):
                errors.append(f"{where}: the thumbnail needs an image URL or placeholder.")

        if block_type == "media":
            urls = block.get("urls")
            if not isinstance(urls, list) or not urls:
                errors.append(f"{where} (media) needs at least one image URL.")
            elif len(urls) > MAX_MEDIA_ITEMS:
                errors.append(
                    f"{where} has {len(urls)} images; Discord allows up to {MAX_MEDIA_ITEMS}."
                )

        if block_type == "buttons":
            buttons = block.get("buttons")
            if not isinstance(buttons, list) or not buttons:
                errors.append(f"{where} (buttons) needs at least one button.")
                continue
            if len(buttons) > MAX_BUTTONS:
                errors.append(
                    f"{where} has {len(buttons)} buttons; Discord allows up to {MAX_BUTTONS} per row."
                )
            for button in buttons[:MAX_BUTTONS]:
                if not isinstance(button, dict):
                    errors.append(f"{where}: a button is not valid.")
                    continue
                label = button.get("label")
                if not isinstance(label, str) or not label.strip():
                    errors.append(f"{where}: every button needs a label.")
                elif len(label) > MAX_LABEL_LENGTH:
                    errors.append(f"{where}: a button label is over {MAX_LABEL_LENGTH} characters.")
                if not isinstance(button.get("url"), str) or not button["url"].strip():
                    errors.append(f"{where}: every button needs a link.")

    if total_text > MAX_TOTAL_TEXT:
        errors.append(
            f"The layout has {total_text} characters of text; Discord allows about {MAX_TOTAL_TEXT}."
        )

    return (not errors), errors


# ── Rendering ────────────────────────────────────────────────────────────────

def render_layout(layout: Dict[str, Any], replacements: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Resolve a layout into a Discord message payload.

    Returns None when nothing renderable survives — an all-image layout for a
    player with no images, say — so the caller can fall back to the embed rather
    than send an empty container.
    """
    if not isinstance(layout, dict):
        return None
    blocks = layout.get("blocks")
    if not isinstance(blocks, list):
        return None

    # Tokens that follow from others ({item_emoji} from {item_name}) are filled
    # here rather than by each sender; a sender that forgot one would otherwise
    # lose the whole line to the unresolved-token rule.
    from utils.game_emojis import with_derived_tokens
    replacements = with_derived_tokens(replacements)

    # A value the sender has no data for (None, or the "None" text a blind
    # str() leaves) is treated as never supplied, so the unresolved-token rule
    # drops its line rather than rendering "**Kill count** None".
    try:
        from utils.format import is_missing_value
    except Exception:
        def is_missing_value(_token, value):
            return value is None
    replacements = {k: v for k, v in replacements.items() if not is_missing_value(k, v)}

    children: List[Dict[str, Any]] = []

    for block in blocks[:MAX_BLOCKS]:
        if not isinstance(block, dict):
            continue
        rendered = _render_block(block, replacements)
        if rendered is not None:
            children.append(rendered)

    # Separators alone are not a message.
    if not any(c.get("type") != TYPE_SEPARATOR for c in children):
        return None

    # A separator that ended up first or last is a rule against nothing.
    while children and children[0].get("type") == TYPE_SEPARATOR:
        children.pop(0)
    while children and children[-1].get("type") == TYPE_SEPARATOR:
        children.pop()

    if not children:
        return None

    container: Dict[str, Any] = {"type": TYPE_CONTAINER, "components": children}
    accent = parse_accent(layout.get("accent_color"))
    if accent is not None:
        container["accent_color"] = accent

    return {"flags": IS_COMPONENTS_V2, "components": [container]}


def _render_block(block: Dict[str, Any], replacements: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    block_type = block.get("type")

    if block_type == "separator":
        return {
            "type": TYPE_SEPARATOR,
            "divider": bool(block.get("divider", True)),
            "spacing": 2 if block.get("spacing") == "large" else 1,
        }

    if block_type == "text":
        content = _substitute(block.get("content") or "", replacements).strip()
        if not content:
            return None
        return {"type": TYPE_TEXT_DISPLAY, "content": content[:MAX_TEXT_LENGTH]}

    if block_type == "section":
        content = _substitute(block.get("content") or "", replacements).strip()
        if not content:
            return None
        section: Dict[str, Any] = {
            "type": TYPE_SECTION,
            "components": [{"type": TYPE_TEXT_DISPLAY, "content": content[:MAX_TEXT_LENGTH]}],
        }
        thumbnail = block.get("thumbnail")
        if isinstance(thumbnail, str) and thumbnail.strip():
            url = _substitute_line(thumbnail, replacements).strip()
            # Unresolved means the player has no such image; the section is
            # still worth sending without it.
            if _is_resolved_url(url):
                section["accessory"] = {"type": TYPE_THUMBNAIL, "media": {"url": url}}
        return section

    if block_type == "media":
        urls = block.get("urls")
        if not isinstance(urls, list):
            return None
        items = []
        for raw in urls[:MAX_MEDIA_ITEMS]:
            if not isinstance(raw, str):
                continue
            url = _substitute_line(raw, replacements).strip()
            if _is_resolved_url(url):
                items.append({"media": {"url": url}})
        if not items:
            return None
        return {"type": TYPE_MEDIA_GALLERY, "items": items}

    if block_type == "buttons":
        buttons = block.get("buttons")
        if not isinstance(buttons, list):
            return None
        rendered = []
        for button in buttons[:MAX_BUTTONS]:
            if not isinstance(button, dict):
                continue
            label = _substitute_line(button.get("label") or "", replacements).strip()
            url = _substitute_line(button.get("url") or "", replacements).strip()
            if not label or not _is_resolved_url(url):
                continue
            rendered.append({
                "type": TYPE_BUTTON,
                "style": BUTTON_STYLE_LINK,
                "label": label[:MAX_LABEL_LENGTH],
                "url": url,
            })
        if not rendered:
            return None
        return {"type": TYPE_ACTION_ROW, "components": rendered}

    return None


# ── Notification types ───────────────────────────────────────────────────────
# The types a group may author a layout for. Deliberately the embed template
# types minus "lb": the lootboard message is an image the bot edits in place,
# not a notification, and has no send path to branch.
NOTIFICATION_TYPES = (
    "drop",
    "clog",
    "pb",
    "ca",
    "pet",
    "pet_dupe",
    "level_up",
    "quest",
    "death",
    "diary",
    "slayer",
    "kc_milestone",
    "rank_milestone",
    "pvp_kill",
    "pvp_death",
)


# ── Editor metadata ──────────────────────────────────────────────────────────
# What the builder needs to know about the DSL, served by
# web_api/routes/notification_layouts.py so the editor and the renderer cannot
# drift. Same shape as event_message_layouts.TOKEN_DOCS/TYPE_META, because a
# group admin should be looking at one system rather than two dialects.
#
# ``sample`` drives the editor's live preview. ``optional`` marks a token that
# is frequently absent in production — no screenshot, no character model, no
# points awarded — which is what makes a line vanish; the editor blanks those
# in its "missing values" preview so an author can see the sparse message
# before their members do.
_COMMON_TOKENS = ("player_name", "player_name_plain", "account_icon", "plugin_version")

_MEDIA_TOKENS = ("image_url", "video_url", "video_link")

_POINTS_TOKENS = (
    "group_points_awarded",
    "group_points_receiver_total",
    "group_points_member_count",
    "group_points_members_awarded",
)

TOKEN_DOCS: Dict[str, Dict[str, Any]] = {
    # Shared
    "player_name": {
        "help": "The player, as a link to their profile",
        "sample": "[RuneLite Ron](https://www.droptracker.io/players/1)",
    },
    "player_name_plain": {"help": "The player's name with no link", "sample": "RuneLite Ron"},
    "account_icon": {
        "help": "The player's game-mode icon (ironman helmets). Empty for a normal account",
        "sample": "",
        "optional": True,
    },
    "plugin_version": {
        "help": "Plugin version that sent this (empty for manual submissions)",
        "sample": "5.5.0",
        "optional": True,
    },
    "image_url": {
        "help": "Screenshot (or video, when one was recorded). Empty when the player sent neither",
        "sample": "https://www.droptracker.io/img/proofs/sample.png",
        "optional": True,
    },
    "video_url": {
        "help": "Recorded video, when there is one",
        "sample": "https://www.droptracker.io/vid/sample.mp4",
        "optional": True,
    },
    "video_link": {
        "help": "Markdown link to the video",
        "sample": "[Video](https://www.droptracker.io/vid/sample.mp4)",
        "optional": True,
    },
    "gear_image_url": {
        "help": "The player's rendered character, when they have uploaded one",
        "sample": "https://www.droptracker.io/img/gear/sample.png",
        "optional": True,
    },
    # Group points (only present when points were actually awarded)
    "group_points_awarded": {
        "help": "Points this event awarded",
        "sample": "12",
        "optional": True,
    },
    "group_points_receiver_total": {
        "help": "The receiver's running point total",
        "sample": "340",
        "optional": True,
    },
    "group_points_member_count": {
        "help": "How many members shared the award",
        "sample": "4",
        "optional": True,
    },
    "group_points_members_awarded": {
        "help": "The members who shared the award",
        "sample": "RuneLite Ron, Zezima",
        "optional": True,
    },
    # Drop
    "item_name": {
        "help": "Item name as plain text. Only an embed title links it to the wiki; use {item_link} for a link anywhere else",
        "sample": "Twisted bow",
    },
    "item_link": {
        "help": "Item name linked to its wiki page",
        "sample": "[Twisted bow](https://oldschool.runescape.wiki/w/Twisted_bow)",
    },
    "item_emoji": {
        # Optional in the real sense: ~1450 of 29k items have a glyph, so this
        # resolves to nothing for rarely-notified items. Marked so the unresolved-token
        # rule does not read a blank as "this line is about missing data".
        #
        # Sample is deliberately blank. The value is a `<:name:id>` reference
        # that only Discord turns into a picture — pasting a real one here would
        # put a raw id in the editor preview (and trip the literal-emoji guard
        # in tests/unit/test_app_emojis.py, which cannot tell a sample from a
        # send). Blank previews as the no-glyph case, which is the common one.
        "help": "The item's own icon, for the ~1450 most-notified items",
        "sample": "",
        "optional": True,
    },
    "item_rarity": {
        # Optional: only items with one clear wiki drop rate from this source
        # have one (not raids, whose wiki odds are within the purple table).
        "help": "The item's drop rate from this source, from the wiki drop table. Lines holding it are left out when there is no clear rate (raids and clue caskets have none)",
        "sample": "1 in 256 (0.391%)",
        "optional": True,
    },
    "item_id": {
        "help": "OSRS item id — an icon is https://www.droptracker.io/img/itemdb/{item_id}.png",
        "sample": "20997",
    },
    "item_value": {"help": "Value of the drop, stacks spelled out", "sample": "`1.2B`"},
    "quantity": {"help": "How many were received", "sample": "`1`"},
    "total_value": {"help": "Stack value (value x quantity)", "sample": "`1204000000`"},
    "npc_name": {
        "help": "The source (NPC, raid or chest) as plain text. Use {npc_link} for a wiki link",
        "sample": "Chambers of Xeric",
    },
    "npc_link": {
        "help": "The source linked to its wiki page. Empty when the source is unknown",
        "sample": "[Chambers of Xeric](https://oldschool.runescape.wiki/w/Chambers_of_Xeric)",
        "optional": True,
    },
    "npc_id": {
        "help": "NPC id — an icon is https://www.droptracker.io/img/npcdb/{npc_id}.png",
        "sample": "7530",
    },
    "kill_count": {"help": "The player's kill count at this kill", "sample": "1,204"},
    # KC milestone
    "kc_achievement": {
        "help": "The milestone, spelled out (first kill or Nth kill)",
        "sample": "1,000th Chambers of Xeric kill",
    },
    "kc_milestone": {
        "help": "The crossed milestone as a number; empty on a first kill",
        "sample": "1,000",
        "optional": True,
    },
    # Hiscores rank milestone
    "metric_label": {
        "help": "The boss, skill or clue tier the rank is for",
        "sample": "Chambers of Xeric",
    },
    "metric_kind": {"help": "boss, skill or clue", "sample": "boss"},
    "rank": {"help": "The player's new hiscores rank", "sample": "4,821"},
    "rank_threshold": {"help": "The threshold they crossed into", "sample": "5,000"},
    "metric_value": {
        "help": "The metric's value at the crossing (KC, XP or completions)",
        "sample": "1,204",
        "optional": True,
    },
    "month_name": {"help": "The current month", "sample": "August"},
    "player_total_month": {"help": "The player's loot this month", "sample": "`48.2M`"},
    "group_total_month": {"help": "The group's loot this month", "sample": "`1.2B`"},
    "group_total": {"help": "The group's all-time tracked loot", "sample": "`14.7B`"},
    "global_rank": {"help": "The player's rank across every group", "sample": "`142`/`8,204`"},
    "group_rank": {"help": "The player's rank inside the group", "sample": "`3`/`86`"},
    "group_to_group_rank": {"help": "The group's rank against other groups", "sample": "`17`/`420`"},
    "user_count": {"help": "Tracked members in the group", "sample": "`86`"},
    # Collection log
    "collection_name": {"help": "The collection the item belongs to", "sample": "Chambers of Xeric"},
    # Only on the slot that completes a page, so a line holding it disappears
    # on every other slot (suggestion #238).
    "completed_collection": {
        "help": "The collection log page this slot completed (blank unless it was the last slot)",
        "sample": "Royal Titans",
        "optional": True,
    },
    "kc_received": {"help": "Kill count when the slot was filled", "sample": "412"},
    # Combat achievements: only on the task that reaches a new reward tier
    # (suggestion #269), so a line holding it disappears on every other task.
    "completed_tier": {
        "help": "The combat achievement tier this task reached (blank unless it reached one)",
        "sample": "Elite",
        "optional": True,
    },
    # Optional: the client sends these only when it could read the game's
    # counters, so a "813/1,612" line has to be able to disappear.
    "slots_unlocked": {
        "help": "Collection log slots the player has filled, counting this one",
        "sample": "813",
        "optional": True,
    },
    "slots_total": {
        "help": "Collection log slots in the game",
        "sample": "1,612",
        "optional": True,
    },
    "player_loot_month": {"help": "The player's loot this month", "sample": "48.2M"},
    "total_tracked": {"help": "Tracked members in the group", "sample": "86"},
    # Personal best
    "personal_best": {"help": "The new best time", "sample": "14:23.40"},
    "team_size": {
        "help": "Team size for the kill. On drops: raids and group bosses only, blank elsewhere; ~ means counted from the players nearby",
        "sample": "4",
        "optional": True,
    },
    "speed_tier": {
        "help": "The hardest combat achievement speed tier the time meets (Elite, Master or Grandmaster)",
        "sample": "Grandmaster",
        "optional": True,
    },
    "total_ranked_global": {"help": "Players ranked globally at this boss", "sample": "4120"},
    "total_ranked_group": {"help": "Group members ranked at this boss", "sample": "22"},
    # Combat achievements
    "task_name": {"help": "The combat achievement completed", "sample": "Perfect Zulrah"},
    "task_tier": {"help": "The task's tier", "sample": "Elite"},
    "points_awarded": {"help": "Combat achievement points from this task", "sample": "4"},
    "total_points": {"help": "The player's total combat achievement points", "sample": "2085"},
    "current_tier": {"help": "The player's current tier", "sample": "Master"},
    "next_tier": {"help": "The next tier up", "sample": "Grandmaster"},
    "next_tier_points": {"help": "Points needed for the next tier", "sample": "2672"},
    "points_left": {"help": "Points still to go", "sample": "587"},
    "progress": {"help": "Percent toward the next tier, unsuffixed", "sample": "19.81"},
    # Pets
    "pet_name": {"help": "The pet's name", "sample": "Olmlet"},
    # Blank sample and optional for the reason {item_emoji} is.
    "pet_emoji": {"help": "The pet's own icon", "sample": "", "optional": True},
    "source": {"help": "Where it came from", "sample": "Chambers of Xeric"},
    "killcount": {"help": "Kill count at the pet", "sample": "1432"},
    "milestone": {"help": "Milestone text (same as the kill count)", "sample": "1432"},
    "duplicate": {"help": "Whether this pet was already owned", "sample": "No"},
    "previously_owned": {"help": "Whether the player has owned it before", "sample": "No"},
    # Level ups
    "skill_name": {"help": "The skill that levelled", "sample": "Slayer"},
    "skills_names": {"help": "Every skill that levelled at once", "sample": "Slayer, Attack"},
    "skills_text": {"help": "Formatted level-up summary", "sample": "Slayer 99 (+1)"},
    # Both optional and sampled blank for the reason {item_emoji} is: the value
    # is a `<:name:id>` reference, and an unseeded skill icon resolves to nothing.
    "skill_emoji": {
        "help": "The skill's icon (the first one, when several levelled at once)",
        "sample": "",
        "optional": True,
    },
    "skills_text_emoji": {
        "help": "The level-up summary with each skill's icon in front of it",
        "sample": "Slayer 99 (+1)",
        "optional": True,
    },
    "new_level": {"help": "The new level", "sample": "99"},
    "levels_gained": {"help": "Levels gained", "sample": "1"},
    "xp_total": {"help": "XP in that skill", "sample": "13,034,431"},
    "total_level": {"help": "The player's total level", "sample": "2154"},
    "total_xp": {"help": "The player's total XP", "sample": "312,441,092"},
    "combat_level": {"help": "The player's combat level", "sample": "126"},
    "milestone_xp": {
        "help": "XP milestone reached, on the milestone notifications that share this layout (empty on an ordinary level-up)",
        "sample": "25,000,000",
        "optional": True,
    },
    # Quests
    "quest_name": {"help": "The quest completed", "sample": "Desert Treasure II"},
    "quests_completed": {"help": "Quests completed", "sample": "158"},
    "total_quests": {"help": "Quests in the game", "sample": "165"},
    "completion_percentage": {"help": "Quest completion", "sample": "96%"},
    "quest_points": {"help": "Quest points from this quest", "sample": "5"},
    "total_quest_points": {"help": "The player's total quest points", "sample": "293"},
    "qp_percentage": {"help": "Quest point completion", "sample": "94%"},
    "timestamp": {"help": "When it happened", "sample": "today", "optional": True},
    # Deaths
    # Resolved by the sender (db/member_messages.py): the member's own message
    # when the group allows those, else one of the group's death messages, else
    # "{player_name} has died!" — so it is never blank.
    # Drops, collection logs and personal bests have the same picked line
    # (db/member_messages.py), else the built-in sentence, so never blank.
    "drop_message": {
        "help": "The drop message: the member's own if your group allows those, else one of your drop messages, else a sentence naming the drop",
        "sample": "**RuneLite Ron** received **Twisted bow** (`1.2B`) from **Great Olm**",
    },
    "clog_message": {
        "help": "The collection log message: the member's own if your group allows those, else one of your collection log messages, else a sentence naming the item",
        "sample": "**RuneLite Ron** added **Tanzanite fang** to their collection log",
    },
    "pb_message": {
        "help": "The personal best message: the member's own if your group allows those, else one of your personal best messages, else a sentence naming the time",
        "sample": "**RuneLite Ron** set a new personal best at **Vorkath**: **1:02.40**",
    },
    "death_message": {
        "help": "The death message: the member's own if your group allows those, else one of your death messages, else \"… has died!\"",
        "sample": "**RuneLite Ron** has died!",
    },
    "killer": {"help": "What killed the player", "sample": "Vorkath"},
    "killer_combat_level": {"help": "The killer's combat level", "sample": "392", "optional": True},
    "location": {"help": "Where they died", "sample": "Ungael"},
    "region_name": {"help": "The area they died in", "sample": "Ungael", "optional": True},
    "region_id": {"help": "OSRS region id", "sample": "9023", "optional": True},
    # Blank for members on a plugin older than 6.0.4, which sends no value —
    # hence optional, so a line carrying only this one disappears rather than
    # rendering an empty heading.
    "value_lost": {"help": "GP value of the items dropped", "sample": "4.2M", "optional": True},
    "value_kept": {"help": "GP value of the items protected", "sample": "18.9M", "optional": True},
    # Diaries
    "diary_name": {"help": "The diary area", "sample": "Kourend & Kebos"},
    "diary_tier": {"help": "The tier completed", "sample": "Elite"},
    # Slayer tasks. Prefixed because task_name/points_awarded already mean the
    # combat achievement's. Figures are the game's own, from the completion
    # chat line and the slayer varps (data/submissions/slayer.py).
    "slayer_task": {
        "help": "The assignment, or the boss on a boss task",
        "sample": "Abyssal Demons",
    },
    "slayer_master": {
        "help": "The slayer master who gave the task",
        "sample": "Duradel",
        "optional": True,
    },
    "slayer_kills": {"help": "Monsters killed on the task", "sample": "206"},
    "slayer_task_size": {
        "help": "How many the task asked for. A bracelet of slaughter or an expeditious bracelet makes it differ from the kills",
        "sample": "206",
        "optional": True,
    },
    "slayer_streak": {
        "help": "Tasks completed in a row, as the game counts them (Krystilia and Mortimer keep their own count)",
        "sample": "377",
        "optional": True,
    },
    "slayer_points": {
        "help": "Slayer points from this task. Empty when it earned none",
        "sample": "15",
        "optional": True,
    },
    "slayer_points_total": {
        "help": "The player's Slayer points after this task",
        "sample": "580",
        "optional": True,
    },
    "slayer_xp": {"help": "Slayer XP from the task", "sample": "139,468", "optional": True},
    "slayer_icon": {
        "help": "Link to the Slayer skill icon, for a thumbnail",
        "sample": "https://www.droptracker.io/img/metrics/slayer.png",
    },
    # PvP (data/submissions/pvp.py). Combat, Wilderness level and world come
    # from plugin 6.1.9+, so older clients leave those lines out.
    "victim_name": {
        "help": "The player who was killed (a profile link when we track them)",
        "sample": "Zezima",
    },
    "victim_name_plain": {"help": "The player who was killed, with no link", "sample": "Zezima"},
    "victim_combat_level": {"help": "The victim's combat level", "sample": "103", "optional": True},
    "pvp_value": {"help": "GP value of the loot taken", "sample": "12.4M"},
    "pvp_items": {
        "help": "The loot, most valuable first, one item per line",
        "sample": "Abyssal whip (1.4M)\n2 x Saradomin brew(4) (18.2K)",
    },
    "item_count": {"help": "How many items the kill dropped (on a combined post: how many it holds)", "sample": "14"},
    # Combined posts (services/combined_notifications.py); blank on one item.
    "item_list": {
        "help": "Combined posts only: every item in the post, one per line",
        "sample": "[Twisted bow](https://oldschool.runescape.wiki/w/Twisted_bow) (`1.2B`)",
        "optional": True,
    },
    "combined_value": {"help": "Combined posts only: the value of the items in the post", "sample": "1.22B", "optional": True},
    "loot_value": {
        "help": "Combined posts only: the whole kill's loot, counting items below your minimum",
        "sample": "1.23B",
        "optional": True,
    },
    "task_list": {
        "help": "Combined posts only: every task in the post, one per line",
        "sample": "[Perfect Zulrah](https://oldschool.runescape.wiki/w/Perfect_Zulrah) (Elite, `4` pts)",
        "optional": True,
    },
    "task_count": {"help": "Combined posts only: how many tasks the post holds", "sample": "1", "optional": True},
    "top_item_name": {"help": "The most valuable item taken", "sample": "Abyssal whip"},
    "item_icon": {
        "help": "Link to the most valuable item's icon, for a thumbnail",
        "sample": "https://www.droptracker.io/img/itemdb/4151.png",
    },
    "wilderness_level": {"help": "The Wilderness level of the kill", "sample": "31", "optional": True},
    "world": {"help": "The world the kill happened on", "sample": "318", "optional": True},
    "kill_location": {"help": "Where the kill happened", "sample": "Lava Maze", "optional": True},
    "pvp_kills_month": {"help": "The killer's PvP kills this month, counting this one", "sample": "27"},
    "pvp_loot_month": {"help": "GP the killer has taken in PvP this month", "sample": "184.2M"},
    "pvp_rank": {"help": "The killer's PvP loot rank in your group this month", "sample": "#3", "optional": True},
    "killer_name": {"help": "The player who made the kill", "sample": "Zezima"},
}

# {type: {"label", "group", "description", "tokens"}} — ``tokens`` extends
# _COMMON_TOKENS and is the editor's display order.
TYPE_META: Dict[str, Dict[str, Any]] = {
    "pvp_kill": {
        "label": "PvP kill",
        "group": "PvP",
        "description": (
            "Posted to your PvP channel when a member kills another player for "
            "loot worth at least your PvP minimum."
        ),
        "tokens": ("victim_name", "victim_name_plain", "victim_combat_level", "pvp_value",
                   "pvp_items", "item_count", "top_item_name", "item_icon",
                   "wilderness_level", "world", "kill_location", "pvp_kills_month",
                   "pvp_loot_month", "pvp_rank") + _MEDIA_TOKENS,
    },
    "pvp_death": {
        "label": "PvP death",
        "group": "PvP",
        "description": (
            "Posted to your PvP channel when a member is killed by another "
            "player, if you turned PvP deaths on."
        ),
        "tokens": ("killer_name", "killer_combat_level", "location", "value_lost")
        + _MEDIA_TOKENS,
    },
    "drop": {
        "label": "Drop",
        "group": "Loot",
        "description": "Posted when a member receives a drop worth announcing.",
        "tokens": ("drop_message", "item_name", "item_link", "item_emoji", "item_id", "item_value", "quantity", "item_rarity",
                   "total_value", "npc_name", "npc_link", "npc_id", "kill_count", "team_size", "month_name", "player_total_month",
                   "group_total_month", "group_total", "global_rank", "group_rank",
                   "group_to_group_rank", "user_count", "item_list", "item_count", "combined_value",
                   "loot_value") + _POINTS_TOKENS + _MEDIA_TOKENS,
    },
    "clog": {
        "label": "Collection log",
        "group": "Loot",
        "description": "Posted when a member fills a collection log slot.",
        "tokens": ("clog_message", "item_name", "item_link", "item_emoji", "item_id", "item_rarity", "collection_name", "completed_collection",
                   "npc_name", "npc_link", "kc_received", "slots_unlocked", "slots_total",
                   "player_loot_month", "total_tracked", "item_list", "item_count") + _POINTS_TOKENS + _MEDIA_TOKENS,
    },
    "pb": {
        "label": "Personal best",
        "group": "Achievements",
        "description": "Posted when a member sets a new personal best time.",
        "tokens": ("pb_message", "npc_name", "npc_link", "npc_id", "personal_best", "team_size", "kill_count",
                   "speed_tier", "global_rank", "total_ranked_global", "group_rank",
                   "total_ranked_group", "gear_image_url") + _POINTS_TOKENS + _MEDIA_TOKENS,
    },
    "ca": {
        "label": "Combat achievement",
        "group": "Achievements",
        "description": "Posted when a member completes a combat achievement task.",
        "tokens": ("task_name", "task_tier", "completed_tier", "points_awarded", "total_points", "current_tier",
                   "next_tier", "next_tier_points", "points_left",
                   "progress", "task_list", "task_count") + _POINTS_TOKENS + _MEDIA_TOKENS,
    },
    "pet": {
        "label": "Pet",
        "group": "Achievements",
        "description": "Posted when a member receives a pet.",
        "tokens": ("pet_name", "pet_emoji", "source", "npc_name", "killcount", "milestone",
                   "duplicate", "previously_owned") + _POINTS_TOKENS + _MEDIA_TOKENS,
    },
    "pet_dupe": {
        "label": "Duplicate pet",
        "group": "Achievements",
        "description": (
            "Posted when a member receives a pet they already have, if your "
            "settings announce it. Without this layout, duplicates use the Pet layout."
        ),
        "tokens": ("pet_name", "pet_emoji", "source", "npc_name", "killcount", "milestone",
                   "duplicate", "previously_owned") + _POINTS_TOKENS + _MEDIA_TOKENS,
    },
    "level_up": {
        "label": "Level up",
        "group": "Progress",
        "description": (
            "Posted when a member reaches a new level. XP and total-level "
            "milestones use this layout too."
        ),
        "tokens": ("skill_name", "skill_emoji", "skills_names", "skills_text",
                   "skills_text_emoji", "new_level", "levels_gained",
                   "xp_total", "total_level", "total_xp", "combat_level",
                   "milestone_xp") + _MEDIA_TOKENS,
    },
    "quest": {
        "label": "Quest",
        "group": "Progress",
        "description": "Posted when a member completes a quest.",
        "tokens": ("quest_name", "quests_completed", "total_quests", "completion_percentage",
                   "quest_points", "total_quest_points", "qp_percentage",
                   "timestamp") + _MEDIA_TOKENS,
    },
    "death": {
        "label": "Death",
        "group": "Progress",
        "description": "Posted when a member dies.",
        "tokens": ("death_message", "source", "killer", "killer_combat_level", "location",
                   "region_name", "region_id", "value_lost", "value_kept",
                   "timestamp") + _MEDIA_TOKENS,
    },
    "diary": {
        "label": "Achievement diary",
        "group": "Progress",
        "description": "Posted when a member completes an achievement diary.",
        "tokens": ("diary_name", "diary_tier", "timestamp") + _MEDIA_TOKENS,
    },
    "slayer": {
        "label": "Slayer task",
        "group": "Progress",
        "description": (
            "Posted when a member completes a slayer task, unless your settings "
            "skip that master."
        ),
        "tokens": ("slayer_task", "slayer_master", "slayer_kills", "slayer_task_size",
                   "slayer_streak", "slayer_points", "slayer_points_total",
                   "slayer_xp", "slayer_icon") + _MEDIA_TOKENS,
    },
    "kc_milestone": {
        "label": "KC milestone",
        "group": "Achievements",
        "description": (
            "Posted when a member's boss kill count crosses a configured "
            "milestone (first kill, or every Nth)."
        ),
        "tokens": ("kc_achievement", "npc_name", "npc_link", "npc_id", "kill_count",
                   "kc_milestone") + _MEDIA_TOKENS,
    },
    "rank_milestone": {
        "label": "Hiscores rank milestone",
        "group": "Achievements",
        "description": (
            "Posted when a member's hiscores rank enters a configured "
            "threshold (e.g. top 10,000) on a boss, skill or clue tier."
        ),
        # No media tokens: rank crossings are detected server-side from
        # WiseOldMan data, so there is never a screenshot.
        "tokens": ("metric_label", "metric_kind", "rank", "rank_threshold",
                   "metric_value", "npc_name"),
    },
}


def tokens_for(notification_type: str) -> List[Dict[str, Any]]:
    """Documented tokens for one type, in the editor's display order."""
    meta = TYPE_META.get(notification_type) or {}
    out: List[Dict[str, Any]] = []
    seen = set()
    for token in tuple(_COMMON_TOKENS) + tuple(meta.get("tokens") or ()):
        if token in seen:
            continue
        seen.add(token)
        doc = TOKEN_DOCS.get(token) or {}
        out.append({
            "token": token,
            "help": doc.get("help") or "",
            "sample": doc.get("sample", ""),
            "optional": bool(doc.get("optional")),
        })
    return out


# ── Defaults ─────────────────────────────────────────────────────────────────
# Starting points a group can edit, rather than a blank editor.
#
# These deliberately mirror the shipped embed templates (the group-1 rows in
# ``group_embeds``, and the ``_build_default_*_embed`` builders for the three
# types that have no row): same headline, same wording, same figures in the
# same order, with the embed's title as a heading and each field as a
# "**Name** value" line. Switching a type over should look like the message the
# group already gets, not like a different product — anyone who wants the
# component-only extras (a thumbnail beside the text, stacked screenshots, link
# buttons) can add them from there.
#
# Each is written so that a player with no screenshot, no character model and
# no points awarded still produces a message: every line that can be absent
# holds its token alone, so losing the value loses the line and nothing else.
# A label with no token on its line would survive its own data disappearing,
# so labels for optional values always sit beside them.
_ITEM_ICON = "https://www.droptracker.io/img/itemdb/{item_id}.png"

# The three point fields every loot/achievement embed carries. Each value is
# omitted from the replacement map rather than blanked when it does not apply
# (see notification_service._group_points_placeholder_map), so an unearned
# point line drops and the rest of the block stays.
_POINTS_LINES = (
    "**Points Earned** `{group_points_awarded}`\n"
    "**Total Points** `{group_points_receiver_total}`\n"
    "**Members Awarded** {group_points_members_awarded}"
)

DEFAULT_LAYOUTS: Dict[str, Dict[str, Any]] = {
    # Mirrors group-1 embed "drop": title {item_name}, description
    # "G/E Value: `{item_value}`", then the Player Stats / Group Stats fields.
    "drop": {
        "accent_color": "#c8aa6e",
        "blocks": [
            {"type": "text", "content": "**{player_name}** received a drop:"},
            {"type": "separator", "divider": True},
            {
                "type": "section",
                "content": "## {item_link}\nG/E Value: `{item_value}`\nfrom **{npc_name}**\nDrop rate: `{item_rarity}`",
                "thumbnail": _ITEM_ICON,
            },
            {"type": "text", "content": "**Kill count** {kill_count}"},
            {
                "type": "text",
                "content": (
                    "**Player Stats**\n"
                    "{month_name} total: {player_total_month}\n"
                    "Group Rank: {group_rank}\n"
                    "Global Rank: {global_rank}"
                ),
            },
            {
                "type": "text",
                "content": (
                    "**Group Stats**\n"
                    "Players tracked: {user_count}\n"
                    "{month_name} total: {group_total_month}\n"
                    "Rank: {group_to_group_rank}"
                ),
            },
            {"type": "text", "content": _POINTS_LINES},
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    # Mirrors group-1 embed "clog".
    "clog": {
        "accent_color": "#c8aa6e",
        "blocks": [
            {
                "type": "text",
                "content": "**{player_name}** has added an item to their collection log!",
            },
            {"type": "separator", "divider": True},
            {
                "type": "section",
                "content": (
                    "## {item_link}\n"
                    "They currently have `{kc_received}` kc at `{npc_name}`\n"
                    "Drop rate: `{item_rarity}`"
                ),
                "thumbnail": _ITEM_ICON,
            },
            {
                "type": "text",
                "content": "**Collection log** `{slots_unlocked}`/`{slots_total}` slots",
            },
            {"type": "text", "content": "**Player Stats**\nLoot this month: `{player_loot_month}`"},
            {"type": "text", "content": "**Group Stats**\nTracked Members: `{total_tracked}`"},
            {"type": "text", "content": _POINTS_LINES},
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    # Mirrors group-1 embed "pb", with the one addition components make
    # possible: the player's rendered character beside the time. Absent for
    # anyone who has not uploaded a model, which drops the thumbnail and
    # leaves the rest of the section intact.
    "pb": {
        "accent_color": "#c8aa6e",
        "blocks": [
            {
                "type": "text",
                "content": "**{player_name}** has achieved a new personal best:",
            },
            {"type": "separator", "divider": True},
            {
                "type": "section",
                "content": "## {npc_name}\nTime achieved: **{personal_best}**",
                "thumbnail": "{gear_image_url}",
            },
            {
                "type": "text",
                "content": (
                    "**Team size** {team_size}\n"
                    "**Group Rank** {group_rank}/{total_ranked_group}\n"
                    "**Global Rank** {global_rank}/{total_ranked_global}"
                ),
            },
            {"type": "text", "content": _POINTS_LINES},
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    # Mirrors group-1 embed "ca". {task_name} arrives as a markdown wiki link.
    "ca": {
        "accent_color": "#c8aa6e",
        "blocks": [
            {
                "type": "text",
                "content": "**{player_name}** has completed a combat achievement!",
            },
            {"type": "separator", "divider": True},
            {
                "type": "text",
                "content": "{task_name} ({task_tier} - `{points_awarded}` points)",
            },
            {
                "type": "text",
                "content": (
                    "**Current tier** {current_tier} ({total_points} pts)\n"
                    "**Progress to {next_tier}** `{progress}%` ({points_left} pts)"
                ),
            },
            {"type": "text", "content": _POINTS_LINES},
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    # Mirrors group-1 embed "pet".
    "pet": {
        "accent_color": "#c8aa6e",
        "blocks": [
            {"type": "text", "content": "**{player_name}** has acquired a new pet!"},
            {"type": "separator", "divider": True},
            {"type": "text", "content": "## {pet_emoji} {pet_name}\nReceived at `{killcount}`"},
            {"type": "text", "content": _POINTS_LINES},
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    "pet_dupe": {
        "accent_color": "#c8aa6e",
        "blocks": [
            {"type": "text", "content": "**{player_name}** has received a duplicate pet!"},
            {"type": "separator", "divider": True},
            {"type": "text", "content": "## {pet_emoji} {pet_name}\nReceived at `{killcount}`"},
            {"type": "text", "content": _POINTS_LINES},
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    # Mirrors group-1 embed "level_up", including its green. The level-up
    # sender builds no points map, so no points block here.
    "level_up": {
        "accent_color": "#2ECC71",
        "blocks": [
            {"type": "text", "content": "**{player_name}** levelled-up:"},
            {"type": "separator", "divider": True},
            {"type": "text", "content": "## Levels achieved: {skills_text_emoji}"},
            {
                "type": "text",
                "content": (
                    "**Total level** `{total_level}`\n"
                    "**Combat level** `{combat_level}`\n"
                    "**Total XP** `{total_xp}`"
                ),
            },
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    # No group-1 row for quest/death/diary — these mirror the hardcoded
    # _build_default_*_embed builders in notification_service.py instead,
    # colours included.
    "quest": {
        "accent_color": "#5A8DEE",
        "blocks": [
            {"type": "text", "content": "**{player_name}** completed a quest!"},
            {"type": "separator", "divider": True},
            {"type": "text", "content": "## {quest_name}"},
            {
                "type": "text",
                "content": (
                    "**Quest Progress** `{quests_completed}`/`{total_quests}` ({completion_percentage})\n"
                    "**Quest Points** `{quest_points}`/`{total_quest_points}` ({qp_percentage})"
                ),
            },
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    "death": {
        "accent_color": "#B23B3B",
        "blocks": [
            # The embed path's content line, whichever message it turned out to
            # be; with none configured it reads "**{player_name}** has died!".
            {"type": "text", "content": "{death_message}"},
            {"type": "separator", "divider": True},
            {"type": "text", "content": "**Killed By** {source}\n**Location** {location}"},
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    "diary": {
        "accent_color": "#5A8DEE",
        "blocks": [
            {
                "type": "text",
                "content": "**{player_name}** completed an achievement diary!",
            },
            {"type": "separator", "divider": True},
            {"type": "text", "content": "## {diary_tier} {diary_name}"},
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    # No group-1 row for slayer either: mirrors _build_default_slayer_embed,
    # whose title would repeat the headline, so the heading is what was killed
    # and the Slayer icon sits beside it. Every figure under it can be absent
    # (unknown master, no points earned), each on its own line.
    "slayer": {
        "accent_color": "#8B1A1A",
        "blocks": [
            {"type": "text", "content": "**{player_name}** completed a slayer task!"},
            {"type": "separator", "divider": True},
            {
                "type": "section",
                "content": (
                    "## {slayer_kills} {slayer_task}\n"
                    "**Master** {slayer_master}\n"
                    "**Task streak** {slayer_streak}\n"
                    "**Points earned** {slayer_points}\n"
                    "**Slayer XP** {slayer_xp}"
                ),
                "thumbnail": "{slayer_icon}",
            },
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    # PvP: no group-1 rows, mirrors _build_default_pvp_embed. The loot list
    # sits beside the top item's icon; every figure under it can be absent
    # (older plugins send no combat or Wilderness level).
    "pvp_kill": {
        "accent_color": "#D4A017",
        "blocks": [
            {"type": "text", "content": "**{player_name}** got a PvP kill!"},
            {"type": "separator", "divider": True},
            {
                "type": "section",
                "content": (
                    "## {pvp_value} from {victim_name}\n"
                    "{pvp_items}"
                ),
                "thumbnail": "{item_icon}",
            },
            {
                "type": "text",
                "content": (
                    "**Victim level** {victim_combat_level}\n"
                    "**Wilderness level** {wilderness_level}\n"
                    "**World** {world}\n"
                    "**Kills this month** {pvp_kills_month}\n"
                    "**PvP rank** {pvp_rank}"
                ),
            },
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    "pvp_death": {
        "accent_color": "#7A1F1F",
        "blocks": [
            {"type": "text", "content": "**{player_name}** was killed in PvP!"},
            {"type": "separator", "divider": True},
            {
                "type": "text",
                "content": (
                    "**Killed by** {killer_name}\n"
                    "**Killer level** {killer_combat_level}\n"
                    "**Location** {location}\n"
                    "**Value lost** {value_lost}"
                ),
            },
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    # No group-1 row for kc_milestone either — mirrors
    # _build_default_kc_embed. {kc_achievement} reads correctly for both a
    # first kill ("First Zulrah kill") and an interval milestone
    # ("1,000th Zulrah kill"), so one static layout covers both.
    "kc_milestone": {
        "accent_color": "#c8aa6e",
        "blocks": [
            {"type": "text", "content": "**{player_name}** reached a kill count milestone!"},
            {"type": "separator", "divider": True},
            {"type": "text", "content": "## {kc_achievement}"},
            {"type": "text", "content": "**Kill count** `{kill_count}`"},
            {"type": "media", "urls": ["{image_url}"]},
        ],
    },
    "rank_milestone": {
        "accent_color": "#c8aa6e",
        "blocks": [
            {"type": "text", "content": "**{player_name}** climbed the hiscores!"},
            {"type": "separator", "divider": True},
            {"type": "text", "content": "## Top {rank_threshold} — {metric_label}"},
            {"type": "text", "content": "**Rank** `{rank}`"},
        ],
    },
}


def default_layout(notification_type: str, locale: Optional[str] = "en") -> Optional[Dict[str, Any]]:
    """The built-in starting layout for a type, worded in ``locale``.

    Only this code default is translated (each text block whole, placeholders
    kept, via ``tr_default``); a group's own saved layout is never touched.
    ``scripts/i18n_snapshot_component_layouts.py`` lists these texts for the
    translation checker.
    """
    layout = DEFAULT_LAYOUTS.get(notification_type)
    # Copied so a caller editing the result cannot mutate the default.
    return localize_default_layout(_deep_copy(layout), locale) if layout else None


def localize_default_layout(layout: Dict[str, Any], locale: Optional[str]) -> Dict[str, Any]:
    """Translate a DEFAULT layout's text blocks and button labels in place.

    Never call this on a group's own layout: their wording is theirs.
    """
    if not locale or str(locale).lower().startswith("en") or not isinstance(layout, dict):
        return layout
    from utils.i18n import tr_default

    for block in layout.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        for key in ("content", "title", "line", "bracket", "empty"):
            if isinstance(block.get(key), str):
                block[key] = tr_default(block[key], locale)
        for button in block.get("buttons") or []:
            if isinstance(button, dict) and isinstance(button.get("label"), str):
                button["label"] = tr_default(button["label"], locale)
    return layout


def _deep_copy(value):
    if isinstance(value, dict):
        return {k: _deep_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_copy(v) for v in value]
    return value


# ── Resolution ───────────────────────────────────────────────────────────────
# Component layouts are a paid customisation, gated by the same entitlement as
# the embed builder: a group choosing between an embed and components for a
# notification type is choosing between two ways to spend the same feature.
# (This replaced a hard-coded pilot allowlist once the builder was proven in
# the global group.)
COMPONENTS_ENTITLEMENT = "custom_embeds"


def _group_has_components_entitlement(group_id: int) -> bool:
    """Whether this group's subscription includes the layout builder.

    Split out so it can be substituted in tests, where ``db`` is a stub
    package: the ``is True`` comparison means a MagicMock standing in for the
    real lookup reads as *not* entitled, so a stubbed environment falls back
    to the embed path rather than silently claiming every group is premium.
    """
    from db.entitlements import has_custom_embeds

    return has_custom_embeds(group_id) is True


def components_enabled_for_group(group_id: int) -> bool:
    """True when a group is allowed to use component layouts at all.

    Separate from whether a layout exists or is active, so the editor can be
    gated and the send path short-circuited by the same check.
    """
    try:
        gid = int(group_id)
    except (TypeError, ValueError):
        return False
    try:
        return _group_has_components_entitlement(gid)
    except Exception as exc:
        # An entitlement lookup that fails must not cost the notification.
        print(f"Could not resolve components entitlement for group {gid}: {exc}")
        return False


def load_active_layout(session, group_id: int, notification_type: str) -> Optional[Dict[str, Any]]:
    """The layout a group's notification should use, or None to send an embed.

    Returns None for every group without the entitlement, for a type with no
    row, for a row that is authored but not marked active, and for a row whose
    JSON no longer parses — every one of those falls back to the embed path, so
    a broken layout costs the customisation rather than the notification.
    """
    if not components_enabled_for_group(group_id):
        return None

    try:
        from db.models import GroupComponentLayout

        row = (
            session.query(GroupComponentLayout)
            .filter(
                GroupComponentLayout.group_id == group_id,
                GroupComponentLayout.notification_type == notification_type,
            )
            .first()
        )
    except Exception as exc:
        print(f"Could not load component layout for group {group_id}: {exc}")
        return None

    if row is None or not row.active:
        return None

    import json

    try:
        layout = json.loads(row.layout)
    except (TypeError, ValueError):
        print(f"Component layout for group {group_id}/{notification_type} is not valid JSON")
        return None

    ok, _errors = validate_layout(layout)
    if not ok:
        # Saved layouts are validated, so this means the limits changed under a
        # stored template. Sending the embed is better than sending nothing.
        print(f"Component layout for group {group_id}/{notification_type} no longer validates")
        return None

    return layout


def to_interactions_components(payload: Dict[str, Any]) -> Optional[list]:
    """Convert a rendered payload into interactions.py component objects.

    ``render_layout`` deliberately produces plain dicts so the interesting logic
    (substitution, dropping, limits) is testable without a gateway. This is the
    thin adapter for the send path, which needs real objects — the same shape
    ``services/event_message_layouts.build_components`` returns.

    Returns None if the objects cannot be built, so the caller falls back to the
    embed rather than raising inside a notification.
    """
    if not payload:
        return None
    try:
        from interactions.models import (
            ActionRow,
            Button,
            ButtonStyle,
            ContainerComponent,
            MediaGalleryComponent,
            MediaGalleryItem,
            SectionComponent,
            SeparatorComponent,
            TextDisplayComponent,
            ThumbnailComponent,
            UnfurledMediaItem,
        )
    except Exception as exc:
        print(f"Could not import component models: {exc}")
        return None

    try:
        container = payload["components"][0]
        children = []
        for block in container.get("components", []):
            kind = block.get("type")
            if kind == TYPE_TEXT_DISPLAY:
                children.append(TextDisplayComponent(content=block["content"]))
            elif kind == TYPE_SEPARATOR:
                children.append(SeparatorComponent(divider=bool(block.get("divider", True))))
            elif kind == TYPE_SECTION:
                text = TextDisplayComponent(content=block["components"][0]["content"])
                accessory = block.get("accessory")
                if accessory:
                    children.append(SectionComponent(
                        components=[text],
                        accessory=ThumbnailComponent(
                            media=UnfurledMediaItem(url=accessory["media"]["url"])
                        ),
                    ))
                else:
                    # A section with no accessory is just text as far as Discord
                    # is concerned, and building one would be rejected.
                    children.append(text)
            elif kind == TYPE_MEDIA_GALLERY:
                children.append(MediaGalleryComponent(items=[
                    MediaGalleryItem(media=UnfurledMediaItem(url=item["media"]["url"]))
                    for item in block.get("items", [])
                ]))
            elif kind == TYPE_ACTION_ROW:
                children.append(ActionRow(*[
                    Button(style=ButtonStyle.URL, label=b["label"], url=b["url"])
                    for b in block.get("components", [])
                ]))

        if not children:
            return None

        kwargs = {}
        if "accent_color" in container:
            kwargs["accent_color"] = container["accent_color"]
        return [ContainerComponent(*children, **kwargs)]
    except Exception as exc:
        print(f"Could not build components from layout: {exc}")
        return None
