"""
Discord context-menu extension for modifying drop submissions.

Admins can right-click a drop notification message and choose "Modify Entry"
to delete, hide/unhide, edit the GP value, or change the split participants.
All changes propagate through the database, Redis cache, and point system.

After every edit the original notification embed is **rebuilt from the
group's template** so that all placeholder-driven fields (value, points,
ranks, split members …) stay accurate.  A "History" field at the bottom of
the embed accumulates a small-text audit trail of admin changes.

Each completed change is also announced in the notification's channel (what
changed, and which admin changed it) unless the group keeps its points replies
private (``points_ephemeral_messages``, read by
``utils/group_config.points_replies_ephemeral``). The menu itself is private
to the admin who opened it whatever that setting says: its buttons delete and
edit drops and nothing checks who presses them, so it is never posted where a
member could.
"""

import json
from datetime import datetime

import interactions
from interactions import (
    ActionRow,
    Button,
    ButtonStyle,
    ComponentContext,
    ContextMenuContext,
    Embed,
    Extension,
    Message,
    Modal,
    Permissions,
    ShortText,
    StringSelectMenu,
    StringSelectOption,
    message_context_menu,
    slash_default_member_permission,
)
from interactions.api.events import Component, ModalCompletion

from sqlalchemy import func as sa_func

from db.models import (
    Drop,
    Group,
    GroupConfiguration,
    Guild,
    ItemList,
    NotifiedSubmission,
    NpcList,
    Player,
    PlayerPoints,
    Session,
    get_current_partition,
)
from db.models.drop_split import DropSplit
from services.redis_updates import RedisLootTracker, loot_tracker, get_player_list_loot_sum
from utils import clip_card, group_config
from utils.redis import redis_client
from utils.site_urls import player_link
from utils.i18n import LOCALES, ctx_locale, group_locale, tr, tr_default


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_session():
    return Session()


def _is_history_field(name) -> bool:
    """The notification's "History" field, in any language it was written in."""
    return name in {tr("History", loc) for loc in LOCALES}


def _translate_default_embed(embed, loc: str) -> None:
    """Translate a DEFAULT embed template (template group 1) in place, before
    its placeholders are filled. Never called on a group's own design."""
    if not embed or loc == "en":
        return
    for attr in ("title", "description"):
        text = getattr(embed, attr, None)
        if text:
            setattr(embed, attr, tr_default(text, loc))
    footer = getattr(embed, "footer", None)
    if footer is not None and getattr(footer, "text", None):
        footer.text = tr_default(footer.text, loc)
    author = getattr(embed, "author", None)
    if author is not None and getattr(author, "name", None):
        author.name = tr_default(author.name, loc)
    for f in getattr(embed, "fields", None) or []:
        if f.name:
            f.name = tr_default(f.name, loc)
        if f.value:
            f.value = tr_default(f.value, loc)


def _format_gp(value: int) -> str:
    return f"{value:,}"


def _embed_to_dict(embed) -> dict:
    """Safely serialise an interactions Embed to a plain dict."""
    try:
        return embed.to_dict()
    except Exception:
        d = {}
        if embed.title:
            d["title"] = embed.title
        if embed.description:
            d["description"] = embed.description
        if embed.color:
            d["color"] = embed.color.value if hasattr(embed.color, "value") else int(embed.color)
        if embed.url:
            d["url"] = embed.url
        if getattr(embed, "thumbnail", None):
            d["thumbnail"] = {"url": embed.thumbnail.url}
        if getattr(embed, "image", None):
            d["image"] = {"url": embed.image.url}
        if getattr(embed, "footer", None):
            d["footer"] = {"text": embed.footer.text}
            if getattr(embed.footer, "icon_url", None):
                d["footer"]["icon_url"] = embed.footer.icon_url
        if getattr(embed, "author", None):
            d["author"] = {"name": embed.author.name}
            if getattr(embed.author, "url", None):
                d["author"]["url"] = embed.author.url
            if getattr(embed.author, "icon_url", None):
                d["author"]["icon_url"] = embed.author.icon_url
        if embed.fields:
            d["fields"] = [
                {"name": f.name, "value": f.value, "inline": bool(f.inline)}
                for f in embed.fields
            ]
        return d


def _embed_from_dict(d: dict) -> Embed:
    """Reconstruct an Embed from a plain dict."""
    embed = Embed(
        title=d.get("title"),
        description=d.get("description"),
        color=d.get("color"),
        url=d.get("url"),
    )
    if d.get("thumbnail"):
        embed.set_thumbnail(url=d["thumbnail"]["url"])
    if d.get("image"):
        embed.set_image(url=d["image"]["url"])
    if d.get("footer"):
        embed.set_footer(
            text=d["footer"].get("text", ""),
            icon_url=d["footer"].get("icon_url"),
        )
    if d.get("author"):
        embed.set_author(
            name=d["author"].get("name", ""),
            url=d["author"].get("url"),
            icon_url=d["author"].get("icon_url"),
        )
    for field in d.get("fields", []):
        embed.add_field(name=field["name"], value=field["value"], inline=field.get("inline", False))
    return embed


# ---------------------------------------------------------------------------
# Embed rebuild — mirrors the notification service's template pipeline
# ---------------------------------------------------------------------------

def _shown_points_total(db, group_id: int, player_id: int) -> int:
    """The running points total to print beside a player in this group.

    Same rule as the boards and the award-time notification
    (``db/point_standings.display_total``): the player's own total, or their
    Discord user's combined in-group total when the group combines accounts --
    so an edited notification never quotes a different number than the one it
    replaced. Falls back to the player's own sum if that read fails.
    """
    try:
        from db.point_standings import display_total

        return int(display_total(db, group_id, player_id))
    except Exception:
        return int(
            db.query(sa_func.sum(PlayerPoints.amount))
            .filter(PlayerPoints.player_id == player_id, PlayerPoints.group_id == group_id)
            .scalar()
            or 0
        )


