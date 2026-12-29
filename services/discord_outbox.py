"""Discord outbox: Web API enqueues, the Discord bot drains (Tasks 09 + 12).

The Web API must never open a Discord connection (§10.2). It writes rows to the
``discord_outbox`` table via :func:`enqueue`; the bot calls :func:`drain_once`
on an interval to send them and (for announcements) write back the resulting
``discord_message_id`` onto the announcement row.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Optional

from db.models import DiscordOutbox, Announcement

_ROLE_MENTION_RE = re.compile(r"<@&(\d+)>")
_USER_MENTION_RE = re.compile(r"<@!?(\d+)>")

# How long a claimed ('sending') row may sit before a later drain assumes the
# claimer died and takes it back. Comfortably longer than any single send,
# so a slow send is never stolen out from under the drain that owns it.
RECLAIM_AFTER_MINUTES = 15


def _allowed_mentions_for(content: str):
    """AllowedMentions covering exactly the mentions present in ``content``.

    Explicit rather than Discord's parse-everything default: only the pings
    the author selected (role/user tokens, @everyone/@here) may fire, and
    nothing an embed or later content tweak sneaks in.
    """
    try:
        from interactions import AllowedMentions
    except Exception:
        return None
    role_ids = _ROLE_MENTION_RE.findall(content)
    user_ids = [u for u in _USER_MENTION_RE.findall(content) if u not in role_ids]
    everyone = "@everyone" in content or "@here" in content
    if not role_ids and not user_ids and not everyone:
        return None
    kwargs = {}
    if role_ids:
        kwargs["roles"] = role_ids
    if user_ids:
        kwargs["users"] = user_ids
    if everyone:
        kwargs["parse"] = ["everyone"]
    return AllowedMentions(**kwargs)


def enqueue(
    session,
    *,
    channel_id: str,
    content: Optional[str] = None,
    embed: Optional[dict] = None,
    kind: str = "message",
    ref_type: Optional[str] = None,
    ref_id: Optional[int] = None,
    discord_message_id: Optional[str] = None,
    actor_user_id: Optional[int] = None,
    components: Optional[list] = None,
    commit: bool = True,
) -> DiscordOutbox:
    """Insert a pending outbox row. Caller supplies the session.

    ``discord_message_id`` is normally a write-back field (set by the drain
    once a message is sent); pass it up front for kinds that *target* an
    existing message, such as ``delete_message``.

    ``kind='dm'`` sends a direct message; ``channel_id`` then holds the
    recipient's Discord **user** id and the drain opens the DM channel itself.

    ``kind='rsn_nickname'`` / ``'nickname_backfill'`` / ``'nickname_refresh'`` are not messages: the
    drain hands them to ``services/auto_nickname``, which renames members in
    the background.

    ``kind='news_post'`` sends like a plain message and then publishes it, so
    an Announcement channel's followers receive it (``services/leader_updates``).

    ``components`` is a list of ``{"label", "url"}`` link buttons (web96a),
    plus ``{"label", "custom_id", "style"}`` action buttons whose custom_id
    carries an allowlisted prefix — see :func:`_build_components`.
    """
    row = DiscordOutbox(
        kind=kind,
        channel_id=str(channel_id),
        content=content,
        embed_json=json.dumps(embed) if embed else None,
        components_json=json.dumps(components) if components else None,
        ref_type=ref_type,
        ref_id=ref_id,
        discord_message_id=discord_message_id,
        actor_user_id=actor_user_id,
        status="pending",
    )
    session.add(row)
    if commit:
        session.commit()
    return row


# Discord allows 5 buttons per action row; we never need more than a couple.
_MAX_COMPONENT_BUTTONS = 5


#: custom_id prefixes an outbox row may put on an ACTION button, each owned by
#: a bot extension that handles the click. Anything else is dropped, so a
#: queued row can never mint a button nothing answers.
#:   dtrv: — review buttons (services/review_buttons_discord.py, suggestion #198)
#:   dtfb: — feedback publish buttons (services/feedback_buttons_discord.py, web155a)
ACTION_BUTTON_PREFIXES = ("dtrv:", "dtfb:")

_ACTION_STYLES = {"primary": "BLURPLE", "secondary": "GREY",
                  "success": "GREEN", "danger": "RED"}


def _build_components(raw: Optional[str]):
    """Turn ``components_json`` into an ActionRow of buttons, or None.

    **Link buttons by default.** A URL button produces no interaction event,
    so the outbox stays a fire-and-forget queue and needs no state table.
    The one exception is an action button whose ``custom_id`` starts with an
    :data:`ACTION_BUTTON_PREFIXES` entry: the extension owning that prefix
    answers the click and re-checks everything itself, so the outbox still
    only carries a label and an id.
    """
    if not raw:
        return None
    try:
        entries = json.loads(raw)
    except Exception:
        return None
    if not isinstance(entries, list) or not entries:
        return None

    try:
        from interactions import ActionRow, Button, ButtonStyle
    except Exception:
        return None

    buttons = []
    for entry in entries[:_MAX_COMPONENT_BUTTONS]:
        if not isinstance(entry, dict):
            continue
        custom_id = entry.get("custom_id")
        label = entry.get("label")
        if custom_id is not None:
            if (isinstance(custom_id, str) and len(custom_id) <= 100
                    and custom_id.startswith(ACTION_BUTTON_PREFIXES)):
                style = getattr(ButtonStyle,
                                _ACTION_STYLES.get(str(entry.get("style") or ""), "GREY"))
                buttons.append(Button(style=style, label=str(label or "OK")[:80],
                                      custom_id=custom_id))
            continue
        url = entry.get("url")
        # Discord rejects a link button without an http(s) URL; drop rather
        # than let one malformed entry fail the whole send.
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            continue
        buttons.append(
            Button(style=ButtonStyle.LINK, label=str(label or "Open")[:80], url=url)
        )
    if not buttons:
        return None
    return [ActionRow(*buttons)]


async def _create_forum_post(bot, session, row):
    """Send a ``kind='forum_post'`` outbox row: create a post (thread +
    starter message) in the target forum channel. For suggestion rows the
    thread name comes from the referenced ``suggestions`` row, whose
    ``discord_thread_id``/``status`` are written back on success."""
    from db.models import Suggestion
    from services.suggestion_naming import thread_name

    suggestion = None
    if row.ref_type == "suggestion" and row.ref_id:
        suggestion = session.query(Suggestion).filter(Suggestion.id == row.ref_id).first()

    channel = await bot.fetch_channel(int(row.channel_id))
    if channel is None:
        raise RuntimeError(f"channel {row.channel_id} not found")
    if not hasattr(channel, "create_post"):
        raise RuntimeError(f"channel {row.channel_id} is not a forum channel")

    name = (suggestion.title if suggestion else None) or "New submission"
    if suggestion is not None:
        name = thread_name(suggestion.type, suggestion.id, name)
    content = (row.content or "")[:2000]

    kwargs = {}
    allowed = _allowed_mentions_for(content)
    if allowed is not None:
        kwargs["allowed_mentions"] = allowed
    # Apply a matching tag when the forum defines one (e.g. "Suggestion").
    if suggestion is not None:
        try:
            tag = channel.get_tag(suggestion.type, case_insensitive=True)
            if tag is not None:
                kwargs["applied_tags"] = [tag]
        except Exception:
            pass

    post = await channel.create_post(name[:100], content, **kwargs)
    thread_id = str(getattr(post, "id", "") or "")
    row.discord_message_id = thread_id
    if suggestion is not None and thread_id:
        suggestion.discord_thread_id = thread_id
        suggestion.status = "posted"


def _mark_ref_failed(session, row) -> None:
    """Propagate a send failure onto the referenced suggestion row so the
    website can surface it instead of showing 'pending' forever."""
    if row.kind != "forum_post" or row.ref_type != "suggestion" or not row.ref_id:
        return
    try:
        from db.models import Suggestion

        suggestion = session.query(Suggestion).filter(Suggestion.id == row.ref_id).first()
        if suggestion is not None:
            suggestion.status = "failed"
    except Exception:
        pass


async def _delete_message(bot, session, row, own_only: bool = False):
    """Send a ``kind='delete_message'`` outbox row: remove a message the bot
    posted earlier. Used when a manual-submission approval is undone and its
    announcement has to come back down (services/drop_moderation.py).

    ``channel_id`` + ``discord_message_id`` name the target; the row's ref (if
    any) is only there for tracing. A message that is already gone counts as
    success — the desired end state is "not in the channel", and an admin who
    deleted it by hand should not leave the row retrying forever.
    """
    if not row.discord_message_id:
        _resolve_announcement_message(session, row)
    if not row.discord_message_id:
        if row.ref_type == "announcement":
            # The post it would remove never went out: nothing to do.
            row.error = "no Discord message to delete"
            return
        raise RuntimeError("delete_message row has no discord_message_id")
    channel = await bot.fetch_channel(int(row.channel_id))
    if channel is None:
        raise RuntimeError(f"channel {row.channel_id} not found")
    try:
        message = await channel.fetch_message(int(row.discord_message_id))
        if message is not None and own_only and int(message.author.id) != int(bot.user.id):
            # ``delete_own_message``: the id came from a settings field an
            # admin could once type into, so it may name anyone's message.
            # With Manage Messages the bot could delete it; it must not.
            print(f"[discord_outbox] message {row.discord_message_id} is not the bot's; left alone")
            return
        if message is not None:
            await message.delete()
    except Exception as e:  # noqa: BLE001 — already-deleted / unfetchable is fine
        print(f"[discord_outbox] message {row.discord_message_id} not deleted "
              f"(treating as gone): {e}")


def _resolve_announcement_message(session, row) -> None:
    """Fill a follow-up row's target from its announcement. Queued while the
    post itself was still sending, it had no message id yet; the send's
    write-back (an earlier row, same drain or a previous one) has it now."""
    if row.ref_type != "announcement" or not row.ref_id:
        return
    ann = session.query(Announcement).filter(Announcement.id == row.ref_id).first()
    if ann is not None and ann.discord_message_id:
        row.discord_message_id = str(ann.discord_message_id)
        if ann.discord_channel_id:
            row.channel_id = str(ann.discord_channel_id)


async def _edit_announcement(bot, session, row):
    """Send a ``kind='edit_announcement'`` row: apply ``embed_json`` (a patch:
    title / description / image; ``null`` removes a field) to the posted
    message's embed. Everything else on the embed stays as posted, so the
    colour, footer and thumbnail chosen at publish time survive an edit. A
    message that is gone (deleted by hand) counts as done."""
    from services.announcement_discord import apply_patch

    if not row.discord_message_id:
        _resolve_announcement_message(session, row)
    if not row.discord_message_id:
        row.error = "no Discord message to edit"
        return
    channel = await bot.fetch_channel(int(row.channel_id))
    if channel is None:
        raise RuntimeError(f"channel {row.channel_id} not found")
    try:
        message = await channel.fetch_message(int(row.discord_message_id))
    except Exception as e:  # noqa: BLE001
        row.error = f"message gone: {str(e)[:200]}"
        return
    if message is None:
        row.error = "message gone"
        return
    from interactions import Embed

    current = message.embeds[0].to_dict() if getattr(message, "embeds", None) else {}
    patch = json.loads(row.embed_json or "{}")
    await message.edit(embeds=[Embed.from_dict(apply_patch(current, patch))])


def _message_kwargs(row) -> dict:
    """Shared content/embed/component payload for the plain-send kinds."""
    kwargs = {}
    if row.content:
        kwargs["content"] = row.content[:2000]
        allowed = _allowed_mentions_for(kwargs["content"])
        if allowed is not None:
            kwargs["allowed_mentions"] = allowed
    if row.embed_json:
        try:
            from interactions import Embed

            data = json.loads(row.embed_json)
            kwargs["embeds"] = [Embed.from_dict(data)]
        except Exception:
            pass
    components = _build_components(getattr(row, "components_json", None))
    if components:
        kwargs["components"] = components
    return kwargs


def _post_dm_bounced(session, chat_message_id: int) -> None:
    """System entry on a staff_dm thread whose relay DM bounced. Best-effort;
    committed by the drain's per-row finally."""
    try:
        from db.models import ChatMessage, ChatThread
        from services.chat import post_system

        origin = (
            session.query(ChatMessage)
            .filter(ChatMessage.id == int(chat_message_id))
            .first()
        )
        if origin is None:
            return
        thread = (
            session.query(ChatThread)
            .filter(ChatThread.id == origin.thread_id)
            .first()
        )
        if thread is None or thread.kind != "staff_dm":
            return
        # Attributed to whoever wrote the message that bounced. An authorless
        # entry would badge them for the consequence of their own send —
        # unread_counts excludes your own rows but counts authorless ones —
        # while the recipient, who is the person that needs to learn their
        # DMs are shut, still gets the badge either way.
        post_system(
            session,
            thread=thread,
            code="dm_bounced",
            actor_user_id=origin.author_user_id,
            commit=False,
            publish=False,
        )
    except Exception as e:  # noqa: BLE001
        print(f"[discord_outbox] dm_bounced note failed for message {chat_message_id}: {e}")


