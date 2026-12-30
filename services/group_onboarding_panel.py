"""Discord-native group onboarding + configuration (`/group-setup`).

The whole "new clan joins DropTracker" journey without leaving Discord:

- **Bot added to a server** → short welcome card in the system channel
  (owner DM fallback): a *Set up DropTracker* button plus a live
  ``/group-setup`` mention — no product blurb, that lives behind *What is
  DropTracker?*. Requires the GUILDS intent
  (added alongside this module — the old services/bot_state.py listener was
  dead code without it).
- **Wizard** (no group yet): permission health-check → WiseOldMan group link
  (modal, accepts an id or a pasted URL, live preview) → group name (modal,
  prefilled from WOM) → creation through the same shared
  ``db.group_creation.create_web_group`` service the website uses → channel
  pickers (native ChannelSelectMenu, each choice permission-probed on the
  spot) → notification essentials → done.
- **Config panel** (group exists): category pages generated from
  ``web_api.config_registry`` — booleans as one multi-select, channels as
  ChannelSelects, numbers/text as modals, enums as selects. A new registry
  key shows up here automatically.

Conventions follow services/player_settings_panel.py: ``gset:`` custom_id
prefix, all state in the custom_id (persistent across restarts), one
short-lived Session per interaction, panels are ephemeral. Config writes go
through services/group_config_writer (registry validation + AuditLog +
cache invalidation).
"""
from __future__ import annotations

import re

import interactions
from interactions import (
    ActionRow,
    Button,
    ButtonStyle,
    ChannelSelectMenu,
    ChannelType,
    ComponentContext,
    Extension,
    Modal,
    Permissions,
    ShortText,
    SlashContext,
    StringSelectMenu,
    StringSelectOption,
    listen,
    slash_command,
)
from interactions.api.events import Component, GuildJoin, ModalCompletion

from db.app_logger import AppLogger
from db.models import Group, Guild, Session, User
from services.guild_permissions import (
    bot_guild_permission_report,
    missing_channel_perms,
    render_checklist,
)
from services.group_config_writer import (
    get_group_config_values,
    set_group_config,
    validate_updates,
)
from utils.i18n import ctx_locale, group_locale, ldesc, msg, normalize_locale, tr

app_logger = AppLogger()

PREFIX = "gset:"
SAVED = msg("✅ **Saved.**")


def _saved(loc: str = "en") -> str:
    return tr(SAVED, loc) + "\n"
WEBSITE = "https://www.droptracker.io"
WOM_URL_RE = re.compile(r"wiseoldman\.net/groups/(\d+)", re.IGNORECASE)

# Registry keys the panel must never expose: secrets, message-id slots the
# bot itself writes, and group_name — a rename must go through
# db/group_rename.py (the web PATCH does), never a raw config row.
HIDDEN_KEYS = {
    "export_api_key",
    "wom_verification_code",
    "lootboard_message_id",
    "clan_log_message_id",
    "pvp_lootboard_message_id",
    "group_name",
}

# The wizard's "essentials" toggle page — the notification switches a brand
# new group cares about on day one. Everything else lives in the full panel.
ESSENTIAL_TOGGLES = (
    "notify_clogs", "notify_cas", "notify_pets", "notify_pbs",
    "notify_quests", "notify_deaths", "notify_diaries",
    "only_send_messages_with_images", "send_stacks_of_items",
)


def parse_wom_input(raw: str):
    """A WOM group id from a bare number or a pasted wiseoldman.net URL —
    mirrors the web wizard's parseWomId. None when unparseable."""
    raw = (raw or "").strip()
    m = WOM_URL_RE.search(raw)
    if m:
        return int(m.group(1))
    digits = raw.replace(",", "").strip()
    return int(digits) if digits.isdigit() else None


def parse_gp(raw: str):
    """GP amount with 250k/5m/1b shorthand → int, or None."""
    cleaned = (raw or "").replace(",", "").replace(" ", "").strip().lower()
    mult = 1
    if cleaned.endswith("k"):
        mult, cleaned = 1_000, cleaned[:-1]
    elif cleaned.endswith("m"):
        mult, cleaned = 1_000_000, cleaned[:-1]
    elif cleaned.endswith("b"):
        mult, cleaned = 1_000_000_000, cleaned[:-1]
    try:
        value = int(float(cleaned) * mult)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def stored_bool(value: str, default) -> bool:
    """Effective boolean of a stored config string ('' = unset → default)."""
    if value == "" or value is None:
        return bool(default)
    return str(value).strip().lower() in ("1", "true", "yes", "on")


# ── DB lookups (short-lived sessions) ────────────────────────────────────────

def group_for_guild(guild_id):
    """(group_id, group_name) linked to this Discord server, or None."""
    s = Session()
    try:
        row = (s.query(Group.group_id, Group.group_name)
               .join(Guild, Guild.group_id == Group.group_id)
               .filter(Guild.guild_id == str(guild_id)).first())
        return (int(row[0]), row[1]) if row else None
    finally:
        s.close()


def warm_channel_cache_on_join(guild_id) -> bool:
    """Queue the just-joined guild for an immediate channel-cache fetch.

    The website's group-setup wizard reaches its Channels step a minute or
    two after the invite — well inside the 5-minute sweep that would
    otherwise be the first time this guild's channels are cached — and an
    empty cache there drops both pickers to raw channel-id entry. Queued for
    known guilds too: a re-invite after a kick has a stale or dead-marked
    cache, and the drain bypasses the dead marker.

    Imports are lazy and failures swallowed: the welcome message must never
    depend on Redis being reachable. Returns whether the request was queued.
    """
    try:
        from services.channel_cache import request_channel_refresh
        from utils.redis import redis_client

        return request_channel_refresh(redis_client.client, guild_id)
    except Exception:
        return False