async def _rebuild_notification_embed(drop, player, item, npc, group_id, db):
    """
    Rebuild the Discord notification embed from the group's template using
    current DB / Redis state.  Returns a fresh Embed or *None* on failure.
    """
    from db.ops import DatabaseOperations, get_formatted_name
    from db.entitlements import has_custom_embeds
    from utils.format import replace_placeholders, format_number, format_exact_value

    db_ops = DatabaseOperations()

    upgrade_active = has_custom_embeds(group_id)
    template_group = group_id if upgrade_active else 1
    embed_template = await db_ops.get_group_embed("drop", template_group)
    if not embed_template:
        return None
    # A public post in the group's channel: the group's language. Only the
    # default design (template group 1) is translated, never a group's own.
    gloc = group_locale(db, group_id)
    try:
        from db.models import GroupEmbed

        uses_default = template_group == 1 or not (
            db.query(GroupEmbed.embed_id)
            .filter(GroupEmbed.group_id == group_id, GroupEmbed.embed_type == "drop")
            .first()
        )
    except Exception:
        uses_default = template_group == 1
    if uses_default:
        _translate_default_embed(embed_template, gloc)

    player_id = player.player_id
    player_name = player.player_name
    item_name = item.item_name if item else "Unknown"
    item_id_val = item.item_id if item else 1
    npc_name = npc.npc_name if npc else "Unknown"
    npc_id_val = npc.npc_id if npc else 1
    quantity = int(drop.quantity or 1)
    total_value = int(drop.value or 0) * quantity
    kill_count = None

    # -- rank data from Redis --
    partition = get_current_partition()

    month_key = f"player:{player_id}:{partition}:total_loot"
    month_raw = redis_client.get(month_key)
    if month_raw is not None:
        month_total_int = int(month_raw)
    else:
        score = redis_client.client.zscore(f"leaderboard:{partition}", player_id)
        month_total_int = int(float(score)) if score is not None else 0
    player_month_total = format_number(month_total_int)

    players_in_group = (
        db.query(Player.player_id)
        .join(Player.groups)
        .filter(Group.group_id == group_id)
        .all()
    )
    group_month_total = format_number(
        get_player_list_loot_sum([p.player_id for p in players_in_group])
    )

    global_rank_data = loot_tracker.get_player_rank(player_id, None, partition)
    group_rank_data = loot_tracker.get_player_rank(player_id, group_id, partition)

    if group_rank_data:
        group_rank, user_count = group_rank_data
    else:
        group_rank = None
        user_count = redis_client.client.zcard(f"leaderboard:{partition}:group:{group_id}")
    if global_rank_data:
        global_rank, total_global_players = global_rank_data
    else:
        global_rank = None
        total_global_players = redis_client.client.zcard(f"leaderboard:{partition}")

    all_groups = db.query(Group.group_id).filter(Group.group_id != 2).all()
    total_groups = max(len(all_groups) - 1, 1)
    group_totals = []
    for g in all_groups:
        gt = redis_client.zsum(f"leaderboard:{partition}:group:{g.group_id}")
        group_totals.append({"id": g.group_id, "total": gt})
    sorted_groups = sorted(group_totals, key=lambda x: x["total"], reverse=True)
    group_to_group_rank = str(
        next((i for i, g in enumerate(sorted_groups) if g["id"] == group_id), 0) + 1
    )

    formatted_name = get_formatted_name(player_name, group_id, db, player_id=player_id)

    global_rank_str = (
        f"`{global_rank}`/`{total_global_players}`"
        if global_rank is not None
        else "`?`"
    )
    group_rank_str = (
        f"`{group_rank}`/`{user_count}`"
        if group_rank is not None
        else "`?`"
    )

    # -- group points data (re-queried after mutations) --
    all_points = (
        db.query(PlayerPoints)
        .filter(PlayerPoints.entry_id == drop.drop_id, PlayerPoints.group_id == group_id)
        .all()
    )
    total_pts = sum(p.amount for p in all_points)

    members_awarded = []
    for pp in all_points:
        pp_player = db.query(Player).filter(Player.player_id == pp.player_id).first()
        pp_total = _shown_points_total(db, group_id, pp.player_id)
        members_awarded.append({
            "player_name": pp_player.player_name if pp_player else "Unknown",
            "player_id": pp.player_id,
            "points_awarded": pp.amount,
            "current_points": pp_total,
        })

    members_text = ", ".join(
        tr("{name} (+{points}, total {total})", gloc, name=m['player_name'],
           points=m['points_awarded'], total=m['current_points'])
        for m in members_awarded
    )
    suppress_members = (
        len(members_awarded) == 1
        and members_awarded[0].get("player_id") == player_id
    )

    receiver_total = _shown_points_total(db, group_id, player_id)

    video_url = getattr(drop, "video_url", None) or ""
    image_url = getattr(drop, "image_url", None) or ""

    values = {
        "{item_name}": item_name,
        "{month_name}": datetime.now().strftime("%B"),
        "{player_total_month}": f"`{player_month_total}`",
        "{global_rank}": global_rank_str,
        "{group_rank}": group_rank_str,
        "{user_count}": f"`{user_count}`",
        "{group_total_month}": f"`{group_month_total}`",
        "{group_to_group_rank}": f"`{group_to_group_rank}`/`{total_groups}`",
        "{item_id}": str(item_id_val),
        "{npc_id}": str(npc_id_val),
        "{npc_name}": npc_name,
        "{kill_count}": str(kill_count),
        "{team_size}": None,  # not stored on the drop
        "{item_value}": f"`{format_number(total_value)}`",
        "{quantity}": f"`{quantity}`",
        "{total_value}": f"`{format_exact_value(total_value)}`",
        "{player_name}": player_link(player_name, player_id),
        "{image_url}": video_url or image_url,
        "{video_url}": video_url,
        "{video_link}": f"[{tr('Video', gloc)}]({video_url})" if video_url else "",
    }

    if total_pts > 0:
        values["{group_points_awarded}"] = str(total_pts)
    if members_awarded and members_text and not suppress_members:
        values["{group_points_member_count}"] = str(len(members_awarded))
        values["{group_points_members_awarded}"] = members_text
    if receiver_total > 0:
        values["{group_points_receiver_total}"] = str(receiver_total)

    embed = replace_placeholders(embed_template, values)

    # Strip unresolved group-point placeholders (mirrors _finalize_group_points_embed)
    _gp_phs = (
        "{group_points_awarded}",
        "{group_points_receiver_total}",
        "{group_points_member_count}",
        "{group_points_members_awarded}",
    )
    for attr in ("title", "description"):
        text = getattr(embed, attr, None)
        if text and any(p in text for p in _gp_phs):
            for p in _gp_phs:
                text = text.replace(p, "")
            setattr(embed, attr, text.strip() or None)
    if embed.footer and embed.footer.text:
        for p in _gp_phs:
            embed.footer.text = embed.footer.text.replace(p, "")
    if embed.fields:
        kept = []
        for f in embed.fields:
            combined = f"{f.name or ''} {f.value or ''}"
            if any(p in combined for p in _gp_phs):
                continue
            if str(f.value or "").strip() == "":
                continue
            kept.append(f)
        embed.fields = kept

    if group_id == 2 and embed.fields:
        embed.fields = [f for f in embed.fields if "Group" not in (f.name or "")]
    if embed.fields:
        embed.fields = [f for f in embed.fields if "Source:" not in (f.name or "")]

    from services import notification_text

    notification_text.apply_footer(embed, group_id, "drop", values)

    return embed


def _extract_history(embed) -> str | None:
    """Extract the value of the History field from an embed, if present."""
    if not embed or not embed.fields:
        return None
    for f in embed.fields:
        if _is_history_field(f.name):
            return f.value
    return None


def _shares_message(notified, db) -> bool:
    """Whether this drop's Discord message also announces other drops.

    A group posting drops combined (services/combined_notifications.py) puts a
    whole kill in one message, one NotifiedSubmission row per drop. Such a
    message is never rebuilt as one drop's embed, hidden or deleted for one
    drop: the change is written to its History field instead.
    """
    if notified is None or not notified.message_id:
        return False
    try:
        return (
            db.query(sa_func.count(NotifiedSubmission.id))
            .filter(
                NotifiedSubmission.message_id == notified.message_id,
                NotifiedSubmission.group_id == notified.group_id,
                NotifiedSubmission.id != notified.id,
            )
            .scalar()
            or 0
        ) > 0
    except Exception as e:
        print(f"[EntryModifier] Could not count drops on message {notified.message_id}: {e}")
        return False


def _item_history_line(item, line: str) -> str:
    """A History line naming which drop of a combined post it is about."""
    name = getattr(item, "item_name", None)
    return f"{name}: {line}" if name else line


async def _rebuild_and_edit_message(bot, drop, player, item, npc, notified, db,
                                     history_line: str | None = None):
    """
    Rebuild the notification embed from template, carry forward the History
    field, optionally append a new history line, and edit the Discord message.
    """
    group_id = notified.group_id
    if _shares_message(notified, db):
        # A combined post: one drop's embed would erase the others.
        if history_line:
            await _update_history_field(
                bot, notified.channel_id, notified.message_id,
                _item_history_line(item, history_line), group_locale(db, group_id),
            )
        return

    # Grab existing History field from the live message before we replace it
    old_embed = await _fetch_message_embed(bot, notified.channel_id, notified.message_id)
    existing_history = _extract_history(old_embed)

    gloc = group_locale(db, group_id)
    new_embed = await _rebuild_notification_embed(drop, player, item, npc, group_id, db)
    if not new_embed:
        if history_line:
            await _update_history_field(
                bot, notified.channel_id, notified.message_id, history_line, gloc,
            )
        return

    # Re-attach the History field with the new line appended
    lines = existing_history or ""
    if history_line:
        new_line = f"-# {history_line}"
        lines = f"{lines}\n{new_line}" if lines else new_line
    if lines:
        new_embed.add_field(name=tr("History", gloc), value=lines, inline=False)

    try:
        channel = await bot.fetch_channel(int(notified.channel_id))
        if channel:
            msg = await channel.fetch_message(int(notified.message_id))
            if msg:
                await _set_embed(bot, msg, new_embed)
    except Exception as e:
        print(f"[EntryModifier] Could not edit message {notified.message_id}: {e}")


