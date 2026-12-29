"""Pure pieces of the in-Discord Submit button (suggestion #198).

Members send a drop, collection log slot, personal best, combat achievement or
pet from a button instead of remembering ``/submit``:

    Submit button (``dtsubmit:open``)        -> ephemeral "what are you submitting?"
    type picker   (``dtsubmit:type``)        -> a modal with that type's fields,
                                                an account picker when the member
                                                has several, and a screenshot upload
    modal submit  (``dtsubmit:modal:<type>``) -> the same intake /submit uses

The button lives on the Activity launcher card (``submit_on_launch_card``) and/or
its own standing card (``submit_panel_channel``). The modal is sent as raw JSON
because it uses Discord's Label + File Upload modal components, which the
bundled interactions.py predates; :func:`parse_modal_submit` reads both the new
Label shape and the classic ActionRow shape.

Nothing here touches Discord or the database, so it is unit-tested directly
(``services/submit_panel_discord.py`` is the shell).
"""
from __future__ import annotations

import hashlib
from typing import Optional

from utils.i18n import msg, tr

SUBMIT_BUTTON_ID = "dtsubmit:open"
SUBMIT_BUTTON_LABEL = msg("Submit")
TYPE_SELECT_ID = "dtsubmit:type"
MODAL_PREFIX = "dtsubmit:modal:"

#: The single card's old settings and bookkeeping rows. The channel key is
#: still how the feature hub and the Discord panel ask for a card; the bot
#: moves all four into ``group_submit_cards`` (web194a).
PANEL_CHANNEL_KEY = "submit_panel_channel"
PANEL_MESSAGE_KEY = "submit_panel_message"
PANEL_REF_KEY = "submit_panel_message_id"
PANEL_VARIANT_KEY = "submit_panel_variant"

DEFAULT_PANEL_MESSAGE = (
    "Got a drop, a personal best or a collection log slot the plugin didn't catch? "
    "Tap **Submit**, fill in what you got and add your screenshot."
)

#: (type, label, description) for the type picker, in display order.
TYPE_CHOICES = (
    ("drop", msg("Drop"), msg("An item you received")),
    ("clog", msg("Collection log slot"), msg("A new collection log unlock")),
    ("pb", msg("Personal best"), msg("A new best kill time")),
    ("ca", msg("Combat achievement"), msg("A task you completed")),
    ("pet", msg("Pet"), msg("A pet you received")),
)
TYPE_LABELS = {key: label for key, label, _d in TYPE_CHOICES}

#: Modal titles per type (Discord caps them at 45 characters).
MODAL_TITLES = {
    "drop": msg("Submit a drop"),
    "clog": msg("Submit a collection log slot"),
    "pb": msg("Submit a personal best"),
    "ca": msg("Submit a combat achievement"),
    "pet": msg("Submit a pet"),
}

CA_TIERS = ("easy", "medium", "hard", "elite", "master", "grandmaster")

#: "Which pet did you mean?" buttons: ``dtsubmit:petpick:<token>:<index>``.
PET_PICK_PREFIX = "dtsubmit:petpick:"
PET_PICK_MAX = 5

PROOF_FIELD = "proof"
ACCOUNT_FIELD = "account"

# Discord component types used in the raw modal.
_TEXT_INPUT, _STRING_SELECT, _LABEL, _FILE_UPLOAD = 4, 3, 18, 19
_SHORT = 1
_MAX_SELECT_OPTIONS = 25


DEFAULT_PANEL_TITLE = msg("Submit an entry")


def card_variant(title, message, button_label, color, loc: str = "en") -> str:
    """Short fingerprint of what a card shows: a change edits the message."""
    shown = "\x1f".join(str(v or "").strip() for v in (title, message, button_label, color, loc))
    return "c" + hashlib.sha1(shown.encode("utf-8")).hexdigest()[:12]


def modal_custom_id(sub_type: str) -> str:
    return f"{MODAL_PREFIX}{sub_type}"


def modal_type(custom_id: str) -> Optional[str]:
    """The submission type a modal custom_id carries, or None."""
    if not isinstance(custom_id, str) or not custom_id.startswith(MODAL_PREFIX):
        return None
    sub_type = custom_id[len(MODAL_PREFIX):]
    return sub_type if sub_type in TYPE_LABELS else None


def _text(custom_id, label, *, required, placeholder=None, max_length=100, description=None):
    component = {"type": _TEXT_INPUT, "custom_id": custom_id, "style": _SHORT,
                 "required": required, "max_length": max_length}
    if placeholder:
        component["placeholder"] = placeholder
    field = {"type": _LABEL, "label": label, "component": component}
    if description:
        field["description"] = description
    return field