def upsert_guild_row(guild_id) -> None:
    from datetime import datetime

    s = Session()
    try:
        if not s.query(Guild).filter(Guild.guild_id == str(guild_id)).first():
            s.add(Guild(guild_id=str(guild_id), date_added=datetime.now()))
            s.commit()
    finally:
        s.close()


def _user_id_for_discord(discord_id):
    s = Session()
    try:
        row = s.query(User.user_id).filter(User.discord_id == str(discord_id)).first()
        return int(row[0]) if row else None
    finally:
        s.close()


async def _authorized(ctx, group_id=None) -> bool:
    """Manage Server in the server (the website wizard's bar), or (for an
    existing group) on the group's authed_users list."""
    from commands.utils import can_manage_server, is_user_authorized

    if await can_manage_server(ctx):
        return True
    if group_id is None:
        return False
    s = Session()
    try:
        group = s.query(Group).filter(Group.group_id == group_id).first()
        uid = (s.query(User.user_id)
               .filter(User.discord_id == str(ctx.author.id)).first())
        return bool(group and uid and is_user_authorized(int(uid[0]), group))
    finally:
        s.close()


# ── Registry access ──────────────────────────────────────────────────────────

def _fields():
    from utils.plugin_release import waiting_for
    from web_api.config_registry import GROUP_CONFIG_FIELDS, WEB_ONLY_CATEGORIES

    # A setting that waits for a plugin release is left out until then, and a
    # sectionlist (a hundred-odd checkboxes) is drawn on the website only.
    return [f for f in GROUP_CONFIG_FIELDS
            if f["key"] not in HIDDEN_KEYS and not f.get("managed") and f.get("type") not in ("password", "sectionlist")
            and f.get("category") not in WEB_ONLY_CATEGORIES and not waiting_for(f)]


def _categories():
    from web_api.config_registry import CONFIG_CATEGORIES

    keys_in_use = {f.get("category") for f in _fields()}
    return [c for c in CONFIG_CATEGORIES if c["key"] in keys_in_use]


def category_fields(cat_key: str):
    return [f for f in _fields() if f.get("category") == cat_key]


def _field(key: str):
    from web_api.config_registry import get_config_field

    return get_config_field(key)


def _short(value: str, limit: int = 60) -> str:
    value = value if value not in (None, "") else "—"
    value = str(value)
    return value if len(value) <= limit else value[: limit - 1] + "…"


def multiselect_chosen(field: dict, stored) -> set:
    """Option values a multiselect has chosen. ``stored`` is None when the
    group never saved the field, which means its default; a saved "" means
    none chosen."""
    raw = field.get("default") if stored is None else stored
    return {p.strip() for p in str(raw or "").split(",") if p.strip()}


def multiselect_summary(field: dict, stored, loc: str = "en") -> str:
    """The chosen options' labels, for a one-line description."""
    chosen = multiselect_chosen(field, stored)
    labels = [tr(o["label"], loc) for o in field.get("options") or [] if o["value"] in chosen]
    return ", ".join(labels) if labels else tr("None", loc)


def _label(field: dict, loc: str = "en") -> str:
    """A registry field's label in the reader's language (English when the
    registry text has no Dutch yet)."""
    return tr(field["label"], loc)


def _help(field: dict, loc: str = "en") -> str:
    return tr(field.get("help") or "", loc) if field.get("help") else ""


# ── Panel builders ───────────────────────────────────────────────────────────

def _back(custom_id: str = f"{PREFIX}home", loc: str = "en") -> Button:
    return Button(style=ButtonStyle.SECONDARY, label=tr("← Back", loc), custom_id=custom_id)


async def build_home(bot, guild_id, saved: str = "", loc: str = "en"):
    """Entry panel: config home when a group exists, wizard start otherwise."""
    linked = group_for_guild(guild_id)
    if linked:
        return build_config_home(linked, saved=saved, loc=loc)
    report = await bot_guild_permission_report(bot, guild_id)
    content = (
        "## 🏰 " + tr("Set up DropTracker for this server", loc) + "\n"
        + tr("I'll walk you through it right here — no website needed.", loc) + "\n\n"
        + "**" + tr("First, my permissions in this server:", loc) + "**\n"
        + render_checklist(report)
        + "\n\n"
        + tr("**You'll need:** a [WiseOldMan](https://wiseoldman.net) group "
             "for your clan (I sync members from it). Have its group id or page "
             "URL ready.", loc)
    )
    rows = [ActionRow(
        Button(style=ButtonStyle.SUCCESS, label=tr("Link your WiseOldMan group", loc),
               emoji="🔗", custom_id=f"{PREFIX}wom"),
        Button(style=ButtonStyle.SECONDARY, label=tr("Re-check permissions", loc),
               custom_id=f"{PREFIX}home"),
        Button(style=ButtonStyle.SECONDARY, label=tr("What is DropTracker?", loc),
               custom_id="clan_setup_info"),
    )]
    return content, rows


def build_config_home(linked, saved: str = "", loc: str = "en"):
    group_id, group_name = linked
    cats = _categories()
    content = (
        f"{saved}## ⚙️ " + tr("{group} — group settings", loc, group=group_name) + "\n"
        + tr("Pick a category to view or change its settings. Every change "
             "saves instantly and is audit-logged. (Also on "
             "[the website]({url}).)", loc, url=f"{WEBSITE}/groups/{group_id}/settings")
    )
    select = StringSelectMenu(
        *[StringSelectOption(label=tr(c["label"], loc)[:100], value=c["key"]) for c in cats],
        placeholder=tr("Choose a settings category…", loc),
        custom_id=f"{PREFIX}cfg:cat:{group_id}",
    )
    return content, [ActionRow(select)]