def _get_split_player_names(drop_id: int, group_id: int, receiver_player_id: int, db):
    """Return a list of player names that received split points for this drop."""
    rows = (
        db.query(PlayerPoints.player_id, Player.player_name)
        .join(Player, Player.player_id == PlayerPoints.player_id)
        .filter(
            PlayerPoints.entry_id == drop_id,
            PlayerPoints.group_id == group_id,
            PlayerPoints.player_id != receiver_player_id,
        )
        .all()
    )
    return [name for _, name in rows]


def _build_overview_embed(drop, item, npc, player, notified, split_names, all_points, loc: str = "en"):
    """Build the ephemeral overview embed shown to the admin (their language)."""
    total_pts = sum(p.amount for p in all_points)
    status = tr("Hidden", loc) if drop.hidden else tr("Active", loc)

    desc_lines = [
        tr("**Item:** {item} (x{quantity})", loc, item=item.item_name, quantity=drop.quantity),
        tr("**Player:** {player}", loc, player=player.player_name),
        tr("**NPC:** {npc}", loc, npc=npc.npc_name if npc else 'Unknown'),
        tr("**Value:** {value} GP", loc, value=_format_gp(drop.value * drop.quantity)),
        tr("**Date:** {date}", loc,
           date=drop.date_added.strftime('%b %d, %Y %H:%M') if drop.date_added else 'N/A'),
        tr("**Points Awarded:** {points}", loc, points=_format_gp(total_pts)),
    ]
    if split_names:
        desc_lines.append(tr("**Split Members:** {names}", loc, names=', '.join(split_names)))
    desc_lines.append(tr("**Status:** {status}", loc, status=status))

    embed = Embed(
        title=tr("Submission Details", loc),
        description="\n".join(desc_lines),
        color=0x2B2D31,
    )
    embed.set_thumbnail(url=f"https://static.runelite.net/cache/item/icon/{drop.item_id}.png")
    embed.set_footer(text=tr("Drop ID: {drop_id} | Notified ID: {notified_id}", loc,
                             drop_id=drop.drop_id, notified_id=notified.id))
    return embed


def _overview_buttons(notified_id: int, is_hidden: bool, loc: str = "en"):
    hide_label = tr("Unhide", loc) if is_hidden else tr("Hide", loc)
    hide_style = ButtonStyle.SUCCESS if is_hidden else ButtonStyle.SECONDARY
    return [
        ActionRow(
            Button(label=tr("Delete", loc), style=ButtonStyle.DANGER, custom_id=f"entry_delete_{notified_id}"),
            Button(label=hide_label, style=hide_style, custom_id=f"entry_hide_{notified_id}"),
            Button(label=tr("Edit Value", loc), style=ButtonStyle.PRIMARY, custom_id=f"entry_edit_value_{notified_id}"),
            Button(label=tr("Modify Splits", loc), style=ButtonStyle.PRIMARY, custom_id=f"entry_modify_splits_{notified_id}"),
        )
    ]


def _load_context(notified_id: int, db):
    """Load all related objects for a NotifiedSubmission id.  Returns a dict or None."""
    notified = db.query(NotifiedSubmission).filter(NotifiedSubmission.id == notified_id).first()
    if not notified or not notified.drop_id:
        return None

    drop = db.query(Drop).filter(Drop.drop_id == notified.drop_id).first()
    if not drop:
        return None

    item = db.query(ItemList).filter(ItemList.item_id == drop.item_id).first()
    npc = db.query(NpcList).filter(NpcList.npc_id == drop.npc_id).first()
    player = db.query(Player).filter(Player.player_id == drop.player_id).first()

    all_points = (
        db.query(PlayerPoints)
        .filter(PlayerPoints.entry_id == drop.drop_id, PlayerPoints.group_id == notified.group_id)
        .all()
    )
    split_names = _get_split_player_names(drop.drop_id, notified.group_id, drop.player_id, db)

    return {
        "notified": notified,
        "drop": drop,
        "item": item,
        "npc": npc,
        "player": player,
        "all_points": all_points,
        "split_names": split_names,
    }


async def _send_overview(ctx, notified_id: int, db, *, edit: bool = False, loc: str = "en"):
    """Send (or edit) the overview embed for a notified submission."""
    data = _load_context(notified_id, db)
    if not data:
        text = tr("Could not load submission data.", loc)
        if edit:
            await ctx.edit_origin(content=text, embeds=[], components=[])
        else:
            await ctx.send(content=text, ephemeral=True)
        return

    embed = _build_overview_embed(
        data["drop"], data["item"], data["npc"], data["player"],
        data["notified"], data["split_names"], data["all_points"], loc,
    )
    components = _overview_buttons(notified_id, data["drop"].hidden, loc)

    if edit:
        await ctx.edit_origin(embeds=[embed], components=components, content="")
    else:
        await ctx.send(embeds=[embed], components=components, ephemeral=True)


# ---------------------------------------------------------------------------
# Backend mutation helpers
# ---------------------------------------------------------------------------

def _delete_points_for_drop(drop_id: int, group_id: int, db):
    """Delete all PlayerPoints rows linked to this drop in this group."""
    db.query(PlayerPoints).filter(
        PlayerPoints.entry_id == drop_id,
        PlayerPoints.group_id == group_id,
    ).delete(synchronize_session="fetch")


def _mark_loot_rush_changed(db, drop_id: int) -> None:
    """Hiding/unhiding changes whether the drop counts in a Loot Rush: have
    any ledger holding it re-resolve it. Never raises."""
    try:
        from services.loot_rush_runtime import mark_drops_changed

        mark_drops_changed(db, [drop_id])
    except Exception as e:
        print(f"[EntryModifier] Loot Rush refresh mark failed for drop {drop_id}: {e}")


def _delete_points_for_drop_all_groups(drop_id: int, db):
    """Delete all PlayerPoints rows linked to this drop across ALL groups."""
    db.query(PlayerPoints).filter(
        PlayerPoints.entry_id == drop_id,
    ).delete(synchronize_session="fetch")


async def _re_award_points(drop, group_id, players_included, db):
    """Re-run the point award pipeline for a drop after modification."""
    from data.submissions.point_awards import check_and_award_points

    value = int(drop.value) * int(drop.quantity)
    await check_and_award_points(
        "drop",
        group_id,
        drop.player_id,
        value,
        players_included=players_included,
        item_id=drop.item_id,
        npc_id=drop.npc_id,
        quantity=int(drop.quantity),
        entry_id=drop.drop_id,
        external_session=db,
    )


def _redis_force_update(player_id: int, db):
    tracker = RedisLootTracker()
    tracker.force_update_player(player_id, session_to_use=db)


def _group_has_split_tracking(group_id: int, db) -> bool:
    cfg = (
        db.query(GroupConfiguration)
        .filter(
            GroupConfiguration.group_id == group_id,
            GroupConfiguration.config_key == "split_gp_tracking",
            GroupConfiguration.config_value == "1",
        )
        .first()
    )
    return cfg is not None


def _get_split_records(drop_id: int, group_id: int, db):
    """Return all DropSplit rows for this drop+group."""
    return (
        db.query(DropSplit)
        .filter(DropSplit.drop_id == drop_id, DropSplit.group_id == group_id)
        .all()
    )


