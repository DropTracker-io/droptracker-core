"""The in-Discord Submit button (suggestion #198): cards, flow and modal.

Members tap **Submit** on the Activity launcher card (``submit_on_launch_card``)
or on one of the clan's Submit cards (``group_submit_cards``), pick what they are
submitting, and fill in a modal with an optional screenshot. The submission
goes through the same checks and the same intake endpoint as ``/submit``
(``commands/submissions.py``): only accounts the member has claimed, the shared
per-user rate limit, every group's manual-submission policy, and the events
engine. Members who have not linked an account are pointed at the website.

The modal is sent and answered through raw interaction calls because it uses
Discord's Label + File Upload modal components, which the bundled
interactions.py does not model. :func:`_patch_modal_context` keeps the
library's own modal parser from raising on those components (it would
otherwise log a traceback for every submit). Pure pieces live in
``services/submit_panel_core.py``.
"""
from __future__ import annotations

import logging
import secrets
import time

import httpx
from interactions import (
    ActionRow,
    AllowedMentions,
    Button,
    ButtonStyle,
    Extension,
    StringSelectMenu,
    StringSelectOption,
    listen,
)
from interactions.api.events import Component, RawGatewayEvent

from services import submit_panel_core as core
from utils.i18n import ctx_locale, group_locale, msg, tr, tr_default

log = logging.getLogger("submit_panel")

_CALLBACK_MODAL = 9
_CALLBACK_DEFERRED_MESSAGE = 5
_FLAG_EPHEMERAL = 64
_INTERACTION_MODAL_SUBMIT = 5

_COLOR_SUCCESS = 0x2ECC71
_COLOR_ERROR = 0xE74C3C
_COLOR_QUESTION = 0x3498DB

#: Flipped off for the life of the process if Discord ever refuses the File
#: Upload component, so every later modal goes straight to the plain version.
_upload_supported = True

#: Submissions waiting on a "which pet did you mean?" button, by token:
#: ``(expires_at, discord_id, sub_type, values, attachments, candidates)``.
#: In memory on purpose: a restart only means the member submits again.
_PENDING_PET_PICKS: dict = {}
_PET_PICK_TTL = 600.0


def _stash_pet_pick(discord_id, sub_type, values, attachments, candidates) -> str:
    now = time.monotonic()
    for key in [k for k, v in _PENDING_PET_PICKS.items() if v[0] < now]:
        _PENDING_PET_PICKS.pop(key, None)
    token = secrets.token_urlsafe(8)
    _PENDING_PET_PICKS[token] = (now + _PET_PICK_TTL, str(discord_id), sub_type,
                                 dict(values), list(attachments), tuple(candidates))
    return token


#: ``build_manual_payload`` name field -> the modal value it came from.
_VALUE_KEYS = {"item_name": "item", "npc_name": "npc"}

_LINK_HINT = msg(
    "Link your RuneScape account first: sign in at https://www.droptracker.io and "
    "claim it, or use `/claim-rsn`. Submissions only count for accounts you own."
)

#: The type picker's and the button's wording lives in services/submit_panel_core
#: (core.TYPE_CHOICES, core.SUBMIT_BUTTON_LABEL) and is translated where it is
#: shown here; marked again so the translation checker knows these strings.
_CORE_TEXTS = (
    msg("Submit"), msg("Submit an entry"),
    msg("Drop"), msg("An item you received"),
    msg("Collection log slot"), msg("A new collection log unlock"),
    msg("Personal best"), msg("A new best kill time"),
    msg("Combat achievement"), msg("A task you completed"),
    msg("Pet"), msg("A pet you received"),
)

#: Reply title per type once a submission went through.
_SUBMITTED_TITLES = {
    "drop": msg("Drop submitted"),
    "clog": msg("Collection log slot submitted"),
    "pb": msg("Personal best submitted"),
    "ca": msg("Combat achievement submitted"),
    "pet": msg("Pet submitted"),
}


def _raw_locale(data: dict, discord_id) -> str:
    """The member's language for a raw interaction payload (no ctx object):
    their stored choice, else their Discord client's ``locale``."""
    from types import SimpleNamespace

    return ctx_locale(SimpleNamespace(author=SimpleNamespace(id=discord_id),
                                      locale=data.get("locale")))


# ── cards ────────────────────────────────────────────────────────────────────