def build_category_page(group_id: int, cat_key: str, saved: str = "", loc: str = "en"):
    fields = category_fields(cat_key)
    cat_label = next((tr(c["label"], loc) for c in _categories() if c["key"] == cat_key), cat_key)
    bools = [f for f in fields if f.get("type") == "boolean"]
    others = [f for f in fields if f.get("type") != "boolean"]
    current = get_group_config_values(group_id, [f["key"] for f in fields])

    content = f"{saved}## ⚙️ {cat_label}\n"
    rows = []
    if bools:
        content += tr("Tick the switches you want **on**; changes save when you close the menu.", loc) + "\n"
        options = [
            StringSelectOption(
                label=_label(f, loc)[:100], value=f["key"],
                description=_help(f, loc)[:100] or None,
                default=stored_bool(current.get(f["key"], ""), f.get("default")),
            )
            for f in bools[:25]
        ]
        rows.append(ActionRow(StringSelectMenu(
            *options, placeholder=tr("Toggles — select = on…", loc),
            min_values=0, max_values=len(options),
            custom_id=f"{PREFIX}cfg:bools:{cat_key}:{group_id}",
        )))
    if others:
        # A multiselect's "" is a saved choice, not "unset": read those keys
        # again with absence kept distinct, and show labels, not ids.
        multi_keys = [f["key"] for f in others if f.get("type") == "multiselect"]
        stored_multi = (get_group_config_values(group_id, multi_keys, missing=None)
                        if multi_keys else {})
        options = [
            StringSelectOption(
                label=_label(f, loc)[:100], value=f["key"],
                description=(
                    _short(multiselect_summary(f, stored_multi.get(f["key"]), loc), 100)
                    if f.get("type") == "multiselect"
                    else _short(current.get(f["key"], ""), 100)
                ),
            )
            for f in others[:25]
        ]
        rows.append(ActionRow(StringSelectMenu(
            *options, placeholder=tr("Edit a setting…", loc),
            custom_id=f"{PREFIX}cfg:field:{cat_key}:{group_id}",
        )))
    rows.append(ActionRow(_back(loc=loc)))
    return content, rows


def build_channel_editor(group_id: int, key: str, cat_key: str, note: str = "", loc: str = "en"):
    field = _field(key)
    current = get_group_config_values(group_id, [key]).get(key, "")
    content = (
        f"{note}## 📺 {_label(field, loc)}\n"
        + (f"*{_help(field, loc)}*\n" if field.get("help") else "")
        + (tr("Current: {channel}", loc, channel=f"<#{current}>") if current
           else tr("Current: *not set*", loc))
    )
    rows = [
        ActionRow(ChannelSelectMenu(
            channel_types=[ChannelType.GUILD_TEXT, ChannelType.GUILD_NEWS],
            placeholder=tr("Pick a channel…", loc),
            custom_id=f"{PREFIX}cfg:ch:{cat_key}:{group_id}:{key}",
        )),
        ActionRow(
            _back(f"{PREFIX}cfg:page:{cat_key}:{group_id}", loc),
            Button(style=ButtonStyle.DANGER, label=tr("Clear", loc),
                   custom_id=f"{PREFIX}cfg:clear:{cat_key}:{group_id}:{key}",
                   disabled=not current),
        ),
    ]
    return content, rows


def build_select_editor(group_id: int, key: str, cat_key: str, loc: str = "en"):
    field = _field(key)
    current = get_group_config_values(group_id, [key]).get(key, "") or str(field.get("default") or "")
    content = (f"## ⚙️ {_label(field, loc)}\n"
               + (f"*{_help(field, loc)}*" if field.get("help") else ""))
    options = [
        StringSelectOption(label=str(opt)[:100], value=str(opt),
                           default=(str(opt) == current))
        for opt in (field.get("options") or [])[:25]
    ]
    rows = [
        ActionRow(StringSelectMenu(
            *options, placeholder=tr("Choose…", loc),
            custom_id=f"{PREFIX}cfg:sel:{cat_key}:{group_id}:{key}")),
        ActionRow(_back(f"{PREFIX}cfg:page:{cat_key}:{group_id}", loc)),
    ]
    return content, rows


def build_multiselect_editor(group_id: int, key: str, cat_key: str, loc: str = "en"):
    field = _field(key)
    stored = get_group_config_values(group_id, [key], missing=None).get(key)
    chosen = multiselect_chosen(field, stored)
    content = (f"## ⚙️ {_label(field, loc)}\n"
               + (f"*{_help(field, loc)}*\n" if field.get("help") else "")
               + tr("Select every one that applies; clear them all for none.", loc))
    options = [
        StringSelectOption(label=tr(str(opt["label"]), loc)[:100], value=str(opt["value"]),
                           default=(str(opt["value"]) in chosen))
        for opt in (field.get("options") or [])[:25]
    ]
    rows = [
        ActionRow(StringSelectMenu(
            *options, placeholder=tr("None", loc),
            min_values=0, max_values=len(options),
            custom_id=f"{PREFIX}cfg:msel:{cat_key}:{group_id}:{key}")),
        ActionRow(_back(f"{PREFIX}cfg:page:{cat_key}:{group_id}", loc)),
    ]
    return content, rows


def build_value_modal(group_id: int, key: str, cat_key: str, loc: str = "en") -> Modal:
    field = _field(key)
    current = get_group_config_values(group_id, [key]).get(key, "")
    placeholder = str(field.get("default")) if field.get("default") not in (None, "") else None
    return Modal(
        ShortText(
            label=_label(field, loc)[:45],
            custom_id="value",
            value=current or None,
            placeholder=(placeholder or "")[:100] or None,
            required=False,
        ),
        title=_label(field, loc)[:45],
        custom_id=f"{PREFIX}m:cfg:{cat_key}:{group_id}:{key}",
    )


# ── Wizard builders ──────────────────────────────────────────────────────────