def _select(custom_id, label, options, *, description=None):
    field = {
        "type": _LABEL,
        "label": label,
        "component": {
            "type": _STRING_SELECT,
            "custom_id": custom_id,
            "required": True,
            "min_values": 1,
            "max_values": 1,
            "options": options[:_MAX_SELECT_OPTIONS],
        },
    }
    if description:
        field["description"] = description
    return field


def _type_fields(sub_type: str, loc: str = "en") -> list:
    if sub_type == "drop":
        return [
            _text("item", tr("Item", loc), required=True, placeholder="Abyssal whip"),
            _text("npc", tr("Where it came from", loc), required=True, placeholder="Abyssal demon"),
            _text("quantity", tr("Quantity", loc), required=False, placeholder="1", max_length=10),
        ]
    if sub_type == "clog":
        return [
            _text("item", tr("Collection log item", loc), required=True, placeholder="Dragon pickaxe"),
            _text("npc", tr("Where it came from", loc), required=False, placeholder="Callisto"),
            _text("kc", tr("Kill count", loc), required=False, max_length=10),
        ]
    if sub_type == "pb":
        return [
            _text("npc", tr("Boss", loc), required=True, placeholder="Vorkath"),
            _text("time", tr("Kill time", loc), required=True, placeholder="1:23.4", max_length=12),
            _text("team_size", tr("Team size", loc), required=False, placeholder="1", max_length=3),
        ]
    if sub_type == "ca":
        return [
            _text("task", tr("Task", loc), required=True, placeholder="Faithless Crypt Run"),
            _select("tier", tr("Tier", loc), [{"label": t.title(), "value": t} for t in CA_TIERS]),
        ]
    if sub_type == "pet":
        return [
            _text("item", tr("Pet", loc), required=True, placeholder="Smol heredit",
                  description=tr("Its in-game name. A short name like \"smol\" works too.", loc)),
            _text("npc", tr("Where it came from", loc), required=False, placeholder="Sol Heredit",
                  description=tr("The boss, skill or activity. Helps us pick the right pet.", loc)),
            _text("kc", tr("Kill count", loc), required=False, max_length=10),
        ]
    raise ValueError(f"unknown submission type {sub_type!r}")


def build_modal(sub_type: str, accounts: list, *, with_upload: bool = True,
                loc: str = "en") -> dict:
    """The raw modal (interaction callback ``data``) for one submission type.

    ``accounts`` are the member's claimed RSNs: with more than one, an account
    picker comes first. Discord allows five top-level components; every type
    has at most three fields, plus the account picker and the screenshot.
    """
    components = []
    names = [str(a) for a in accounts if a]
    if len(names) > 1:
        components.append(_select(
            ACCOUNT_FIELD, tr("Account", loc),
            [{"label": n[:100], "value": n[:100]} for n in names]))
    components.extend(_type_fields(sub_type, loc))
    if with_upload:
        components.append({
            "type": _LABEL,
            "label": tr("Screenshot", loc),
            "description": tr("Optional, but your clan's staff may ask for one.", loc),
            "component": {"type": _FILE_UPLOAD, "custom_id": PROOF_FIELD,
                          "min_values": 0, "max_values": 1, "required": False},
        })
    return {
        "custom_id": modal_custom_id(sub_type),
        "title": tr(MODAL_TITLES[sub_type], loc)[:45],
        "components": components[:5],
    }


def parse_modal_submit(data: dict) -> tuple[dict, list]:
    """``(values, attachments)`` from a MODAL_SUBMIT interaction's ``data``.

    ``values`` maps custom_id -> text (a select's first choice). ``attachments``
    are the uploaded files' resolved attachment dicts (url, content_type,
    size, filename). Handles Label-wrapped components (``component``) and the
    classic ActionRow shape (``components``).
    """
    values: dict = {}
    attachment_ids: list = []

    def _take(component):
        if not isinstance(component, dict):
            return
        custom_id = component.get("custom_id")
        kind = component.get("type")
        if not custom_id:
            return
        if kind == _FILE_UPLOAD:
            attachment_ids.extend(str(v) for v in (component.get("values") or []))
        elif "values" in component:
            chosen = component.get("values") or []
            values[custom_id] = str(chosen[0]) if chosen else ""
        else:
            values[custom_id] = str(component.get("value") or "")

    for top in (data or {}).get("components") or []:
        if not isinstance(top, dict):
            continue
        if isinstance(top.get("component"), dict):
            _take(top["component"])
        for child in top.get("components") or []:
            _take(child)

    resolved = ((data or {}).get("resolved") or {}).get("attachments") or {}
    attachments = [resolved[a] for a in attachment_ids if isinstance(resolved.get(a), dict)]
    return values, attachments


