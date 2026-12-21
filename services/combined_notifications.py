"""Combined notification posts: one Discord message for a batch.

Large clans asked for less noise. Three kinds of notification arrive in
batches, and each used to post one message per row:

* **Drops.** One kill's loot reaches us as one plugin payload holding every
  item. Intake stamps the payload's drop rows with a shared ``bundle_id``
  (``api/routes/webhook.process_webhook_data``), every stored item adds its
  value to the bundle's Redis tally (``record_bundle_item``) and the consumer
  marks the bundle done once the whole payload is processed
  (``mark_bundle_done``). Grouping is exact: same group, player and bundle.
* **Combat achievements** and **collection log slots.** Each completion is its
  own submission, but one kill often completes several. These are grouped by
  time: same group, player and type, sent once nothing new has arrived for
  ``QUIET_SECONDS``.

A group opts in per type (``combine_notification_types``). Nothing here sends
anything: this module decides who waits, who goes together, and what the
combined values are. ``services/notification_service`` does the sending.

A row is never held longer than ``MAX_HOLD_SECONDS`` for its type, so a lost
"done" marker or a steady trickle costs a short delay, never the post.
"""

from __future__ import annotations

import io
import json
import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Optional

from utils.i18n import msg

COMBINE_TYPES_KEY = "combine_notification_types"
COMBINED_IMAGE_KEY = "combined_drop_image"

COMBINABLE_TYPES = ("drop", "clog", "ca")
IMAGE_MODES = ("items", "top")
DEFAULT_IMAGE_MODE = "items"

# Drops wait for the bundle's "done" marker, normally a second or two. The
# others wait for a quiet spell: a kill that completes three CAs submits them
# within a second or two of each other.
QUIET_SECONDS = {"clog": 8, "ca": 8}
MAX_HOLD_SECONDS = {"drop": 30, "clog": 45, "ca": 45}
# Rows further apart than this are never one batch, whatever the timing above.
SIBLING_WINDOW_SECONDS = 120

# How many lines a list placeholder carries before "and N more".
LIST_MAX_LINES = 15
# Discord's field value limit.
FIELD_MAX = 1024

BUNDLE_TTL_SECONDS = 3600
_BUNDLE_KEY = "notif:bundle:{}"

GRID_FILENAME = "combined_items.png"


# --- settings ------------------------------------------------------------------

def parse_combine_types(raw) -> frozenset:
    """The stored multiselect value -> the types it names."""
    if not raw:
        return frozenset()
    return frozenset(p.strip() for p in str(raw).split(",") if p.strip() in COMBINABLE_TYPES)


def parse_image_mode(raw) -> str:
    value = str(raw or "").strip().lower()
    return value if value in IMAGE_MODES else DEFAULT_IMAGE_MODE


def combine_enabled(db_session, group_id, notification_type) -> bool:
    """Whether this group posts this type combined. A lookup fault says no."""
    if not group_id or notification_type not in COMBINABLE_TYPES:
        return False
    try:
        from utils import group_config as gc

        return notification_type in parse_combine_types(gc.get(db_session, group_id, COMBINE_TYPES_KEY))
    except Exception as exc:
        print(f"Couldn't read {COMBINE_TYPES_KEY} for group {group_id}: {exc}")
        return False


def image_mode(db_session, group_id) -> str:
    try:
        from utils import group_config as gc

        return parse_image_mode(gc.get(db_session, group_id, COMBINED_IMAGE_KEY))
    except Exception:
        return DEFAULT_IMAGE_MODE


# --- which rows can join a batch -------------------------------------------------

def row_can_combine(notification_type: str, data: dict) -> bool:
    """A row that must always go out on its own.

    A ``::dttest`` sample, and anything carrying a video: those wait for the
    video pipeline and attach the clip, which one combined post cannot do for
    several rows. A drop without a bundle came alone (or before bundles).
    """
    if notification_type not in COMBINABLE_TYPES or not isinstance(data, dict):
        return False
    if data.get("test") or data.get("video_key"):
        return False
    if notification_type == "drop" and not data.get("bundle_id"):
        return False
    return True