def _reverse_split_credits(drop_id: int, group_id: int, drop_value: int, drop_partition: int, db):
    """
    Remove all group leaderboard credits associated with split records for a drop.
    Call this before deleting/hiding a split drop so leaderboard scores stay correct.
    Also restores the receiver's score to the full value (undoes the original
    downward adjustment).
    """
    from services.redis_updates import loot_tracker

    split_rows = _get_split_records(drop_id, group_id, db)
    if not split_rows:
        return

    # Each participant loses their split credit
    for row in split_rows:
        loot_tracker.add_split_credit(row.player_id, -row.split_value, drop_partition, group_id)

    # The receiver's original adjustment was (split_value - drop_value); reverse it
    split_value = split_rows[0].split_value
    receiver_restore = drop_value - split_value  # positive — restores receiver
    if receiver_restore > 0:
        # We don't have receiver_player_id here directly; get it from the drop
        drop = db.query(Drop).filter(Drop.drop_id == drop_id).first()
        if drop:
            loot_tracker.add_split_credit(drop.player_id, receiver_restore, drop_partition, group_id)


async def _try_delete_discord_message(bot, channel_id: str, message_id: str):
    try:
        channel = await bot.fetch_channel(int(channel_id))
        if channel:
            msg = await channel.fetch_message(int(message_id))
            if msg:
                await msg.delete()
    except Exception as e:
        print(f"[EntryModifier] Could not delete Discord message {message_id}: {e}")



def _inline_image(embed: Embed, msg) -> Embed:
    """Keep a screenshot shown inside the embed pointing at the message's
    own upload (suggestion #289). A rebuilt embed carries the screenshot's
    public URL, and one read back from Discord a signed CDN link that
    expires; either, re-sent as is, would show the image twice or break it."""
    from utils.format import embed_image_to_attachment

    names = [getattr(a, "filename", None) for a in (getattr(msg, "attachments", None) or ())]
    embed_image_to_attachment(embed, names)
    return embed


async def _clip_card_of(bot, msg) -> dict | None:
    """The raw message, if a video was put inside it (utils/clip_card.py).

    Such a post looks like an embed but has none, and can't be given one."""
    if not int(getattr(msg, "flags", 0) or 0) & clip_card.V2:
        return None
    raw = await bot.http.get_message(msg.channel.id, msg.id)
    return raw if raw and clip_card.is_card(raw) else None


async def _set_embed(bot, msg, embed: Embed) -> None:
    """Give a notification a new embed; its screenshot and video stay."""
    card = await _clip_card_of(bot, msg)
    if card is None:
        await msg.edit(embeds=[_inline_image(embed, msg)])
    else:
        await bot.http.edit_message(clip_card.with_embed(card, _embed_to_dict(embed)),
                                    msg.channel.id, msg.id)


async def _try_replace_embed(bot, channel_id: str, message_id: str, new_embed: Embed):
    """Replace the embed(s) on a message entirely (used for hide)."""
    try:
        channel = await bot.fetch_channel(int(channel_id))
        if channel:
            msg = await channel.fetch_message(int(message_id))
            if msg:
                await _set_embed(bot, msg, new_embed)
    except Exception as e:
        print(f"[EntryModifier] Could not replace embed on message {message_id}: {e}")


async def _try_restore_embed(bot, channel_id: str, message_id: str, embed: Embed):
    """Restore a previously-cached embed onto a message."""
    try:
        channel = await bot.fetch_channel(int(channel_id))
        if channel:
            msg = await channel.fetch_message(int(message_id))
            if msg:
                await _set_embed(bot, msg, embed)
    except Exception as e:
        print(f"[EntryModifier] Could not restore embed on message {message_id}: {e}")


async def _fetch_message_embed(bot, channel_id: str, message_id: str) -> Embed | None:
    """Fetch a message and return its first embed, or None."""
    try:
        channel = await bot.fetch_channel(int(channel_id))
        if channel:
            msg = await channel.fetch_message(int(message_id))
            if msg and msg.embeds:
                return msg.embeds[0]
            card = await _clip_card_of(bot, msg) if msg else None
            if card and clip_card.note(card):  # All that is read from it.
                embed = Embed()
                embed.add_field(name="History", value=clip_card.note(card), inline=False)
                return embed
    except Exception as e:
        print(f"[EntryModifier] Could not fetch embed from message {message_id}: {e}")
    return None


async def _update_history_field(bot, channel_id: str, message_id: str, line: str, loc: str = "en"):
    """
    Append a line to the "History" field on the message's first embed.

    If a "History" field already exists, the new line is appended.
    Otherwise a new "History" field is created.  Each entry uses Discord
    small-text markdown (-# …) for a compact audit trail.
    """
    try:
        channel = await bot.fetch_channel(int(channel_id))
        if not channel:
            return
        msg = await channel.fetch_message(int(message_id))
        card = await _clip_card_of(bot, msg) if msg else None
        if card:
            await bot.http.edit_message(clip_card.with_note(card, line, loc), msg.channel.id, msg.id)
            return
        if not msg or not msg.embeds:
            return

        embed = msg.embeds[0]
        new_line = f"-# {line}"

        history_idx = None
        if embed.fields:
            for idx, field in enumerate(embed.fields):
                if _is_history_field(field.name):
                    history_idx = idx
                    break

        if history_idx is not None:
            existing = embed.fields[history_idx].value
            embed.fields[history_idx].value = f"{existing}\n{new_line}"
        else:
            embed.add_field(name=tr("History", loc), value=new_line, inline=False)

        await msg.edit(embeds=[_inline_image(embed, msg)])
    except Exception as e:
        print(f"[EntryModifier] Could not update History field on message {message_id}: {e}")


# ---------------------------------------------------------------------------
# Change notes: the channel's record of what an admin changed
# ---------------------------------------------------------------------------

_NOTE_DELETED = 0xED4245
_NOTE_HIDDEN = 0x95A5A6
_NOTE_RESTORED = 0x2ECC71
_NOTE_EDITED = 0x3498DB


def _points_for_drop(drop_id: int, group_id: int, db) -> int:
    """This group's points for a drop, summed over everyone it paid.

    Same rows the overview's "Points Awarded" line adds up.
    """
    total = (
        db.query(sa_func.sum(PlayerPoints.amount))
        .filter(PlayerPoints.entry_id == drop_id, PlayerPoints.group_id == group_id)
        .scalar()
    )
    return int(total or 0)


def _points_line(before: int, after: int, loc: str = "en") -> str | None:
    """How the group's points for the drop moved; None when they did not."""
    if before == after:
        return None
    return tr("**Points:** {before} → {after}", loc, before=_format_gp(before), after=_format_gp(after))


def _note_names(data: dict) -> tuple[str, str]:
    """(player name, item name) from a ``_load_context`` dict, never raising:
    a note is built before the change it reports, and must not stop it."""
    player_name = getattr(data.get("player"), "player_name", None) or "Unknown"
    item_name = getattr(data.get("item"), "item_name", None) or "Unknown"
    return player_name, item_name


def _drop_lines(player_name: str, item_name: str, quantity, loc: str = "en") -> list[str]:
    return [tr("**Player:** {player}", loc, player=player_name),
            tr("**Item:** {item} (x{quantity})", loc, item=item_name, quantity=quantity or 1)]


def _note_text(lines) -> str:
    return "\n".join(line for line in lines if line)


def _deleted_note(player_name, item_name, quantity, total_value, points_before, loc: str = "en"):
    """(title, description, colour) for a deleted drop.

    The notification is deleted with the drop, so this note is the one place
    left that says which drop it was.
    """
    return tr("Drop deleted", loc), _note_text([
        *_drop_lines(player_name, item_name, quantity, loc),
        tr("**Value:** {value} GP", loc, value=_format_gp(total_value)),
        _points_line(points_before, 0, loc),
    ]), _NOTE_DELETED