def _int_or_none(raw, name: str, minimum: int = 0, loc: str = "en"):
    """``name`` is the field's English label (msg-marked where passed)."""
    raw = (raw or "").strip().replace(",", "")
    if not raw:
        return None
    if not raw.isdigit():
        raise ValueError(tr("{name} must be a whole number.", loc, name=tr(name, loc)))
    value = int(raw)
    if value < minimum:
        raise ValueError(tr("{name} must be at least {minimum}.", loc, name=tr(name, loc), minimum=minimum))
    return value


def payload_fields(sub_type: str, values: dict, parse_kill_time_ms, loc: str = "en") -> dict:
    """Keyword arguments for ``build_manual_payload`` from modal values.
    Raises ValueError with a member-facing message."""
    item = (values.get("item") or "").strip() or None
    npc = (values.get("npc") or "").strip() or None
    if sub_type == "drop":
        return {"item_name": item, "npc_name": npc,
                "quantity": _int_or_none(values.get("quantity"), msg("Quantity"), 1, loc)}
    if sub_type in ("clog", "pet"):
        return {"item_name": item, "npc_name": npc,
                "kc": _int_or_none(values.get("kc"), msg("Kill count"), 0, loc)}
    if sub_type == "pb":
        time_ms = parse_kill_time_ms(values.get("time"))
        if not time_ms:
            raise ValueError(tr("Enter the kill time like 1:23.4.", loc))
        return {"npc_name": npc, "time_ms": time_ms,
                "team_size": _int_or_none(values.get("team_size"), msg("Team size"), 1, loc)}
    if sub_type == "ca":
        tier = (values.get("tier") or "").strip().lower()
        if tier not in CA_TIERS:
            raise ValueError(tr("Pick the task's tier.", loc))
        return {"task": (values.get("task") or "").strip() or None, "tier": tier}
    raise ValueError(tr("Unknown submission type.", loc))


def pet_pick_components(token: str, candidates) -> list:
    """One button per candidate pet (at most PET_PICK_MAX), as raw components."""
    buttons = [
        {"type": 2, "style": 2, "label": str(name)[:80],
         "custom_id": f"{PET_PICK_PREFIX}{token}:{i}"}
        for i, name in enumerate(list(candidates)[:PET_PICK_MAX])
    ]
    return [{"type": 1, "components": buttons}] if buttons else []


def parse_pet_pick(custom_id: str) -> Optional[tuple[str, int]]:
    """``(token, index)`` from a pet-pick button id, else None."""
    if not isinstance(custom_id, str) or not custom_id.startswith(PET_PICK_PREFIX):
        return None
    token, _, index = custom_id[len(PET_PICK_PREFIX):].rpartition(":")
    if not token or not index.isdigit():
        return None
    return token, int(index)


def interaction_user_id(payload: dict) -> Optional[str]:
    """The Discord id of whoever sent a raw interaction payload.

    interactions.py parses the same dict our raw listener gets, and its
    ``Member._process_dict`` pops ``member["user"]`` and leaves ``member["id"]``
    behind. Which listener runs first is not fixed, so read both shapes.
    """
    from utils.interaction_payload import interaction_user_id as _uid

    return _uid(payload)


def has_label_components(components) -> bool:
    """True when a modal's components use the Label shape (``component``)."""
    return any(isinstance(top, dict) and isinstance(top.get("component"), dict)
               for top in components or [])


def flatten_modal_components(components) -> list:
    """Label-wrapped modal components -> the ActionRow shape interactions.py
    expects (``[{"components": [{"custom_id", "value"}]}]``)."""
    flat = []
    for top in components or []:
        inner = []
        if isinstance(top, dict) and isinstance(top.get("component"), dict):
            inner = [top["component"]]
        elif isinstance(top, dict):
            inner = list(top.get("components") or [])
        for comp in inner:
            if not isinstance(comp, dict) or not comp.get("custom_id"):
                continue
            value = comp.get("value")
            if value is None:
                chosen = comp.get("values") or []
                value = ",".join(str(v) for v in chosen)
            flat.append({"type": 1, "components": [
                {"type": comp.get("type"), "custom_id": comp["custom_id"], "value": value}]})
    return flat