def same_batch(notification_type: str, lead: dict, other: dict) -> bool:
    """Do two combinable rows (same group, player and type) belong together?"""
    if notification_type == "drop":
        return bool(lead.get("bundle_id")) and lead.get("bundle_id") == other.get("bundle_id")
    return True


def _age(now: datetime, created_at) -> float:
    if created_at is None:
        return 0.0
    return (now - created_at).total_seconds()


def hold_decision(notification_type: str, now: datetime, created_ats: Iterable,
                  bundle_done: bool = False) -> str:
    """``"wait"`` while more of the batch may still arrive, else ``"go"``.

    Pure: ``created_ats`` are the batch's queue times. The cap is measured from
    the OLDEST row, so a steady trickle cannot hold a post back for ever.
    """
    times = [t for t in created_ats if t is not None]
    if not times:
        return "go"
    oldest_age = _age(now, min(times))
    if oldest_age >= MAX_HOLD_SECONDS.get(notification_type, 30):
        return "go"
    if notification_type == "drop":
        return "go" if bundle_done else "wait"
    newest_age = _age(now, max(times))
    return "go" if newest_age >= QUIET_SECONDS.get(notification_type, 8) else "wait"


# --- the drop bundle tally (Redis) -------------------------------------------------

def _redis():
    from utils.redis import redis_client

    return redis_client.client


def record_bundle_item(bundle_id, value) -> None:
    """Add one stored item of the bundle to its whole-loot tally. Never raises."""
    if not bundle_id:
        return
    try:
        key = _BUNDLE_KEY.format(bundle_id)
        pipe = _redis().pipeline()
        pipe.hincrby(key, "total", int(value or 0))
        pipe.hincrby(key, "count", 1)
        pipe.expire(key, BUNDLE_TTL_SECONDS)
        pipe.execute()
    except Exception as exc:
        print(f"Couldn't record bundle item for {bundle_id}: {exc}")


def mark_bundle_done(bundle_id) -> None:
    """Every item of the payload has been processed. Never raises."""
    if not bundle_id:
        return
    try:
        key = _BUNDLE_KEY.format(bundle_id)
        pipe = _redis().pipeline()
        pipe.hset(key, "done", 1)
        pipe.expire(key, BUNDLE_TTL_SECONDS)
        pipe.execute()
    except Exception as exc:
        print(f"Couldn't mark bundle {bundle_id} done: {exc}")