def build_wom_preview(wom_id: int, name: str, member_count, loc: str = "en") -> tuple:
    content = (
        "## 🔗 " + tr("WiseOldMan group found", loc) + "\n"
        + tr("**{name}** — {count} members ([view]({url}))", loc, name=name,
             count=member_count or '?', url=f"https://wiseoldman.net/groups/{wom_id}")
        + "\n\n" + tr("Is this your clan?", loc)
    )
    rows = [ActionRow(
        Button(style=ButtonStyle.SUCCESS, label=tr("Yes — name my group", loc),
               custom_id=f"{PREFIX}name:{wom_id}"),
        Button(style=ButtonStyle.SECONDARY, label=tr("Re-enter", loc),
               custom_id=f"{PREFIX}wom"),
        _back(loc=loc),
    )]
    return content, rows


def build_channels_step(group_id: int, saved: str = "", loc: str = "en"):
    current = get_group_config_values(
        group_id, ["channel_id_to_post_loot", "lootboard_channel_id"])
    def _fmt(cid):
        return f"<#{cid}>" if cid else tr("*not set*", loc)
    content = (
        f"{saved}## 📺 " + tr("Where should I post?", loc) + "\n"
        + tr("**Drop notifications** — big drops, achievements: {channel}", loc,
             channel=_fmt(current['channel_id_to_post_loot'])) + "\n"
        + tr("**Lootboard** — the auto-updating loot leaderboard image: {channel}", loc,
             channel=_fmt(current['lootboard_channel_id'])) + "\n\n"
        + tr("Pick channels below (I check my permissions in each as you choose). "
             "You can set per-type channels later in the settings panel.", loc)
    )
    rows = [
        ActionRow(ChannelSelectMenu(
            channel_types=[ChannelType.GUILD_TEXT, ChannelType.GUILD_NEWS],
            placeholder=tr("Drop notifications channel…", loc),
            custom_id=f"{PREFIX}wch:{group_id}:channel_id_to_post_loot",
        )),
        ActionRow(ChannelSelectMenu(
            channel_types=[ChannelType.GUILD_TEXT, ChannelType.GUILD_NEWS],
            placeholder=tr("Lootboard channel…", loc),
            custom_id=f"{PREFIX}wch:{group_id}:lootboard_channel_id",
        )),
        ActionRow(Button(style=ButtonStyle.SUCCESS, label=tr("Continue", loc),
                         custom_id=f"{PREFIX}ess:{group_id}")),
    ]
    return content, rows


def build_essentials_step(group_id: int, saved: str = "", loc: str = "en"):
    keys = list(ESSENTIAL_TOGGLES) + ["minimum_value_to_notify"]
    current = get_group_config_values(group_id, keys)
    try:
        min_value = int(current.get("minimum_value_to_notify") or 0) or 2_500_000
    except ValueError:
        min_value = 2_500_000
    content = (
        f"{saved}## 🔔 " + tr("Notification essentials", loc) + "\n"
        + tr("Minimum drop value to announce: **{value} GP**", loc, value=f"{min_value:,}") + "\n"
        + tr("Tick what you want announced; everything is changeable later.", loc)
    )
    options = []
    for key in ESSENTIAL_TOGGLES:
        field = _field(key)
        options.append(StringSelectOption(
            label=_label(field, loc)[:100], value=key,
            description=_help(field, loc)[:100] or None,
            default=stored_bool(current.get(key, ""), field.get("default")),
        ))
    rows = [
        ActionRow(StringSelectMenu(
            *options, placeholder=tr("Announcement toggles — select = on…", loc),
            min_values=0, max_values=len(options),
            custom_id=f"{PREFIX}ess:set:{group_id}",
        )),
        ActionRow(
            Button(style=ButtonStyle.SECONDARY, label=tr("Minimum drop value…", loc),
                   emoji="💰", custom_id=f"{PREFIX}ess:minval:{group_id}"),
            Button(style=ButtonStyle.SUCCESS, label=tr("Continue", loc),
                   custom_id=f"{PREFIX}feat:{group_id}"),
        ),
    ]
    return content, rows


_STATUS_MARK = {"on": "✅", "off": "▫️", "locked": "🔒"}


def build_features_step(group_id: int, saved: str = "", pick: str | None = None, loc: str = "en"):
    """"Turn things on": the shared feature catalog (db/group_features.py,
    the same list the website wizard and admin Overview show). Toggle and
    channel features switch on right here; the rest link to the website.
    ``pick`` = a channel feature waiting for its channel."""
    from db.group_features import feature_status, get_feature

    s = Session()
    try:
        features = feature_status(s, group_id)
    finally:
        s.close()
    lines = []
    for f in features:
        mark = _STATUS_MARK.get(f["status"], "▫️")
        # Catalog titles/blurbs live in db/group_features.py; translated by
        # their English when that catalog has Dutch.
        title, blurb = tr(f["title"], loc), tr(f["blurb"], loc)
        if f["status"] == "on":
            lines.append(f"{mark} **{title}**")
        elif f["status"] == "locked":
            lines.append(f"{mark} **{title}** ({f['tier'] or tr('paid plans', loc)})")
        else:
            lines.append(f"{mark} **{title}**: {blurb}")
    content = (
        f"{saved}## ✨ " + tr("Turn things on", loc) + "\n"
        + tr("Everything without a lock is free. Pick one below to switch it on now, "
             "or browse them all on [the website]({url}).", loc,
             url=f"{WEBSITE}/groups/{group_id}/admin") + "\n\n"
        + "\n".join(lines)
    )[:2000]
    rows = []
    if pick and get_feature(pick):
        rows.append(ActionRow(ChannelSelectMenu(
            channel_types=[ChannelType.GUILD_TEXT, ChannelType.GUILD_NEWS],
            placeholder=tr("Channel for {feature}…", loc, feature=tr(get_feature(pick)['title'], loc))[:150],
            custom_id=f"{PREFIX}feat:ch:{group_id}:{pick}",
        )))
    options = [
        StringSelectOption(label=tr(f["title"], loc)[:100], value=f["key"],
                           description=tr(f["blurb"], loc)[:100])
        for f in features
        if f["status"] == "off" and f["kind"] in ("toggle", "channel")
    ]
    if options and not pick:
        rows.append(ActionRow(StringSelectMenu(
            *options[:25], placeholder=tr("Switch something on…", loc),
            custom_id=f"{PREFIX}feat:pick:{group_id}",
        )))
    rows.append(ActionRow(
        Button(style=ButtonStyle.SECONDARY, label=tr("← Back", loc),
               custom_id=f"{PREFIX}ess:{group_id}"),
        Button(style=ButtonStyle.LINK, label=tr("All features", loc),
               url=f"{WEBSITE}/groups/{group_id}/admin"),
        Button(style=ButtonStyle.SUCCESS, label=tr("Finish setup", loc),
               custom_id=f"{PREFIX}finish:{group_id}"),
    ))
    return content, rows