def submit_button(loc: str = "en", label=None) -> Button:
    return Button(style=ButtonStyle.GREEN,
                  label=(label or "").strip() or tr(core.SUBMIT_BUTTON_LABEL, loc),
                  custom_id=core.SUBMIT_BUTTON_ID)


def build_panel_card(card, loc: str = "en"):
    """One Submit card (Components V2): the clan's own wording as written, or
    the default in the group's language ``loc``."""
    from interactions.models import (
        ContainerComponent,
        SeparatorComponent,
        TextDisplayComponent,
    )

    title = (card.title or "").strip() or tr(core.DEFAULT_PANEL_TITLE, loc)
    message = (card.message or "").strip() or tr_default(core.DEFAULT_PANEL_MESSAGE, loc)
    accent = {"accent_color": int(card.color[1:], 16)} if card.color else {}
    return [
        ContainerComponent(
            TextDisplayComponent(content=f"## {title}"),
            TextDisplayComponent(content=message),
            SeparatorComponent(divider=True),
            ActionRow(submit_button(loc, card.button_label)),
            TextDisplayComponent(
                content=tr("-# Powered by the [DropTracker](https://www.droptracker.io)", loc)),
            **accent,
        )
    ]


#: How long a card Discord refused waits before the next try (a channel the
#: bot can't use stays that way until the clan changes something). Editing the
#: card tries again at once.
RETRY_SECONDS = 3600
#: card id -> (what was tried, when it may be tried again)
_refused: dict = {}