def _hidden_note(points_before, loc: str = "en"):
    """Names no player, item or value, on purpose: hiding swapped the
    notification for a blank card, and repeating what it said would undo that.
    The note replies to that card, which is enough to tell which drop it was."""
    return tr("Drop hidden", loc), _note_text([
        tr("It no longer counts towards loot totals or points.", loc),
        _points_line(points_before, 0, loc),
    ]), _NOTE_HIDDEN


def _restored_note(player_name, item_name, quantity, points_before, points_after, loc: str = "en"):
    return tr("Drop restored", loc), _note_text([
        *_drop_lines(player_name, item_name, quantity, loc),
        _points_line(points_before, points_after, loc),
    ]), _NOTE_RESTORED


def _value_note(player_name, item_name, quantity, total_before, total_after,
                points_before, points_after, loc: str = "en"):
    return tr("Drop value changed", loc), _note_text([
        *_drop_lines(player_name, item_name, quantity, loc),
        tr("**Value:** {before} GP → {after} GP", loc,
           before=_format_gp(total_before), after=_format_gp(total_after)),
        _points_line(points_before, points_after, loc),
    ]), _NOTE_EDITED


def _split_note(player_name, item_name, quantity, split_names, points_before, points_after,
                loc: str = "en"):
    """Lists who the drop is split with now, not before: the old list is only
    knowable from point rows, which a group without point sharing never has."""
    return tr("Drop split changed", loc), _note_text([
        *_drop_lines(player_name, item_name, quantity, loc),
        (tr("**Split with:** {names}", loc, names=', '.join(split_names)) if split_names
         else tr("**Split with:** nobody", loc)),
        _points_line(points_before, points_after, loc),
    ]), _NOTE_EDITED


def _change_note_embed(note, actor_id, drop_id: int, loc: str = "en") -> Embed:
    title, description, color = note
    embed = Embed(title=title, description=description, color=color)
    embed.add_field(name=tr("Performed by", loc), value=f"<@{actor_id}>", inline=True)
    embed.set_footer(text=tr("Drop ID: {drop_id}", loc, drop_id=drop_id))
    return embed


async def _post_change_note(bot, channel_id, reply_to_message_id, embed: Embed) -> bool:
    """Post a change note in the notification's channel; False if nothing posted.

    Replies to the notification while it exists, so the channel can jump
    straight to the drop, and falls back to a plain message when the reply is
    refused (the notification was deleted, or the reference was rejected).
    """
    try:
        channel = await bot.fetch_channel(int(channel_id))
    except Exception as e:
        print(f"[EntryModifier] Could not fetch channel {channel_id} for a change note: {e}")
        return False
    if not channel:
        return False
    if reply_to_message_id:
        try:
            await channel.send(embeds=[embed], reply_to=int(reply_to_message_id))
            return True
        except Exception as e:
            print(f"[EntryModifier] Change note could not reply to {reply_to_message_id}: {e}")
    try:
        await channel.send(embeds=[embed])
        return True
    except Exception as e:
        print(f"[EntryModifier] Could not post a change note in channel {channel_id}: {e}")
        return False


async def _announce_change(bot, ctx, db, *, group_id, channel_id, reply_to_message_id,
                           drop_id, build_note) -> None:
    """Tell the channel what the admin changed, unless the group keeps it private.

    Call it after the admin's own reply: the interaction has 3 seconds to be
    answered, and a channel post must not spend them. ``build_note`` returns
    one of the ``_*_note`` tuples; it runs in here so that a failure building
    it lands in this function's guard, not in the caller's "operation failed"
    reply for a change that did happen. If the note cannot be posted, the
    admin hears so privately instead of assuming the channel saw it. Never
    raises: the change it reports is already saved.
    """
    try:
        if group_config.points_replies_ephemeral(db, group_id):
            return
        note = build_note()
        if note is None:
            return
        # Posted in the channel: the group's language (build_note was given it too).
        embed = _change_note_embed(note, ctx.author_id, drop_id, group_locale(db, group_id))
        if await _post_change_note(bot, channel_id, reply_to_message_id, embed):
            return
        await ctx.send(
            tr("The change is saved, but I couldn't post it in this channel. "
               "Check that I can send messages and embed links here.", ctx_locale(ctx)),
            ephemeral=True,
        )
    except Exception as e:
        print(f"[EntryModifier] Change note for drop {drop_id} failed: {e}")


async def _dispatch_entry_modal(ext, ctx):
    """Route a submitted "Modify Entry" modal; other modals are not ours."""
    cid = ctx.custom_id
    if not cid.startswith(("entry_edit_value_modal_", "entry_modify_splits_modal_")):
        return

    # Both edits re-award points, rebuild the Discord message and refresh the
    # leaderboards before replying, which routinely runs past Discord's
    # 3-second window: the modal then showed "Something went wrong" even though
    # the change went through. Acknowledge first; every reply after this is a
    # ctx.send, which becomes the follow-up.
    await ctx.defer(ephemeral=True)

    if cid.startswith("entry_edit_value_modal_"):
        await ext._process_edit_value(ctx)
    else:
        await ext._process_modify_splits(ctx)


# ---------------------------------------------------------------------------
# Extension
# ---------------------------------------------------------------------------