def build_finish_step(group_id: int, loc: str = "en"):
    # The drops channel is soft-required (web138a): setup can finish without
    # one, but then it must say so instead of "your group is live".
    drops = get_group_config_values(group_id, ["channel_id_to_post_loot"]).get(
        "channel_id_to_post_loot", "")
    has_drops = bool(drops) and drops != "0"
    head = (
        "## 🎉 " + tr("Your group is live!", loc) + "\n"
        if has_drops else
        "## ⚠️ " + tr("Almost there: no drops channel yet", loc) + "\n"
        + tr("Your group exists and members' loot is tracked, but **nothing will post "
             "to Discord** until you pick a drops channel.", loc) + "\n\n"
    )
    content = (
        head
        + tr("**Next steps for your members:**\n"
             "1. Install the **DropTracker** plugin from the RuneLite plugin hub.\n"
             "2. Optional: turn on **Use API** in its settings for live boards and in-game event updates.\n"
             "3. Link their account with `/claim-rsn` or on the website.\n"
             "4. Be in your Wise Old Man group, so their drops count for the clan.", loc) + "\n\n"
        + tr("**Post member guide here** puts those steps in this channel for everyone.", loc) + "\n"
        + tr("Run `/group-setup` any time to change settings, or use "
             "[the website]({url}) for everything else "
             "(events, points, embeds).", loc, url=f"{WEBSITE}/groups/{group_id}/admin")
    )
    buttons = []
    if not has_drops:
        buttons.append(Button(style=ButtonStyle.PRIMARY, label=tr("Pick a drops channel", loc),
                              custom_id=f"{PREFIX}chs:{group_id}"))
    buttons += [
        Button(style=ButtonStyle.SUCCESS, label=tr("Post member guide here", loc),
               custom_id=f"{PREFIX}guide:{group_id}"),
        Button(style=ButtonStyle.SECONDARY, label=tr("Open group settings", loc),
               custom_id=f"{PREFIX}home"),
        Button(style=ButtonStyle.LINK, label=tr("Your group page", loc),
               url=f"{WEBSITE}/groups/{group_id}"),
    ]
    return content, [ActionRow(*buttons)]


def build_welcome_card(guild_name, setup_cmd_id, loc: str = "en"):
    """The public card posted when the bot joins a server.

    Deliberately short: the buttons *are* the pitch, and "What is
    DropTracker?" is one click away for anyone who wants the description.
    ``setup_cmd_id`` is the ``/group-setup`` command id — ``0`` still renders
    the command name, just not as a live link.
    """
    content = (
        (tr("Thanks for adding DropTracker to **{server}**!", loc, server=guild_name)
         if guild_name else tr("Thanks for adding DropTracker!", loc))
        + "\n"
        + tr("Configure the rest of your group using the buttons below, or with "
             "{command} any time.", loc, command=f"</group-setup:{setup_cmd_id}>")
    )
    rows = [ActionRow(
        Button(style=ButtonStyle.SUCCESS, label=tr("Set up DropTracker", loc),
               emoji="🏰", custom_id=f"{PREFIX}begin"),
        Button(style=ButtonStyle.SECONDARY, label=tr("What is DropTracker?", loc),
               custom_id="clan_setup_info"),
        # The card is public and permanent otherwise; let an admin clear it
        # once the group is set up (or if they never wanted it there).
        Button(style=ButtonStyle.DANGER, label=tr("Delete this", loc),
               custom_id=f"{PREFIX}dismiss"),
    )]
    return content, rows


async def setup_command_id(bot) -> int:
    """Discord id of ``/group-setup`` for the ``</name:id>`` mention syntax.

    Same fallback as services/components.py: ``0`` when the bot is not
    connected or the command is not registered yet.
    """
    if bot is None:
        return 0
    from utils.format import get_command_id

    try:
        result = await get_command_id(bot, "group-setup")
    except Exception:
        return 0
    if result and result != "`command not yet added`":
        return result
    return 0


async def dismiss_welcome_card(ctx) -> None:
    """"Delete this" on the welcome card: remove the message it sits on.

    In a server that takes the same authorization as the rest of the panel.
    In the owner-DM fallback there is no guild to check against, and the only
    person who can see the button is the owner it was sent to.
    """
    if ctx.guild_id:
        linked = group_for_guild(ctx.guild_id)
        if not await _authorized(ctx, linked[0] if linked else None):
            await ctx.send(tr("Only someone with **Manage Server** here (or on the "
                              "group's authorized list) can remove this.", ctx_locale(ctx)),
                           ephemeral=True)
            return
    # Acknowledge as an in-place update so Discord doesn't flag the click as
    # failed, then remove the message itself — no follow-up needed.
    await ctx.defer(edit_origin=True)
    await ctx.message.delete()


# ── Extension ────────────────────────────────────────────────────────────────