def _why(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"[:200]


async def _post_card(bot, card, loc: str = "en"):
    try:
        channel = await bot.fetch_channel(channel_id=card.channel_id)
        if channel is None:
            return None
        return await channel.send(components=build_panel_card(card, loc),
                                  allowed_mentions=AllowedMentions.none())
    except Exception as exc:
        log.warning("[SubmitPanel] couldn't post card %s to channel %s: %s", card.id,
                    card.channel_id, _why(exc))
        return None


def _edit_payload(card, loc: str) -> dict:
    from interactions.models.discord.message import process_message_payload

    return process_message_payload(components=build_panel_card(card, loc),
                                   allowed_mentions=AllowedMentions.none())


async def _edit_card(bot, card, loc: str = "en") -> str:
    """``ok``, ``gone`` (the message no longer exists) or ``failed``.

    Edits by id without fetching the message first: reading it back needs Read
    Message History, which a clan may not have given the bot. Only ``gone`` may
    be answered with a new post; anything else would leave two cards up."""
    try:
        await bot.http.edit_message(_edit_payload(card, loc), int(card.posted_channel_id),
                                    int(card.posted_message_id))
        return "ok"
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            return "gone"
        log.warning("[SubmitPanel] couldn't edit card %s (%s/%s): %s", card.id,
                    card.posted_channel_id, card.posted_message_id, _why(exc))
        return "failed"


async def _delete_message(bot, channel_id, message_id) -> None:
    try:
        await bot.http.delete_message(int(channel_id), int(message_id))
    except Exception:
        log.debug("[SubmitPanel] couldn't delete stale card %s/%s", channel_id, message_id,
                  exc_info=True)


def import_settings(session) -> int:
    """Turn ``submit_panel_*`` settings into cards and clear them.

    Carries over the one card a clan could have before web194a, message and
    all, and adds the card asked for in the feature hub or the Discord panel.
    A channel that already has a card, or a clan at the limit, adds nothing.
    Returns how many cards were added."""
    from datetime import datetime

    from db.models import GroupConfiguration, GroupSubmitCard
    from db.models.submit_card import MAX_SUBMIT_CARDS
    from services.activity_launch_core import clean_channel, parse_ref

    rows = (
        session.query(GroupConfiguration)
        .filter(GroupConfiguration.config_key.in_((
            core.PANEL_CHANNEL_KEY, core.PANEL_REF_KEY,
            core.PANEL_VARIANT_KEY, core.PANEL_MESSAGE_KEY)))
        .order_by(GroupConfiguration.id.desc())
        .all()
    )
    groups: dict = {}
    for r in rows:  # descending: the lowest id wins, as for every reader
        groups.setdefault(r.group_id, {})[r.config_key] = r.config_value or r.long_value
    added = 0
    for group_id, stored in groups.items():
        channel = clean_channel(stored.get(core.PANEL_CHANNEL_KEY))
        ref_channel, ref_message = parse_ref(stored.get(core.PANEL_REF_KEY))
        cards = (session.query(GroupSubmitCard)
                 .filter(GroupSubmitCard.group_id == group_id,
                         GroupSubmitCard.deleted_at.is_(None)).all())
        wanted = (bool(channel) and len(cards) < MAX_SUBMIT_CARDS
                  and all(c.channel_id != channel for c in cards))
        posted = bool(ref_channel and ref_message)
        if wanted or posted:
            session.add(GroupSubmitCard(
                group_id=group_id, channel_id=channel or ref_channel,
                message=(stored.get(core.PANEL_MESSAGE_KEY) or "").strip()[:1000],
                posted_channel_id=ref_channel if posted else None,
                posted_message_id=ref_message if posted else None,
                # Cleared channel, message still up: the bot takes it down.
                deleted_at=None if wanted else datetime.utcnow()))
            added += 1 if wanted else 0
    for r in rows:
        session.delete(r)
    if rows:
        session.commit()
    return added


async def _reconcile_card(bot, session, card, loc: str) -> None:
    """Bring one card's message in line with its row. DB reads only when
    nothing changed."""
    posted = bool(card.posted_channel_id and card.posted_message_id)
    if card.deleted_at is not None:
        if posted:
            await _delete_message(bot, card.posted_channel_id, card.posted_message_id)
        _refused.pop(card.id, None)
        session.delete(card)
        session.commit()
        return
    variant = core.card_variant(card.title, card.message, card.button_label, card.color, loc)
    if posted and card.posted_channel_id == card.channel_id:
        if card.posted_variant == variant:
            return
    attempt = (card.channel_id, variant)
    tried, retry_at = _refused.get(card.id, (None, 0))
    if tried == attempt and time.monotonic() < retry_at:
        return
    _refused[card.id] = (attempt, time.monotonic() + RETRY_SECONDS)
    if posted and card.posted_channel_id == card.channel_id:
        result = await _edit_card(bot, card, loc)
        if result == "ok":
            _refused.pop(card.id, None)
            card.posted_variant = variant
            session.commit()
        if result != "gone":
            return
    elif posted:
        await _delete_message(bot, card.posted_channel_id, card.posted_message_id)
    channel_id = card.channel_id
    message = await _post_card(bot, card, loc)
    if message is None:
        return
    _refused.pop(card.id, None)
    card.posted_channel_id = channel_id
    card.posted_message_id = str(message.id)
    card.posted_variant = variant
    session.commit()


async def reconcile_all(bot, session_factory) -> None:
    """Keep every clan's Submit cards in step with their rows: post, move,
    edit, remove."""
    from db.models import GroupSubmitCard

    session = session_factory()
    try:
        import_settings(session)
        locales: dict = {}
        # Ids first: a commit expires every loaded row, and an admin may edit
        # or remove a card while an earlier one is being posted.
        for (card_id,) in session.query(GroupSubmitCard.id).order_by(GroupSubmitCard.id).all():
            try:
                card = session.get(GroupSubmitCard, card_id)
                if card is None:
                    continue
                if card.group_id not in locales:
                    locales[card.group_id] = group_locale(session, card.group_id)
                await _reconcile_card(bot, session, card, locales[card.group_id])
            except Exception:
                session.rollback()
                log.exception("[SubmitPanel] reconcile failed for card %s", card_id)
    finally:
        session.close()


# ── the modal parser patch ───────────────────────────────────────────────────

def _patch_modal_context() -> None:
    """Make interactions.py's ModalContext tolerate Label-wrapped components.

    Only Label-shaped payloads are rewritten, so every existing modal
    (entry_modifier, onboarding) parses exactly as before.
    """
    try:
        from interactions.models.internal.context import ModalContext
    except Exception:
        return
    if getattr(ModalContext, "_dt_label_patch", False):
        return
    original = ModalContext.from_dict.__func__

    def from_dict(cls, client, payload):
        # Flatten up front rather than retrying after a failure: the first
        # attempt pops ``member["user"]`` from the payload, so a retry on the
        # same dict always died with KeyError 'user' (ticket #489).
        data = payload.get("data") or {}
        if core.has_label_components(data.get("components")):
            data = {**data, "components": core.flatten_modal_components(data.get("components"))}
            payload = {**payload, "data": data}
        return original(cls, client, payload)

    ModalContext.from_dict = classmethod(from_dict)
    ModalContext._dt_label_patch = True


# ── the flow ─────────────────────────────────────────────────────────────────

def _embed(title: str, description: str, color: int) -> dict:
    return {"title": title, "description": description[:4000], "color": color}


async def _fetch_attachment(attachment: dict, loc: str = "en"):
    """``(filename, bytes, content_type)`` for an uploaded screenshot, or a
    string explaining why it can't be used."""
    from data.submissions.manual_proof import PROOF_CONTENT_TYPES, PROOF_MAX_BYTES

    content_type = str(attachment.get("content_type") or "").split(";")[0].strip().lower()
    if content_type not in PROOF_CONTENT_TYPES:
        return tr("The screenshot must be a PNG, JPEG, WebP or GIF image.", loc)
    if int(attachment.get("size") or 0) > PROOF_MAX_BYTES:
        return tr("Screenshots are capped at 10 MB.", loc)
    url = attachment.get("url") or attachment.get("proxy_url")
    if not url:
        return tr("Couldn't read the screenshot from Discord.", loc)
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
    except Exception:
        return tr("Couldn't download the screenshot from Discord.", loc)
    return (attachment.get("filename") or "proof.png", resp.content, content_type)


class SubmitPanel(Extension):
    def __init__(self, bot):
        self.bot = bot
        _patch_modal_context()

    @listen(Component)
    async def on_submit_component(self, event: Component):
        ctx = event.ctx
        custom_id = getattr(ctx, "custom_id", "") or ""
        try:
            if custom_id == core.SUBMIT_BUTTON_ID:
                await self._open(ctx)
            elif custom_id == core.TYPE_SELECT_ID:
                await self._open_modal(ctx)
            elif custom_id.startswith(core.PET_PICK_PREFIX):
                await self._pet_picked(ctx, custom_id)
        except Exception:
            log.exception("[SubmitPanel] component failed: %s", custom_id)
            try:
                await ctx.send(tr("Something went wrong. Please try again.", ctx_locale(ctx)),
                               ephemeral=True)
            except Exception:
                pass

    async def _open(self, ctx):
        from commands.submissions import claimed_players
        from db.models import session

        loc = ctx_locale(ctx)
        session.expire_all()
        players, err = claimed_players(ctx.author.id, loc)
        if err:
            await ctx.send(f"{err}\n\n{tr(_LINK_HINT, loc)}", ephemeral=True)
            return
        menu = StringSelectMenu(
            *[StringSelectOption(label=tr(label, loc), value=key, description=tr(desc, loc))
              for key, label, desc in core.TYPE_CHOICES],
            custom_id=core.TYPE_SELECT_ID,
            placeholder=tr("What are you submitting?", loc),
        )
        await ctx.send(tr("What are you submitting?", loc), components=[ActionRow(menu)],
                       ephemeral=True)

    async def _open_modal(self, ctx):
        """Answer the type pick with the modal. Must be the initial response."""
        global _upload_supported
        from commands.submissions import claimed_players
        from db.models import session

        loc = ctx_locale(ctx)
        values = list(getattr(ctx, "values", None) or [])
        sub_type = values[0] if values else None
        if sub_type not in core.TYPE_LABELS:
            await ctx.send(tr("Pick what you are submitting.", loc), ephemeral=True)
            return
        session.expire_all()
        players, err = claimed_players(ctx.author.id, loc)
        if err:
            await ctx.send(f"{err}\n\n{tr(_LINK_HINT, loc)}", ephemeral=True)
            return
        accounts = [p.player_name for p in players]
        attempts = [True, False] if _upload_supported else [False]
        for with_upload in attempts:
            try:
                await self.bot.http.post_initial_response(
                    {"type": _CALLBACK_MODAL,
                     "data": core.build_modal(sub_type, accounts, with_upload=with_upload,
                                             loc=loc)},
                    ctx.id, ctx.token)
                ctx.responded = True
                return
            except Exception:
                if with_upload:
                    # Discord refused the File Upload component: remember and
                    # offer the plain modal (screenshot via /submit proof).
                    _upload_supported = False
                    log.warning("[SubmitPanel] modal with file upload refused; "
                                "falling back to the plain modal", exc_info=True)
                    continue
                raise

    @listen("raw_interaction_create")
    async def on_raw_modal(self, event: RawGatewayEvent) -> None:
        data = event.data or {}
        if data.get("type") != _INTERACTION_MODAL_SUBMIT:
            return
        sub_type = core.modal_type((data.get("data") or {}).get("custom_id"))
        if sub_type is None:
            return
        try:
            await self._modal_submit(data, sub_type)
        except Exception:
            log.exception("[SubmitPanel] modal submit failed")

    async def _modal_submit(self, data: dict, sub_type: str) -> None:
        interaction_id, token = data.get("id"), data.get("token")
        if not interaction_id or not token:
            return
        await self.bot.http.post_initial_response(
            {"type": _CALLBACK_DEFERRED_MESSAGE, "data": {"flags": _FLAG_EPHEMERAL}},
            interaction_id, token)

        async def reply(title, text, color, components=None):
            try:
                await self.bot.http.edit_interaction_message(
                    {"embeds": [_embed(title, text, color)], "components": components or []},
                    self.bot.app.id, token)
            except Exception:
                log.exception("[SubmitPanel] couldn't edit the deferred reply")

        discord_id = core.interaction_user_id(data)
        if not discord_id:
            log.warning("[SubmitPanel] modal submit %s carried no user id", interaction_id)
            loc = _raw_locale(data, None)
            await reply(tr("Couldn't submit that", loc),
                        tr("Something went wrong. Please try again.", loc), _COLOR_ERROR)
            return
        loc = _raw_locale(data, discord_id)
        try:
            result = await self._process(sub_type, data.get("data") or {}, discord_id, loc)
        except Exception:
            log.exception("[SubmitPanel] modal submit failed")
            result = (tr("Couldn't submit that", loc),
                      tr("Something went wrong. Please try again.", loc), _COLOR_ERROR)
        await reply(*result)

    async def _pet_picked(self, ctx, custom_id: str) -> None:
        """A "which pet did you mean?" button: finish the waiting submission
        with the chosen pet, in place of the question."""
        from interactions import Embed

        loc = ctx_locale(ctx)
        parsed = core.parse_pet_pick(custom_id)
        pending = _PENDING_PET_PICKS.get(parsed[0]) if parsed else None
        if pending is None or pending[0] < time.monotonic():
            await ctx.edit_origin(
                embeds=[Embed(title=tr("That expired", loc),
                              description=tr("Tap Submit again to send your pet.", loc),
                              color=_COLOR_ERROR)],
                components=[])
            return
        token, index = parsed
        _expires, discord_id, sub_type, values, attachments, candidates = pending
        if str(ctx.author.id) != discord_id or index >= len(candidates):
            await ctx.send(tr("That button isn't for you.", loc), ephemeral=True)
            return
        # One submission per question, however many times it's tapped.
        _PENDING_PET_PICKS.pop(token, None)
        await ctx.defer(edit_origin=True)
        values = {**values, "item": candidates[index]}
        try:
            result = await self._process_values(sub_type, values, attachments, discord_id,
                                                pet_confirmed=True, loc=loc)
        except Exception:
            log.exception("[SubmitPanel] pet pick submit failed")
            result = (tr("Couldn't submit that", loc),
                      tr("Something went wrong. Please try again.", loc), _COLOR_ERROR)
        title, text, color = result[:3]
        await ctx.edit_origin(embeds=[Embed(title=title, description=text[:4000], color=color)],
                              components=[])

    async def _process(self, sub_type: str, modal_data: dict, discord_id, loc: str = "en"):
        values, attachments = core.parse_modal_submit(modal_data)
        return await self._process_values(sub_type, values, attachments, discord_id, loc=loc)

    async def _process_values(self, sub_type: str, values: dict, attachments: list,
                              discord_id, *, pet_confirmed: bool = False,
                              confirmed: frozenset = frozenset(), loc: str = "en"):
        """``(title, text, color[, components])`` for the member's reply.

        ``confirmed`` are the name fields the member already answered a "did
        you mean?" question about (``commands.submissions.on_name_pick`` re-runs
        this with the answer), so they are not asked again.
        """
        from commands.submissions import (
            claimed_players,
            forward_to_intake,
            policy_notices,
            rate_limited,
            resolve_pet_field,
            resolve_typed_names,
            stash_name_pick,
        )
        from data.submissions.manual_discord import (
            build_manual_payload,
            parse_kill_time_ms,
            summarize_submission,
        )
        from data.submissions.manual_names import (
            correction_lines,
            pick_components,
            question_text,
        )
        from db.models import session
        from utils.format import pick_player_by_rsn

        failed = tr("Couldn't submit that", loc)
        session.expire_all()
        players, err = claimed_players(discord_id, loc)
        if err:
            return failed, f"{err}\n\n{tr(_LINK_HINT, loc)}", _COLOR_ERROR
        account = (values.get(core.ACCOUNT_FIELD) or "").strip()
        if account:
            player = pick_player_by_rsn(players, account)
            if player is None:
                return (failed, tr("`{account}` isn't one of your claimed accounts.", loc,
                                   account=account), _COLOR_ERROR)
        elif len(players) == 1:
            player = players[0]
        else:
            return failed, tr("Pick which of your accounts this is for.", loc), _COLOR_ERROR
        if rate_limited(player.user_id):
            return (failed, tr("You're submitting too fast. Wait a minute and try again.", loc),
                    _COLOR_ERROR)
        try:
            fields = core.payload_fields(sub_type, values, parse_kill_time_ms, loc)
            if sub_type == "pet" and fields.get("item_name") and not pet_confirmed:
                pet_name, pet_err, candidates = resolve_pet_field(
                    fields["item_name"], fields.get("npc_name"), loc)
                if pet_err:
                    if 0 < len(candidates) <= core.PET_PICK_MAX:
                        token = _stash_pet_pick(discord_id, sub_type, values,
                                                attachments, candidates)
                        return (tr("Which pet?", loc),
                                tr("{error} Pick it below.", loc, error=pet_err), _COLOR_QUESTION,
                                core.pet_pick_components(token, candidates))
                    return failed, pet_err, _COLOR_ERROR
                fields["item_name"] = pet_name
            fields, corrections, question = resolve_typed_names(
                sub_type, fields, confirmed, surface="panel")
            if question:
                field = question["field"]

                async def finish(_ctx, chosen):
                    from interactions import Embed

                    again = dict(values)
                    if chosen is not None:
                        again[_VALUE_KEYS[field]] = chosen
                    result = await self._process_values(
                        sub_type, again, attachments, discord_id,
                        pet_confirmed=pet_confirmed, confirmed=confirmed | {field}, loc=loc)
                    title, text, color = result[:3]
                    components = result[3] if len(result) > 3 else []
                    return (Embed(title=title, description=text[:4000], color=color),
                            components, None)

                token = stash_name_pick(discord_id, "panel", field, question["raw"],
                                        question["candidates"], finish)
                return (tr("Did you mean…?", loc), question_text(question, loc), _COLOR_QUESTION,
                        pick_components(token, question["candidates"], loc=loc))
            payload = build_manual_payload(sub_type, player.player_name, **fields, loc=loc)
        except ValueError as e:
            return failed, str(e), _COLOR_ERROR

        image = None
        if attachments:
            fetched = await _fetch_attachment(attachments[0], loc)
            if isinstance(fetched, str):
                return failed, fetched, _COLOR_ERROR
            image = fetched

        notices = policy_notices(player, loc)
        ok, result = await forward_to_intake(payload, image, loc)
        if not ok:
            return tr("Submission not accepted", loc), result, _COLOR_ERROR

        summary = summarize_submission(sub_type, payload, loc)
        lines = [tr("{summary} for `{player}`.", loc, summary=summary, player=player.player_name)]
        lines.extend(correction_lines(corrections, loc))
        message = (result.get("message") or "").strip()
        if message:
            lines.append(message)
        notice = (result.get("notice") or "").strip()
        if notice:
            lines.append(f"⚠️ {notice}")
        if image is None:
            lines.append(tr("-# No screenshot attached. If staff ask for one, add it "
                            "with `/submit proof`.", loc))
        if notices:
            lines += ["", tr("**Heads up about your groups:**", loc), *notices]
        return tr(_SUBMITTED_TITLES[sub_type], loc), "\n".join(lines), _COLOR_SUCCESS


def setup(bot) -> None:
    SubmitPanel(bot)