class DMClosed(Exception):
    """The recipient does not accept DMs from us (or no longer exists).

    Not a failure to retry: the row is marked ``sent`` with the reason
    recorded, exactly as ``services/recap_delivery.py`` treats a bounced recap.
    Retrying forever would produce the same bounce every drain, and the
    website's own inbox is already the fallback for these notices.
    """


async def _send_dm(bot, session, row):
    """Send a ``kind='dm'`` row. ``channel_id`` holds a Discord USER id."""
    try:
        user = await bot.fetch_user(int(row.channel_id))
    except Exception as e:  # noqa: BLE001 — unknown/deleted account
        raise DMClosed(str(e)) from e
    if user is None:
        raise DMClosed(f"user {row.channel_id} not found")

    kwargs = _message_kwargs(row)
    if not kwargs:
        raise RuntimeError("dm row has no content, embed or components")
    try:
        message = await user.send(**kwargs)
    except Exception as e:  # noqa: BLE001
        # Closed DMs surface as Forbidden; treat any send refusal as closed
        # rather than guessing at the library's exception taxonomy.
        raise DMClosed(str(e)) from e
    return message


async def drain_once(bot, session_factory, limit: int = 20) -> int:
    """Send up to ``limit`` pending outbox rows via ``bot``. Returns the number
    processed. Safe to call repeatedly; failures mark the row 'failed'.

    ``session_factory`` is a callable returning a fresh Session (e.g. ``Session``).
    """
    sent = 0
    session = session_factory()
    try:
        # Reclaim rows a previous drain claimed and never resolved (a crash
        # between the claim and the outcome). Bounded by age so it can never
        # steal a row the running drain is mid-send on.
        stale = datetime.now() - timedelta(minutes=RECLAIM_AFTER_MINUTES)
        reclaimed = (
            session.query(DiscordOutbox)
            .filter(DiscordOutbox.status == "sending",
                    DiscordOutbox.created_at < stale)
            .update({"status": "pending"}, synchronize_session=False)
        )
        if reclaimed:
            session.commit()
            print(f"[discord_outbox] reclaimed {reclaimed} stranded row(s)")

        rows = (
            session.query(DiscordOutbox)
            .filter(DiscordOutbox.status == "pending")
            .order_by(DiscordOutbox.created_at.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
            .all()
        )
        # Claim the batch before anything is sent. Previously the whole batch's
        # statuses lived in memory until a single commit at the end, so a crash
        # (or a failure in that commit) re-posted every message that had already
        # gone out, and two overlapping drains could both pick up the same rows.
        for row in rows:
            row.status = "sending"
        session.commit()

        for row in rows:
            try:
                if row.kind == "forum_post":
                    await _create_forum_post(bot, session, row)
                    row.status = "sent"
                    row.processed_at = datetime.now()
                    sent += 1
                    continue

                if row.kind == "edit_announcement":
                    await _edit_announcement(bot, session, row)
                    row.status = "sent"
                    row.processed_at = datetime.now()
                    sent += 1
                    continue

                if row.kind in ("delete_message", "delete_own_message"):
                    await _delete_message(bot, session, row, own_only=row.kind == "delete_own_message")
                    row.status = "sent"
                    row.processed_at = datetime.now()
                    sent += 1
                    continue

                if row.kind == "recap_refresh":
                    # A clan admin changed their recap's design after it was
                    # posted (web154a): re-render the card and edit the post.
                    # embed_json carries {"group_id", "period"}.
                    from services.recap_delivery import refresh_posted_card

                    ask = json.loads(row.embed_json or "{}")
                    result = await refresh_posted_card(int(ask["group_id"]), str(ask["period"]))
                    row.status = "sent"
                    if result.get("status") != "updated":
                        row.error = str(result)[:500]
                    row.processed_at = datetime.now()
                    sent += 1
                    continue

                if row.kind in ("rsn_nickname", "nickname_backfill", "nickname_refresh"):
                    # Only starts the job: a backfill can run for minutes and
                    # must not hold up the rest of the queue.
                    from services.auto_nickname import handle_outbox_row

                    handle_outbox_row(bot, row)
                    row.status = "sent"
                    row.processed_at = datetime.now()
                    sent += 1
                    continue

                if row.kind == "dm":
                    try:
                        await _send_dm(bot, session, row)
                    except DMClosed as e:
                        # Delivered as far as we're concerned — see DMClosed.
                        row.status = "sent"
                        row.error = f"dm not delivered: {str(e)[:400]}"
                        # Staff-DM relays surface the bounce on the thread so
                        # staff know Discord isn't reaching this user and the
                        # site inbox is the only channel (web102a).
                        if row.ref_type == "chat_message" and row.ref_id:
                            _post_dm_bounced(session, row.ref_id)
                    else:
                        row.status = "sent"
                    row.processed_at = datetime.now()
                    sent += 1
                    continue

                channel = await bot.fetch_channel(int(row.channel_id))
                if channel is None:
                    raise RuntimeError(f"channel {row.channel_id} not found")

                kwargs = _message_kwargs(row)

                message = await channel.send(**kwargs) if kwargs else None
                row.status = "sent"
                row.processed_at = datetime.now()
                if message is not None and row.kind == "news_post":
                    # Announcement channel: publishing is what sends it on to
                    # the servers that follow the channel. The post itself is
                    # already out, so a failed publish is noted, not retried.
                    try:
                        await message.publish()
                    except Exception as e:  # noqa: BLE001
                        row.error = f"posted but not published: {str(e)[:400]}"
                if message is not None:
                    row.discord_message_id = str(getattr(message, "id", "") or "")
                    # Write the message id back onto the announcement for sync.
                    if row.ref_type == "announcement" and row.ref_id:
                        ann = (
                            session.query(Announcement)
                            .filter(Announcement.id == row.ref_id)
                            .first()
                        )
                        if ann:
                            ann.discord_message_id = row.discord_message_id
                            ann.discord_channel_id = str(row.channel_id)
                    # Web forum replies: record the relayed message id so the
                    # Discord mirror can map edits back to this row.
                    elif row.ref_type == "suggestion_message" and row.ref_id:
                        from db.models import SuggestionMessage

                        sm = (
                            session.query(SuggestionMessage)
                            .filter(SuggestionMessage.id == row.ref_id)
                            .first()
                        )
                        if sm:
                            sm.discord_message_id = row.discord_message_id
                    # Clan leader feedback (web155a): the raw staff post, so
                    # the admin page can link to it.
                    elif row.ref_type == "feedback_response" and row.ref_id:
                        from db.models import FeedbackResponse

                        fr = (
                            session.query(FeedbackResponse)
                            .filter(FeedbackResponse.id == row.ref_id)
                            .first()
                        )
                        if fr:
                            fr.raw_message_id = row.discord_message_id
                    # Web ticket replies (web102a): traceability only — the
                    # mirror's relay-marker skip is what prevents echo, never
                    # this write-back.
                    elif row.ref_type == "ticket_message" and row.ref_id:
                        from db.models import TicketMessage

                        tm = (
                            session.query(TicketMessage)
                            .filter(TicketMessage.id == row.ref_id)
                            .first()
                        )
                        if tm:
                            tm.discord_message_id = row.discord_message_id
                sent += 1
            except Exception as e:  # noqa: BLE001
                row.status = "failed"
                row.error = str(e)[:500]
                row.processed_at = datetime.now()
                _mark_ref_failed(session, row)
            finally:
                # Per row, and in a finally so the forum-post branch's
                # `continue` can't skip it: this row's outcome must be durable
                # before the next send begins, or a later crash resurrects it
                # as pending and posts it twice.
                try:
                    session.commit()
                except Exception as commit_error:  # noqa: BLE001
                    session.rollback()
                    print(f"[discord_outbox] could not record row {row.id}: {commit_error}")
    except Exception as e:  # noqa: BLE001
        session.rollback()
        print(f"[discord_outbox] drain_once error: {e}")
    finally:
        session.close()
    return sent