def bundle_state(bundle_id) -> tuple[bool, Optional[int], int]:
    """``(done, whole-loot total or None, item count)`` for a bundle."""
    if not bundle_id:
        return False, None, 0
    try:
        raw = _redis().hgetall(_BUNDLE_KEY.format(bundle_id)) or {}
    except Exception:
        return False, None, 0

    def _get(name):
        value = raw.get(name)
        if value is None:
            value = raw.get(name.encode())
        if isinstance(value, bytes):
            value = value.decode()
        return value

    done = str(_get("done") or "") == "1"
    total = _get("total")
    try:
        total = int(total) if total is not None else None
    except (TypeError, ValueError):
        total = None
    try:
        count = int(_get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    return done, total, count


# --- combining the rows' data ---------------------------------------------------------

def _int(value, default=0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


CA_TIER_ORDER = ("easy", "medium", "hard", "elite", "master", "grandmaster")
_CA_TIER_BY_NUMBER = {str(i + 1): name for i, name in enumerate(CA_TIER_ORDER)}


def _ca_tier_rank(tier) -> int:
    text = str(tier or "").strip().lower()
    text = _CA_TIER_BY_NUMBER.get(text, text)
    return CA_TIER_ORDER.index(text) + 1 if text in CA_TIER_ORDER else 0


def lead_index(notification_type: str, datas: list[dict]) -> int:
    """Which row's data the combined post is built around.

    Drops: the most valuable item. CAs: the highest-tier task. Collection log:
    a slot that completed a page, else the newest slot.
    """
    if not datas:
        return 0
    if notification_type == "drop":
        return max(range(len(datas)), key=lambda i: (_int(datas[i].get("total_value")), -i))
    if notification_type == "ca":
        return max(range(len(datas)), key=lambda i: (
            1 if datas[i].get("completed_tier") else 0,
            _ca_tier_rank(datas[i].get("tier")),
            _int(datas[i].get("points_awarded")),
            i,
        ))
    for i in range(len(datas) - 1, -1, -1):
        if datas[i].get("completed_collection"):
            return i
    return len(datas) - 1


def _merge_group_points(merged: dict, datas: list[dict]) -> None:
    """Points across the batch: awards add up, the running total is the latest."""
    awarded = sum(_int(d.get("group_points_awarded")) for d in datas)
    merged["group_points_awarded"] = awarded
    merged["points_awarded_group_sum"] = awarded
    merged["has_awarded_points"] = any(d.get("has_awarded_points") for d in datas)
    merged["group_points_receiver_total"] = max(
        (_int(d.get("group_points_receiver_total")) for d in datas), default=0
    )
    members, seen = [], set()
    for d in datas:
        for member in d.get("group_points_members_awarded") or []:
            key = json.dumps(member, sort_keys=True, default=str)
            if key not in seen:
                seen.add(key)
                members.append(member)
    merged["group_points_members_awarded"] = members
    merged["group_points_member_count"] = len(members)


@dataclass
class Combined:
    """What the sender needs to post one message for a batch."""
    notification_type: str
    data: dict              # the lead row's data, with batch-wide values merged in
    lines: list             # one display line per row, in post order
    count: int
    combined_value: int = 0     # drops: the items in this post
    loot_value: Optional[int] = None  # drops: the whole kill, under-minimum items too
    item_ids: tuple = ()        # drops: for the rendered image, most valuable first
    quantities: tuple = ()
    datas: list = field(default_factory=list)  # every row's own data, queue order
    image_mode: str = DEFAULT_IMAGE_MODE

    def list_text(self, limit: int = LIST_MAX_LINES, max_chars: int = FIELD_MAX) -> str:
        return format_list(self.lines, limit=limit, max_chars=max_chars)


def format_list(lines: list, limit: int = LIST_MAX_LINES, max_chars: int = FIELD_MAX) -> str:
    """Lines joined, cut to ``limit`` lines and ``max_chars``, with "+N more"."""
    shown = []
    for line in lines[:limit]:
        candidate = "\n".join(shown + [line])
        rest = len(lines) - len(shown) - 1
        tail = f"\n+{rest} more" if rest > 0 else ""
        if len(candidate) + len(tail) > max_chars:
            break
        shown.append(line)
    hidden = len(lines) - len(shown)
    text = "\n".join(shown)
    if hidden > 0:
        text = f"{text}\n+{hidden} more" if text else f"+{hidden} more"
    return text


def _wiki(name) -> str:
    from utils.format import _wiki_url

    return _wiki_url(name).replace("(", "%28").replace(")", "%29")


def _drop_line(data: dict) -> str:
    from utils.format import format_number
    from utils.game_emojis import emoji_for_item

    name = str(data.get("item_name") or "?")
    quantity = _int(data.get("quantity"), 1) or 1
    value = _int(data.get("total_value"))
    try:
        emoji = emoji_for_item(name) or ""
    except Exception:
        emoji = ""
    prefix = f"{emoji} " if emoji else ""
    qty = f"{quantity:,} x " if quantity > 1 else ""
    return f"{prefix}{qty}[{name}]({_wiki(name)}) (`{format_number(value)}`)"


def _ca_line(data: dict) -> str:
    task = str(data.get("task_name") or "?")
    tier = str(data.get("tier") or "").strip()
    tier = _CA_TIER_BY_NUMBER.get(tier, tier)
    points = _int(data.get("points_awarded"))
    details = ", ".join(p for p in (tier.title() if tier else "", f"`{points}` pts" if points else "") if p)
    return f"[{task}]({_wiki(task)})" + (f" ({details})" if details else "")


def _clog_line(data: dict) -> str:
    from utils.game_emojis import emoji_for_item

    name = str(data.get("item_name") or "?")
    try:
        emoji = emoji_for_item(name) or ""
    except Exception:
        emoji = ""
    prefix = f"{emoji} " if emoji else ""
    source = str(data.get("npc_name") or "").strip()
    return f"{prefix}[{name}]({_wiki(name)})" + (f" ({source})" if source else "")


def combine(notification_type: str, datas: list[dict], loot_value: Optional[int] = None) -> Combined:
    """Fold a batch's row data (queue order) into one :class:`Combined`."""
    lead = lead_index(notification_type, datas)
    merged = dict(datas[lead])
    _merge_group_points(merged, datas)
    result = _combine(notification_type, datas, merged, loot_value)
    result.datas = list(datas)
    return result


def _combine(notification_type, datas, merged, loot_value) -> Combined:
    if notification_type == "drop":
        order = sorted(range(len(datas)), key=lambda i: (-_int(datas[i].get("total_value")), i))
        ordered = [datas[i] for i in order]
        combined_value = sum(_int(d.get("total_value")) for d in datas)
        if loot_value is not None and loot_value < combined_value:
            loot_value = combined_value  # a partial tally never reads less than the post
        return Combined(
            notification_type, merged, [_drop_line(d) for d in ordered], len(datas),
            combined_value=combined_value, loot_value=loot_value,
            item_ids=tuple(d.get("item_id") for d in ordered),
            quantities=tuple(_int(d.get("quantity"), 1) or 1 for d in ordered),
        )
    if notification_type == "ca":
        merged["points_awarded"] = sum(_int(d.get("points_awarded")) for d in datas)
        totals = [_int(d.get("points_total")) for d in datas if d.get("points_total") is not None]
        if totals:
            merged["points_total"] = max(totals)
        return Combined(notification_type, merged, [_ca_line(d) for d in datas], len(datas))
    # clog
    slots = [_int(d.get("log_slots")) for d in datas if d.get("log_slots")]
    if slots:
        merged["log_slots"] = max(slots)
    return Combined(notification_type, merged, [_clog_line(d) for d in datas], len(datas))


def combined_values(combined: Combined) -> dict:
    """The placeholders a combined post adds (and the ones it redefines)."""
    from utils.format import format_exact_value, format_number

    text = combined.list_text()
    values = {"{item_count}": str(combined.count)}
    if combined.notification_type == "drop":
        values.update({
            "{item_list}": text,
            "{combined_value}": f"`{format_number(combined.combined_value)}`",
            "{loot_value}": (f"`{format_number(combined.loot_value)}`"
                             if combined.loot_value is not None else ""),
            # The post's value: an unchanged drop design reads correctly.
            "{item_value}": f"`{format_number(combined.combined_value)}`",
            "{total_value}": f"`{format_exact_value(combined.combined_value)}`",
            "{quantity}": f"`{combined.count}`",
        })
    elif combined.notification_type == "ca":
        values.update({"{task_list}": text, "{task_count}": str(combined.count)})
    else:
        values["{item_list}"] = text
    return values


def single_values(notification_type: str, data: dict) -> dict:
    """The list placeholders for a post that carries one row.

    A design written for combined posts ("{item_list}") must still read right
    when a kill drops one item, or the group has combining off: the list is
    that one line, the count is 1 (suggestion #292). Without this the line
    rendered empty, and adding {item_name} as a workaround doubled the item
    on combined posts.
    """
    from utils.format import format_number

    data = data if isinstance(data, dict) else {}
    if notification_type == "drop":
        return {
            "{item_list}": _drop_line(data),
            "{item_count}": "1",
            "{combined_value}": f"`{format_number(_int(data.get('total_value')))}`",
        }
    if notification_type == "clog":
        return {"{item_list}": _clog_line(data), "{item_count}": "1"}
    if notification_type == "ca":
        return {"{task_list}": _ca_line(data), "{task_count}": "1"}
    return {}


def list_values(notification_type: str, combined: Optional["Combined"], data: dict) -> dict:
    """:func:`combined_values` for a combined post, else :func:`single_values`."""
    if combined is not None:
        return combined_values(combined)
    return single_values(notification_type, data)


LIST_TOKEN = {"drop": "{item_list}", "clog": "{item_list}", "ca": "{task_list}"}
LIST_FIELD_NAME = {
    "drop": msg("Loot ({count})"),
    "clog": msg("New collection log slots ({count})"),
    "ca": msg("Combat achievements ({count})"),
}


def template_mentions(embed, token: str) -> bool:
    """Whether a (not yet filled) embed template uses ``token`` anywhere."""
    if embed is None:
        return False
    parts = [getattr(embed, "title", None), getattr(embed, "description", None)]
    footer = getattr(embed, "footer", None)
    parts.append(getattr(footer, "text", None) if footer else None)
    for field in getattr(embed, "fields", None) or []:
        parts.extend([getattr(field, "name", None), getattr(field, "value", None)])
    return any(token in str(p) for p in parts if p)


# --- the rendered item image -------------------------------------------------------------

GRID_MAX_ITEMS = 16
_CELL_W, _CELL_H = 36, 32
_SCALE = 2


def grid_shape(count: int) -> tuple[int, int]:
    """Columns and rows for ``count`` icons: square-ish, wider than tall."""
    count = max(1, min(count, GRID_MAX_ITEMS))
    cols = math.ceil(math.sqrt(count))
    rows = math.ceil(count / cols)
    return cols, rows


def _quantity_label(quantity: int) -> tuple[str, tuple]:
    """The game's inventory stack text and colour."""
    if quantity >= 10_000_000:
        return f"{quantity // 1_000_000}M", (0, 255, 128)
    if quantity >= 100_000:
        return f"{quantity // 1_000}K", (255, 255, 255)
    return str(quantity), (255, 255, 0)


def render_item_grid(item_ids, quantities=()) -> Optional[bytes]:
    """PNG of the items as inventory icons, or None when none could be drawn.

    Icons come from the local item store (``utils.item_images``); the caller
    fetches missing ones first. Drawn at 2x with nearest-neighbour scaling so
    the pixel art stays sharp in Discord's thumbnail slot.
    """
    try:
        from PIL import Image, ImageDraw, ImageFont

        from utils.item_images import item_image_path
    except Exception:
        return None

    ids = [i for i in item_ids if i not in (None, "", 0)][:GRID_MAX_ITEMS]
    quantities = list(quantities)[:len(ids)]
    icons = []
    for index, item_id in enumerate(ids):
        try:
            icon = Image.open(item_image_path(item_id)).convert("RGBA")
        except Exception:
            continue
        if icon.size[0] <= 1:
            continue
        qty = quantities[index] if index < len(quantities) else 1
        icons.append((icon, qty))
    if not icons:
        return None

    cols, rows = grid_shape(len(icons))
    canvas = Image.new("RGBA", (cols * _CELL_W, rows * _CELL_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("static/assets/fonts/runescape_uf.ttf", 16)
    except Exception:
        font = ImageFont.load_default()
    for index, (icon, qty) in enumerate(icons):
        x = (index % cols) * _CELL_W
        y = (index // cols) * _CELL_H
        icon.thumbnail((_CELL_W, _CELL_H))
        canvas.alpha_composite(icon, (x + (_CELL_W - icon.size[0]) // 2, y + (_CELL_H - icon.size[1]) // 2))
        if qty and qty > 1:
            text, colour = _quantity_label(int(qty))
            draw.text((x + 1, y), text, font=font, fill=(0, 0, 0, 255))
            draw.text((x, y - 1), text, font=font, fill=colour + (255,))
    canvas = canvas.resize((canvas.size[0] * _SCALE, canvas.size[1] * _SCALE), Image.NEAREST)
    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()