class GroupOnboardingPanel(Extension):
    @slash_command(
        name="group-setup",
        description=ldesc("Set up or configure your clan's DropTracker group — right here in Discord"),
        default_member_permissions=Permissions.MANAGE_GUILD,
        dm_permission=False,
    )
    async def group_setup_cmd(self, ctx: SlashContext):
        loc = ctx_locale(ctx)
        if not ctx.guild_id:
            await ctx.send(tr("Run this inside your clan's Discord server.", loc), ephemeral=True)
            return
        linked = group_for_guild(ctx.guild_id)
        if not await _authorized(ctx, linked[0] if linked else None):
            await ctx.send(tr("You need **Manage Server** here (or to be on the "
                              "group's authorized list) to configure DropTracker.", loc),
                           ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        content, rows = await build_home(self.bot, ctx.guild_id, loc=loc)
        await ctx.send(content, components=rows, ephemeral=True)

    # ── Welcome on join (needs the GUILDS intent) ────────────────────────────
    @listen(GuildJoin)
    async def on_guild_join(self, event: GuildJoin):
        # GUILD_CREATE also fires for every guild at startup; only greet
        # genuinely new servers (no Guild row yet).
        try:
            guild = event.guild
            warm_channel_cache_on_join(guild.id)
            s = Session()
            try:
                known = s.query(Guild).filter(
                    Guild.guild_id == str(guild.id)).first() is not None
            finally:
                s.close()
            if known:
                return
            upsert_guild_row(guild.id)
            # Public card, and the server has no group (or language setting)
            # yet: the server's own Discord language.
            content, rows = build_welcome_card(
                getattr(guild, "name", None),
                await setup_command_id(self.bot),
                normalize_locale(getattr(guild, "preferred_locale", None)),
            )
            channel = getattr(guild, "system_channel", None)
            if channel is not None:
                try:
                    await channel.send(content, components=rows)
                    return
                except Exception:
                    pass
            owner = await guild.fetch_owner()
            if owner:
                await owner.send(content, components=rows)
        except Exception as e:
            app_logger.log(log_type="error",
                           data=f"guild-join welcome failed: {e}",
                           app_name="core", description="group_onboarding")

    # ── Component router ─────────────────────────────────────────────────────
    @listen(Component)
    async def on_component(self, event: Component):
        ctx: ComponentContext = event.ctx
        cid = ctx.custom_id or ""
        if not cid.startswith(PREFIX):
            return
        try:
            await self._route(ctx, cid[len(PREFIX):])
        except Exception as e:
            app_logger.log(log_type="error",
                           data=f"group-setup panel failed on {cid}: {e}",
                           app_name="core", description="group_onboarding")
            try:
                await ctx.send(tr("Something went wrong — run `/group-setup` again.", ctx_locale(ctx)),
                               ephemeral=True)
            except Exception:
                pass

    async def _route(self, ctx: ComponentContext, action: str):
        # "Delete this" on the welcome card. Sits above the server-only guard
        # because the card falls back to the owner's DMs, where the only
        # person who can click it is the one it was sent to.
        if action == "dismiss":
            await dismiss_welcome_card(ctx)
            return

        loc = ctx_locale(ctx)
        if not ctx.guild_id:
            await ctx.send(tr("This panel only works inside a server.", loc), ephemeral=True)
            return
        linked = group_for_guild(ctx.guild_id)
        if not await _authorized(ctx, linked[0] if linked else None):
            await ctx.send(tr("You need **Manage Server** here (or to be on the "
                              "group's authorized list) to use this.", loc), ephemeral=True)
            return

        # The public welcome card's button opens a fresh EPHEMERAL panel;
        # everything else edits the ephemeral panel in place.
        if action == "begin":
            content, rows = await build_home(self.bot, ctx.guild_id, loc=loc)
            await ctx.send(content, components=rows, ephemeral=True)
            return

        if action == "home":
            content, rows = await build_home(self.bot, ctx.guild_id, loc=loc)

        elif action == "wom":
            await ctx.send_modal(Modal(
                ShortText(label=tr("WOM group id or page URL", loc), custom_id="wom",
                          placeholder=tr("e.g. 1234 or wiseoldman.net/groups/1234", loc),
                          required=True),
                title=tr("Link your WiseOldMan group", loc),
                custom_id=f"{PREFIX}m:wom",
            ))
            return

        elif action.startswith("name:"):
            wom_id = int(action.split(":", 1)[1])
            from utils.wiseoldman import check_group_by_id

            name, _count, _members = await check_group_by_id(wom_id)
            await ctx.send_modal(Modal(
                ShortText(label=tr("Group name (shown everywhere)", loc),
                          custom_id="name", value=(name or "")[:30],
                          max_length=30, required=True),
                title=tr("Name your DropTracker group", loc),
                custom_id=f"{PREFIX}m:name:{wom_id}",
            ))
            return

        elif action.startswith("wch:"):
            _, gid, key = action.split(":", 2)
            note = await self._save_channel(ctx, int(gid), key, loc)
            content, rows = build_channels_step(int(gid), saved=note, loc=loc)

        elif action.startswith("ess:set:"):
            gid = int(action.rsplit(":", 1)[1])
            updates = {k: (k in set(ctx.values)) for k in ESSENTIAL_TOGGLES}
            set_group_config(gid, validate_updates(updates),
                             actor_discord_id=ctx.author.id)
            content, rows = build_essentials_step(gid, saved=_saved(loc), loc=loc)

        elif action.startswith("ess:minval:"):
            gid = int(action.rsplit(":", 1)[1])
            await ctx.send_modal(Modal(
                ShortText(label=tr("Minimum drop value (GP)", loc), custom_id="value",
                          placeholder=tr("e.g. 2500000 or 2.5m", loc), required=True),
                title=tr("Minimum drop value", loc),
                custom_id=f"{PREFIX}m:minval:{gid}",
            ))
            return

        elif action.startswith("ess:"):
            content, rows = build_essentials_step(int(action.rsplit(":", 1)[1]), loc=loc)

        elif action.startswith("feat:pick:"):
            gid = int(action.rsplit(":", 1)[1])
            key = ctx.values[0]
            from db.group_features import get_feature

            feature = get_feature(key)
            if feature is None:
                return
            if feature["kind"] == "channel":
                content, rows = build_features_step(gid, pick=key, loc=loc)
            else:
                self._enable_feature(ctx, gid, key, None)
                content, rows = build_features_step(
                    gid, saved=tr("✅ **{feature}** is on.", loc, feature=tr(feature['title'], loc)) + "\n",
                    loc=loc)

        elif action.startswith("feat:ch:"):
            _, _, gid, key = action.split(":", 3)
            gid = int(gid)
            from db.group_features import get_feature

            feature = get_feature(key)
            if feature is None or not feature.get("channel_key"):
                return
            self._enable_feature(ctx, gid, key, "pending")
            note = await self._save_channel(ctx, gid, feature["channel_key"], loc)
            content, rows = build_features_step(gid, saved=note, loc=loc)

        elif action.startswith("feat:"):
            content, rows = build_features_step(int(action.rsplit(":", 1)[1]), loc=loc)

        elif action.startswith("guide:"):
            await self._post_member_guide(ctx, int(action.rsplit(":", 1)[1]), loc)
            return

        elif action.startswith("finish:"):
            content, rows = build_finish_step(int(action.rsplit(":", 1)[1]), loc=loc)

        elif action.startswith("chs:"):
            content, rows = build_channels_step(int(action.rsplit(":", 1)[1]), loc=loc)

        # ── Config panel ────────────────────────────────────────────────────
        elif action.startswith("cfg:cat:"):
            gid = int(action.rsplit(":", 1)[1])
            content, rows = build_category_page(gid, ctx.values[0], loc=loc)

        elif action.startswith("cfg:page:"):
            _, _, cat_key, gid = action.split(":", 3)
            content, rows = build_category_page(int(gid), cat_key, loc=loc)

        elif action.startswith("cfg:bools:"):
            _, _, cat_key, gid = action.split(":", 3)
            gid = int(gid)
            selected = set(ctx.values)
            updates = {f["key"]: (f["key"] in selected)
                       for f in category_fields(cat_key)
                       if f.get("type") == "boolean"}
            set_group_config(gid, validate_updates(updates),
                             actor_discord_id=ctx.author.id)
            content, rows = build_category_page(gid, cat_key, saved=_saved(loc), loc=loc)

        elif action.startswith("cfg:field:"):
            _, _, cat_key, gid = action.split(":", 3)
            gid, key = int(gid), ctx.values[0]
            field = _field(key)
            ftype = field.get("type")
            if ftype == "channel":
                content, rows = build_channel_editor(gid, key, cat_key, loc=loc)
            elif ftype == "select":
                content, rows = build_select_editor(gid, key, cat_key, loc=loc)
            elif ftype == "multiselect":
                content, rows = build_multiselect_editor(gid, key, cat_key, loc=loc)
            else:  # int / string / text / csv / bosslist / boardstyle
                await ctx.send_modal(build_value_modal(gid, key, cat_key, loc=loc))
                return

        elif action.startswith("cfg:ch:"):
            _, _, cat_key, gid, key = action.split(":", 4)
            note = await self._save_channel(ctx, int(gid), key, loc)
            content, rows = build_category_page(int(gid), cat_key, saved=note, loc=loc)

        elif action.startswith("cfg:clear:"):
            _, _, cat_key, gid, key = action.split(":", 4)
            set_group_config(int(gid), {key: ""}, actor_discord_id=ctx.author.id)
            content, rows = build_category_page(int(gid), cat_key, saved=_saved(loc), loc=loc)

        elif action.startswith("cfg:sel:"):
            _, _, cat_key, gid, key = action.split(":", 4)
            set_group_config(int(gid), validate_updates({key: ctx.values[0]}),
                             actor_discord_id=ctx.author.id)
            content, rows = build_category_page(int(gid), cat_key, saved=_saved(loc), loc=loc)

        elif action.startswith("cfg:msel:"):
            _, _, cat_key, gid, key = action.split(":", 4)
            set_group_config(int(gid), validate_updates({key: list(ctx.values or [])}),
                             actor_discord_id=ctx.author.id)
            content, rows = build_category_page(int(gid), cat_key, saved=_saved(loc), loc=loc)

        else:
            return
        await ctx.edit_origin(content=content, components=rows)

    def _enable_feature(self, ctx: ComponentContext, group_id: int, key: str,
                        channel_id) -> None:
        """Write a catalog feature's switches. A channel feature's channel is
        saved separately by ``_save_channel`` (with its permission probe), so
        a placeholder channel only satisfies ``enable_updates`` here."""
        from db.group_features import POINTS_ENABLED_KEY, enable_updates, get_feature

        updates = enable_updates(key, channel_id)
        channel_key = get_feature(key).get("channel_key")
        if channel_key:
            updates.pop(channel_key, None)
        if updates.pop(POINTS_ENABLED_KEY, None):
            from db.point_standings import invalidate_points_active_cache

            set_group_config(group_id, {POINTS_ENABLED_KEY: "1"},
                             actor_discord_id=ctx.author.id)
            invalidate_points_active_cache(group_id)
        if updates:
            set_group_config(group_id, validate_updates(updates),
                             actor_discord_id=ctx.author.id)

    async def _post_member_guide(self, ctx: ComponentContext, group_id: int,
                                 loc: str = "en") -> None:
        """Post the members' getting-started guide publicly in this channel
        (in the group's language; the replies to the clicker in ``loc``)."""
        from services.components import build_player_setup

        s = Session()
        try:
            group = s.query(Group).filter(Group.group_id == group_id).first()
            name = group.group_name if group else None
            gloc = group_locale(s, group_id)
        finally:
            s.close()
        try:
            await ctx.channel.send(components=await build_player_setup(self.bot, group_name=name, loc=gloc))
        except Exception:
            await ctx.send(tr("⚠️ I couldn't post here. Check I can **Send Messages** and "
                              "**Embed Links** in this channel, or run `/send_player_faq` "
                              "in the channel you want.", loc), ephemeral=True)
            return
        await ctx.send(tr("✅ Posted the member guide in this channel.", loc), ephemeral=True)

    async def _save_channel(self, ctx: ComponentContext, group_id: int,
                            key: str, loc: str = "en") -> str:
        """Persist a ChannelSelect choice + probe the bot's permissions in
        it. Returns the saved/warning note for the re-render."""
        chosen = ctx.values[0]
        channel_id = str(getattr(chosen, "id", chosen))
        set_group_config(group_id, validate_updates({key: channel_id}),
                         actor_discord_id=ctx.author.id)
        channel = chosen if hasattr(chosen, "permissions_for") else None
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(channel_id))
            except Exception:
                channel = None
        missing = await missing_channel_perms(self.bot, channel) if channel is not None else []
        if missing:
            return tr("⚠️ **Saved, but I can't post there yet** — grant me {permissions} in {channel}.",
                      loc, permissions=", ".join(f"**{m}**" for m in missing),
                      channel=f"<#{channel_id}>") + "\n"
        return tr("✅ **Saved** — I can post in {channel}.", loc, channel=f"<#{channel_id}>") + "\n"

    # ── Modal completions ────────────────────────────────────────────────────
    @listen(ModalCompletion)
    async def on_modal(self, event: ModalCompletion):
        ctx = event.ctx
        cid = ctx.custom_id or ""
        if not cid.startswith(f"{PREFIX}m:"):
            return
        try:
            await self._route_modal(ctx, cid[len(PREFIX) + 2:])
        except Exception as e:
            app_logger.log(log_type="error",
                           data=f"group-setup modal failed on {cid}: {e}",
                           app_name="core", description="group_onboarding")
            try:
                await ctx.send(tr("Something went wrong — run `/group-setup` again.", ctx_locale(ctx)),
                               ephemeral=True)
            except Exception:
                pass

    async def _route_modal(self, ctx, action: str):
        loc = ctx_locale(ctx)
        if action == "wom":
            wom_id = parse_wom_input(ctx.responses.get("wom"))
            if wom_id is None:
                await ctx.send(tr("That doesn't look like a WOM group id or URL — "
                                  "try again via the panel.", loc), ephemeral=True)
                return
            from utils.wiseoldman import check_group_by_id

            name, count, _members = await check_group_by_id(wom_id)
            if not name:
                await ctx.send(tr("I couldn't find WOM group `{wom_id}` — "
                                  "double-check the id, or create your group at "
                                  "https://wiseoldman.net/groups/create first.", loc, wom_id=wom_id),
                               ephemeral=True)
                return
            content, rows = build_wom_preview(wom_id, name, count, loc)
            await ctx.send(content, components=rows, ephemeral=True)

        elif action.startswith("name:"):
            wom_id = int(action.split(":", 1)[1])
            group_name = (ctx.responses.get("name") or "").strip()
            from db.group_creation import create_web_group

            result = await create_web_group(
                group_name=group_name, wom_id=wom_id,
                guild_id=str(ctx.guild_id),
                owner_discord_id=str(ctx.author.id),
                owner_username=str(ctx.author.username),
                created_via="panel",
            )
            status = result.get("status")
            if status in ("created", "already_registered"):
                gid = result.get("group_id")
                note = tr("✅ **Group created!** Members are syncing from "
                          "WiseOldMan in the background.", loc) + "\n\n"
                content, rows = build_channels_step(int(gid), saved=note, loc=loc)
                await ctx.send(content, components=rows, ephemeral=True)
            else:
                friendly = {
                    "guild_conflict": tr("This server is already linked to a different group.", loc),
                    "wom_conflict": tr("WOM group `{wom_id}` is already registered to another group.",
                                       loc, wom_id=wom_id),
                    "invalid_name": tr("Group names must be 1–30 characters.", loc),
                    "invalid_wom": tr("That WOM id doesn't look right.", loc),
                }.get(status, result.get("message")
                      or tr("A database error occurred — try again shortly.", loc))
                await ctx.send(f"⚠️ {friendly}", ephemeral=True)

        elif action.startswith("minval:"):
            gid = int(action.split(":", 1)[1])
            value = parse_gp(ctx.responses.get("value"))
            if value is None:
                await ctx.send(tr("That doesn't look like a GP amount — try "
                                  "`2500000`, `2.5m` or `500k`.", loc), ephemeral=True)
                return
            set_group_config(gid, validate_updates({"minimum_value_to_notify": value}),
                             actor_discord_id=ctx.author.id)
            await ctx.send(tr("✅ Drops worth **{value} GP** or more will be "
                              "announced.", loc, value=f"{value:,}"), ephemeral=True)

        elif action.startswith("cfg:"):
            _, cat_key, gid, key = action.split(":", 3)
            gid = int(gid)
            raw = (ctx.responses.get("value") or "").strip()
            from web_api.config_registry import ConfigValidationError

            try:
                if raw == "":
                    set_group_config(gid, {key: ""}, actor_discord_id=ctx.author.id)
                else:
                    set_group_config(gid, validate_updates({key: raw}),
                                     actor_discord_id=ctx.author.id)
            except (ConfigValidationError, ValueError) as e:
                await ctx.send(f"⚠️ {e}", ephemeral=True)
                return
            field = _field(key)
            await ctx.send(tr("✅ **{setting}** saved.", loc, setting=_label(field, loc)), ephemeral=True)


def setup(bot):
    GroupOnboardingPanel(bot)