class EntryModifier(Extension):
    def __init__(self, bot: interactions.Client):
        self.bot = bot
        print("[EntryModifier] Extension loaded.")

    # ------------------------------------------------------------------
    # Context menu entry point
    # ------------------------------------------------------------------

    @message_context_menu(name="Modify Entry")
    @slash_default_member_permission(Permissions.ADMINISTRATOR)
    async def modify_entry(self, ctx: ContextMenuContext):
        message: Message = ctx.target
        loc = ctx_locale(ctx)
        db = _get_session()
        try:
            # Fetch the guild row once, before any permission or lookup checks.
            guild_row = db.query(Guild).filter(Guild.guild_id == str(ctx.guild_id)).first()

            if not guild_row:
                await ctx.send(tr("This guild is not configured or recognized.", loc), ephemeral=True)
                return

            # Use the group_id associated with this guild to search for the notification.
            on_message = (
                db.query(NotifiedSubmission)
                .filter(
                    NotifiedSubmission.message_id == str(message.id),
                    NotifiedSubmission.group_id == guild_row.group_id,
                )
                .order_by(NotifiedSubmission.id.asc())
                .all()
            )
            notified = on_message[0] if on_message else None

            if notified and len(on_message) > 1 and all(n.drop_id for n in on_message):
                # A combined post: ask which of its drops to change.
                await self._send_drop_picker(ctx, on_message, db, loc)
                return

            if not notified:
                await ctx.send(tr("This message is not a tracked drop notification.", loc), ephemeral=True)
                return

            if not notified.drop_id:
                await ctx.send(tr("Only drop submissions can be modified via this menu.", loc), ephemeral=True)
                return

            print(f"[EntryModifier] CTX Guild ID: {ctx.guild_id} Guild row's group id: {guild_row.group_id}")

            # Permission: guild must map to the same group, unless group_id is 2 (super-admin mode).
            if guild_row.group_id != 2 and guild_row.group_id != notified.group_id:
                print(
                    f"[EntryModifier] No permissions - Guild row's group id: {guild_row.group_id} Notified group id: {notified.group_id}"
                )
                await ctx.send(tr("You do not have permission to modify entries for this group.", loc), ephemeral=True)
                return

            await _send_overview(ctx, notified.id, db, loc=loc)
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Component router
    # ------------------------------------------------------------------

    @interactions.listen(Component)
    async def on_component(self, event: Component):
        ctx = event.ctx
        cid = ctx.custom_id

        if cid == "entry_pick":
            await self._handle_pick(ctx)
        elif cid.startswith("entry_delete_confirm_"):
            await self._handle_delete_confirm(ctx)
        elif cid.startswith("entry_delete_"):
            await self._handle_delete_prompt(ctx)
        elif cid.startswith("entry_hide_"):
            await self._handle_hide_toggle(ctx)
        elif cid.startswith("entry_edit_value_"):
            await self._handle_edit_value_modal(ctx)
        elif cid.startswith("entry_modify_splits_"):
            await self._handle_modify_splits_modal(ctx)
        elif cid.startswith("entry_cancel_"):
            await ctx.edit_origin(content=tr("Action cancelled.", ctx_locale(ctx)), embeds=[], components=[])

    # ------------------------------------------------------------------
    # Combined posts: pick one drop
    # ------------------------------------------------------------------

    async def _send_drop_picker(self, ctx, rows, db, loc: str):
        """A private menu listing the drops a combined post holds."""
        drops = {
            d.drop_id: d
            for d in db.query(Drop).filter(Drop.drop_id.in_([r.drop_id for r in rows])).all()
        }
        items = {
            i.item_id: i
            for i in db.query(ItemList).filter(
                ItemList.item_id.in_([d.item_id for d in drops.values()])
            ).all()
        }
        options = []
        for row in rows[:25]:
            drop = drops.get(row.drop_id)
            if drop is None:
                continue
            item = items.get(drop.item_id)
            name = getattr(item, "item_name", None) or tr("Drop {id}", loc, id=drop.drop_id)
            quantity = int(drop.quantity or 1)
            label = f"{quantity:,} x {name}" if quantity > 1 else name
            value = int(drop.value or 0) * quantity
            options.append(StringSelectOption(
                label=label[:100],
                value=str(row.id),
                description=_format_gp(value)[:100] + " GP",
            ))
        if not options:
            await ctx.send(tr("This message is not a tracked drop notification.", loc), ephemeral=True)
            return
        menu = StringSelectMenu(
            *options,
            placeholder=tr("Pick the drop to change", loc),
            custom_id="entry_pick",
        )
        await ctx.send(
            content=tr("This post holds {count} drops. Which one do you want to change?", loc,
                       count=len(options)),
            components=[ActionRow(menu)],
            ephemeral=True,
        )

    async def _handle_pick(self, ctx: ComponentContext):
        loc = ctx_locale(ctx)
        try:
            notified_id = int((ctx.values or [None])[0])
        except (TypeError, ValueError):
            await ctx.edit_origin(content=tr("Submission not found.", loc), embeds=[], components=[])
            return
        db = _get_session()
        try:
            notified = db.query(NotifiedSubmission).filter(NotifiedSubmission.id == notified_id).first()
            guild_row = db.query(Guild).filter(Guild.guild_id == str(ctx.guild_id)).first()
            if not notified or not guild_row or (
                guild_row.group_id != 2 and guild_row.group_id != notified.group_id
            ):
                await ctx.edit_origin(
                    content=tr("You do not have permission to modify entries for this group.", loc),
                    embeds=[], components=[],
                )
                return
            await _send_overview(ctx, notified_id, db, edit=True, loc=loc)
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------

    async def _handle_delete_prompt(self, ctx: ComponentContext):
        notified_id = int(ctx.custom_id.split("_")[-1])
        loc = ctx_locale(ctx)
        embed = Embed(
            title=tr("Confirm Deletion", loc),
            description=tr(
                "This will **permanently** remove this drop, all associated points, "
                "and update leaderboards. **This cannot be undone.**", loc
            ),
            color=0xED4245,
        )
        components = [
            ActionRow(
                Button(label=tr("Confirm Delete", loc), style=ButtonStyle.DANGER, custom_id=f"entry_delete_confirm_{notified_id}"),
                Button(label=tr("Cancel", loc), style=ButtonStyle.SECONDARY, custom_id=f"entry_cancel_{notified_id}"),
            )
        ]
        await ctx.edit_origin(embeds=[embed], components=components, content="")

    async def _handle_delete_confirm(self, ctx: ComponentContext):
        notified_id = int(ctx.custom_id.split("_")[-1])
        loc = ctx_locale(ctx)
        db = _get_session()
        try:
            data = _load_context(notified_id, db)
            if not data:
                await ctx.edit_origin(content=tr("Submission not found.", loc), embeds=[], components=[])
                return

            drop = data["drop"]
            notified = data["notified"]
            player_id = drop.player_id
            # Capture before deletion invalidates the ORM object
            orig_channel_id = notified.channel_id
            orig_message_id = notified.message_id
            group_id = notified.group_id
            shared_message = _shares_message(notified, db)
            item_name = getattr(data["item"], "item_name", None)
            drop_id = drop.drop_id
            drop_date = drop.date_added
            note = _deleted_note(
                *_note_names(data),
                drop.quantity,
                int(drop.value or 0) * int(drop.quantity or 1),
                sum(p.amount for p in data["all_points"]),
                group_locale(db, group_id),
            )

            # 1. Delete points across all groups
            _delete_points_for_drop_all_groups(drop.drop_id, db)

            # 2. Reverse split GP credits on group leaderboards for every group
            #    that has split tracking enabled, then delete the split records.
            all_split_rows = db.query(DropSplit).filter(DropSplit.drop_id == drop.drop_id).all()
            affected_split_players = {row.player_id for row in all_split_rows}
            for row in all_split_rows:
                if _group_has_split_tracking(row.group_id, db):
                    drop_value = drop.value * drop.quantity
                    _reverse_split_credits(drop.drop_id, row.group_id, drop_value, drop.partition, db)
            db.query(DropSplit).filter(DropSplit.drop_id == drop.drop_id).delete(synchronize_session="fetch")

            # 3. Delete all NotifiedSubmission records for this drop
            db.query(NotifiedSubmission).filter(NotifiedSubmission.drop_id == drop.drop_id).delete(synchronize_session="fetch")

            # 4. Delete the drop itself
            db.query(Drop).filter(Drop.drop_id == drop.drop_id).delete(synchronize_session="fetch")

            db.commit()

            # The hourly rollups only recompute older days on the periodic
            # full pass; flag this one so item/NPC totals catch up within the
            # hour (services/rollup_refold.py).
            from services import rollup_refold
            rollup_refold.mark_dirty(drop_date)

            # 5. Force update Redis for receiver and all split participants
            _redis_force_update(player_id, db)
            for split_player_id in affected_split_players:
                _redis_force_update(split_player_id, db)

            # 6. Delete the original Discord message -- unless it is a
            #    combined post still announcing other drops: note it there.
            if shared_message:
                gloc = group_locale(db, group_id)
                line = tr("Deleted by an administrator", gloc)
                await _update_history_field(
                    self.bot, orig_channel_id, orig_message_id,
                    f"{item_name}: {line}" if item_name else line, gloc,
                )
            else:
                await _try_delete_discord_message(self.bot, orig_channel_id, orig_message_id)

            await ctx.edit_origin(
                content=tr("Drop has been permanently deleted. Points reversed, leaderboards updated.", loc),
                embeds=[],
                components=[],
            )
            await _announce_change(
                self.bot, ctx, db, group_id=group_id, channel_id=orig_channel_id,
                reply_to_message_id=orig_message_id if shared_message else None,
                drop_id=drop_id, build_note=lambda: note,
            )
        except Exception as e:
            db.rollback()
            print(f"[EntryModifier] Delete failed: {e}")
            await ctx.edit_origin(content=tr("Delete failed: {error}", loc, error=e), embeds=[], components=[])
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Hide / Unhide
    # ------------------------------------------------------------------

    async def _handle_hide_toggle(self, ctx: ComponentContext):
        notified_id = int(ctx.custom_id.split("_")[-1])
        loc = ctx_locale(ctx)
        db = _get_session()
        try:
            data = _load_context(notified_id, db)
            if not data:
                await ctx.edit_origin(content=tr("Submission not found.", loc), embeds=[], components=[])
                return

            drop = data["drop"]
            notified = data["notified"]
            player_id = drop.player_id
            was_hidden = bool(drop.hidden)
            points_before = sum(p.amount for p in data["all_points"])
            # The notification and the change note are public: group's language.
            gloc = group_locale(db, notified.group_id)

            shared_message = _shares_message(notified, db)
            if not drop.hidden:
                # --- HIDE ---
                # Cache the current embed so we can restore it on unhide
                # (a combined post is never replaced, so nothing to cache).
                original_embed = None if shared_message else await _fetch_message_embed(
                    self.bot, notified.channel_id, notified.message_id,
                )
                if original_embed:
                    notified.cached_embed = json.dumps(_embed_to_dict(original_embed))

                drop.hidden = True
                _delete_points_for_drop_all_groups(drop.drop_id, db)
                notified.status = "hidden"
                _mark_loot_rush_changed(db, drop.drop_id)
                db.commit()

                # Reverse split GP credits (preserve DropSplit rows for unhide)
                if _group_has_split_tracking(notified.group_id, db):
                    drop_value = drop.value * drop.quantity
                    split_rows = _get_split_records(drop.drop_id, notified.group_id, db)
                    _reverse_split_credits(drop.drop_id, notified.group_id, drop_value, drop.partition, db)
                    for row in split_rows:
                        _redis_force_update(row.player_id, db)

                _redis_force_update(player_id, db)

                if shared_message:
                    await _update_history_field(
                        self.bot, notified.channel_id, notified.message_id,
                        _item_history_line(data["item"], tr("Hidden by an administrator", gloc)), gloc,
                    )
                else:
                    hidden_embed = Embed(
                        title=tr("[HIDDEN] Submission", gloc),
                        description=tr("This submission has been hidden by an administrator.", gloc),
                        color=0x95A5A6,
                    )
                    await _try_replace_embed(self.bot, notified.channel_id, notified.message_id, hidden_embed)
            else:
                # --- UNHIDE ---
                # Recover the old History field from the cached embed
                old_history = None
                if notified.cached_embed:
                    try:
                        cached = _embed_from_dict(json.loads(notified.cached_embed))
                        old_history = _extract_history(cached)
                    except Exception:
                        pass

                drop.hidden = False
                notified.status = "sent"
                _mark_loot_rush_changed(db, drop.drop_id)
                db.commit()

                # Re-award points for all groups this player is in
                from data.submissions.common import get_player_groups_with_global
                player = data["player"]
                player_groups = get_player_groups_with_global(db, player)
                for group in player_groups:
                    split_names = _get_split_player_names(drop.drop_id, group.group_id, drop.player_id, db)
                    await _re_award_points(drop, group.group_id, split_names or None, db)
                db.commit()

                # Re-apply split GP credits from preserved DropSplit rows
                if _group_has_split_tracking(notified.group_id, db):
                    drop_value = drop.value * drop.quantity
                    split_rows = _get_split_records(drop.drop_id, notified.group_id, db)
                    if split_rows:
                        split_value = split_rows[0].split_value
                        receiver_adjustment = split_value - drop_value
                        from services.redis_updates import loot_tracker
                        loot_tracker.add_split_credit(player_id, receiver_adjustment, drop.partition, notified.group_id)
                        for row in split_rows:
                            loot_tracker.add_split_credit(row.player_id, row.split_value, drop.partition, notified.group_id)
                            _redis_force_update(row.player_id, db)

                _redis_force_update(player_id, db)

                # Rebuild the embed from template with updated data (never
                # for a combined post, which still holds the other drops).
                rebuilt = None if shared_message else await _rebuild_notification_embed(
                    drop, player, data["item"], data["npc"], notified.group_id, db,
                )
                if shared_message:
                    await _update_history_field(
                        self.bot, notified.channel_id, notified.message_id,
                        _item_history_line(data["item"], tr("Submission restored by an administrator", gloc)),
                        gloc,
                    )
                elif rebuilt:
                    history_line = tr("Submission restored by an administrator", gloc)
                    lines = old_history or ""
                    new_line = f"-# {history_line}"
                    lines = f"{lines}\n{new_line}" if lines else new_line
                    rebuilt.add_field(name=tr("History", gloc), value=lines, inline=False)
                    await _try_restore_embed(
                        self.bot, notified.channel_id, notified.message_id, rebuilt,
                    )
                else:
                    await _update_history_field(
                        self.bot, notified.channel_id, notified.message_id,
                        tr("Submission restored by an administrator", gloc), gloc,
                    )

                notified.cached_embed = None
                db.commit()

            # Re-render the overview for the admin
            await _send_overview(ctx, notified_id, db, edit=True, loc=loc)

            def build_note():
                if not was_hidden:
                    return _hidden_note(points_before, gloc)
                return _restored_note(
                    *_note_names(data), drop.quantity, points_before,
                    _points_for_drop(drop.drop_id, notified.group_id, db), gloc,
                )

            await _announce_change(
                self.bot, ctx, db, group_id=notified.group_id,
                channel_id=notified.channel_id, reply_to_message_id=notified.message_id,
                drop_id=drop.drop_id, build_note=build_note,
            )
        except Exception as e:
            db.rollback()
            print(f"[EntryModifier] Hide toggle failed: {e}")
            await ctx.edit_origin(content=tr("Operation failed: {error}", loc, error=e), embeds=[], components=[])
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Edit Value
    # ------------------------------------------------------------------

    async def _handle_edit_value_modal(self, ctx: ComponentContext):
        notified_id = int(ctx.custom_id.split("_")[-1])
        loc = ctx_locale(ctx)
        db = _get_session()
        try:
            data = _load_context(notified_id, db)
            if not data:
                await ctx.edit_origin(content=tr("Submission not found.", loc), embeds=[], components=[])
                return

            modal = Modal(
                ShortText(
                    label=tr("New GP Value (per item)", loc),
                    custom_id="new_value",
                    placeholder=str(data["drop"].value),
                    value=str(data["drop"].value),
                    required=True,
                ),
                title=tr("Edit Drop Value", loc),
                custom_id=f"entry_edit_value_modal_{notified_id}",
            )
            await ctx.send_modal(modal)
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Modify Splits
    # ------------------------------------------------------------------

    async def _handle_modify_splits_modal(self, ctx: ComponentContext):
        notified_id = int(ctx.custom_id.split("_")[-1])
        loc = ctx_locale(ctx)
        db = _get_session()
        try:
            data = _load_context(notified_id, db)
            if not data:
                await ctx.edit_origin(content=tr("Submission not found.", loc), embeds=[], components=[])
                return

            current_splits = ", ".join(data["split_names"]) if data["split_names"] else ""
            modal = Modal(
                ShortText(
                    label=tr("Split players (comma-separated, or blank)", loc),
                    custom_id="split_players",
                    placeholder=tr("Player1, Player2, Player3", loc),
                    value=current_splits,
                    required=False,
                ),
                title=tr("Modify Split Players", loc),
                custom_id=f"entry_modify_splits_modal_{notified_id}",
            )
            await ctx.send_modal(modal)
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Modal completions
    # ------------------------------------------------------------------

    @interactions.listen(ModalCompletion)
    async def on_modal(self, event: ModalCompletion):
        await _dispatch_entry_modal(self, event.ctx)

    async def _process_edit_value(self, ctx: ComponentContext):
        notified_id = int(ctx.custom_id.split("_")[-1])
        loc = ctx_locale(ctx)
        raw_value = ctx.responses.get("new_value", "").strip()

        # Accept values like "1,500,000,000" or "1500000000"
        cleaned = raw_value.replace(",", "").replace(" ", "")
        if not cleaned.isdigit():
            await ctx.send(tr("Invalid value. Please enter a whole number.", loc), ephemeral=True)
            return

        new_value = int(cleaned)
        db = _get_session()
        try:
            data = _load_context(notified_id, db)
            if not data:
                await ctx.send(tr("Submission not found.", loc), ephemeral=True)
                return

            drop = data["drop"]
            notified = data["notified"]
            total_before = int(drop.value or 0) * int(drop.quantity or 1)
            points_before = sum(p.amount for p in data["all_points"])
            gloc = group_locale(db, notified.group_id)

            # 1. Reverse existing points
            _delete_points_for_drop_all_groups(drop.drop_id, db)

            # 2. Update the drop value
            drop.value = new_value
            notified.edited_by = None  # We don't have user_id easily; could map later
            db.commit()

            # Same as the delete path: flag the drop's day for the rollups.
            from services import rollup_refold
            rollup_refold.mark_dirty(drop.date_added)

            # 3. Re-award points for all groups
            from data.submissions.common import get_player_groups_with_global
            player = data["player"]
            player_groups = get_player_groups_with_global(db, player)
            for group in player_groups:
                split_names = _get_split_player_names(drop.drop_id, group.group_id, drop.player_id, db)
                await _re_award_points(drop, group.group_id, split_names or None, db)
            db.commit()

            # 3b. Recalculate split GP credits for groups with split tracking
            new_full_value = new_value * drop.quantity
            affected_split_players: set = set()
            for group in player_groups:
                if not _group_has_split_tracking(group.group_id, db):
                    continue
                split_rows = _get_split_records(drop.drop_id, group.group_id, db)
                if not split_rows:
                    continue
                old_split_value = split_rows[0].split_value
                total_count = 1 + len(split_rows)
                new_split_value = new_full_value // total_count
                from services.redis_updates import loot_tracker
                # Adjust each participant's leaderboard score by the delta
                participant_delta = new_split_value - old_split_value
                for row in split_rows:
                    loot_tracker.add_split_credit(row.player_id, participant_delta, drop.partition, group.group_id)
                    row.split_value = new_split_value
                    affected_split_players.add(row.player_id)
                # Adjust receiver: old offset was (old_split_value - old_full_value),
                # new offset is (new_split_value - new_full_value); apply the net delta
                old_full_value = old_split_value * total_count
                receiver_delta = (new_split_value - new_full_value) - (old_split_value - old_full_value)
                loot_tracker.add_split_credit(drop.player_id, receiver_delta, drop.partition, group.group_id)
            db.commit()

            # 4. Force update Redis for receiver and all split participants
            _redis_force_update(drop.player_id, db)
            for sp_id in affected_split_players:
                _redis_force_update(sp_id, db)

            # 5. Rebuild the notification embed so all fields reflect the change
            await _rebuild_and_edit_message(
                self.bot, drop, data["player"], data["item"], data["npc"], notified, db,
                history_line=tr("Value updated to {value} GP", gloc,
                                value=_format_gp(new_value * drop.quantity)),
            )

            # 6. Show updated overview
            await _send_overview(ctx, notified_id, db, loc=loc)

            def build_note():
                # Re-entering the value it already had changes nothing worth
                # announcing -- unless the re-award moved the points.
                total_after = new_value * int(drop.quantity or 1)
                points_after = _points_for_drop(drop.drop_id, notified.group_id, db)
                if total_after == total_before and points_after == points_before:
                    return None
                return _value_note(
                    *_note_names(data), drop.quantity, total_before, total_after,
                    points_before, points_after, gloc,
                )

            await _announce_change(
                self.bot, ctx, db, group_id=notified.group_id,
                channel_id=notified.channel_id, reply_to_message_id=notified.message_id,
                drop_id=drop.drop_id, build_note=build_note,
            )
        except Exception as e:
            db.rollback()
            print(f"[EntryModifier] Edit value failed: {e}")
            await ctx.send(tr("Edit failed: {error}", loc, error=e), ephemeral=True)
        finally:
            db.close()

    async def _process_modify_splits(self, ctx: ComponentContext):
        notified_id = int(ctx.custom_id.split("_")[-1])
        raw_players = ctx.responses.get("split_players", "").strip()

        new_split_names = [p.strip() for p in raw_players.split(",") if p.strip()] if raw_players else []

        loc = ctx_locale(ctx)
        db = _get_session()
        try:
            data = _load_context(notified_id, db)
            if not data:
                await ctx.send(tr("Submission not found.", loc), ephemeral=True)
                return

            drop = data["drop"]
            notified = data["notified"]
            points_before = sum(p.amount for p in data["all_points"])
            gloc = group_locale(db, notified.group_id)

            # 1. Reverse existing points for this group
            _delete_points_for_drop(drop.drop_id, notified.group_id, db)
            db.commit()

            # 2. Reverse split GP credits if group has split tracking
            affected_split_players: set = set()
            group_id = notified.group_id
            drop_value = drop.value * drop.quantity
            if _group_has_split_tracking(group_id, db):
                old_split_rows = _get_split_records(drop.drop_id, group_id, db)
                if old_split_rows:
                    _reverse_split_credits(drop.drop_id, group_id, drop_value, drop.partition, db)
                    for row in old_split_rows:
                        affected_split_players.add(row.player_id)
                    db.query(DropSplit).filter(
                        DropSplit.drop_id == drop.drop_id,
                        DropSplit.group_id == group_id,
                    ).delete(synchronize_session="fetch")
                    db.commit()

            # 3. Re-award points with new split list
            await _re_award_points(drop, group_id, new_split_names or None, db)
            notified.edited_by = None
            db.commit()

            # 4. Apply new split GP credits for the new participant list
            if _group_has_split_tracking(group_id, db) and new_split_names:
                from data.submissions.drop import _resolve_group_split_members
                from services.redis_updates import loot_tracker
                # The plugin path's resolver: typed names fold '-'/'_'/' ' as
                # the game does, and the receiver is dropped by id.
                valid_new = _resolve_group_split_members(
                    db, new_split_names, drop.player_id, group_id)
                if valid_new:
                    total_count = 1 + len(valid_new)
                    new_split_value = drop_value // total_count
                    receiver_adjustment = new_split_value - drop_value
                    loot_tracker.add_split_credit(drop.player_id, receiver_adjustment, drop.partition, group_id)
                    for p in valid_new:
                        split_row = DropSplit(
                            drop_id=drop.drop_id,
                            player_id=p.player_id,
                            group_id=group_id,
                            split_value=new_split_value,
                        )
                        db.add(split_row)
                        loot_tracker.add_split_credit(p.player_id, new_split_value, drop.partition, group_id)
                        affected_split_players.add(p.player_id)
                    db.commit()

            # 5. Force update Redis for receiver and all affected participants
            _redis_force_update(drop.player_id, db)
            for sp_id in affected_split_players:
                _redis_force_update(sp_id, db)

            # 6. Rebuild the notification embed so all fields reflect the change
            split_note = (tr("Split updated: {names}", gloc, names=', '.join(new_split_names))
                          if new_split_names else tr("Splits removed", gloc))
            await _rebuild_and_edit_message(
                self.bot, drop, data["player"], data["item"], data["npc"], notified, db,
                history_line=split_note,
            )

            # 7. Show updated overview
            await _send_overview(ctx, notified_id, db, loc=loc)
            await _announce_change(
                self.bot, ctx, db, group_id=group_id,
                channel_id=notified.channel_id, reply_to_message_id=notified.message_id,
                drop_id=drop.drop_id,
                build_note=lambda: _split_note(
                    *_note_names(data), drop.quantity, new_split_names,
                    points_before, _points_for_drop(drop.drop_id, group_id, db), gloc,
                ),
            )
        except Exception as e:
            db.rollback()
            print(f"[EntryModifier] Modify splits failed: {e}")
            await ctx.send(tr("Modify splits failed: {error}", loc, error=e), ephemeral=True)
        finally:
            db.close()
