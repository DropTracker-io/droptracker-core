"""
Manual Submission Commands Module (/submit ...)

Discord-side manual submissions, mirroring the website's /submit form:

- /submit drop   — a drop you received (item + NPC, optional value/quantity)
- /submit clog   — a new collection log unlock
- /submit pb     — a new personal best kill time
- /submit ca     — a completed combat achievement task
- /submit pet    — a pet drop
- /submit proof  — attach a screenshot to a submission already awaiting review
- /submit event-task — proof for a manual (custom) event task, straight into
  that event's review queue (data/submissions/manual_event_task.py)

Proof stays OPTIONAL (plenty of submissions never touch an event), but the
``proof`` option is the first optional option on every subcommand, and a
proofless submission that the events engine actually parked for admin review
gets an ephemeral nudge plus a way to attach the screenshot afterwards —
see data/submissions/manual_proof.py.

Item / NPC / boss options autocomplete against the live catalog using the
same queries as the website's search (tracked entries first, duplicate
variants collapsed). The account option autocompletes the caller's claimed
RSNs and is only required when they have more than one.

Authorization matches web_api/routes/submissions.py: you can only submit for
players your Discord account has claimed. Payloads are forwarded to the
intake API's /manual-submit endpoint (X-DT-Manual-Key shared secret), so the
full backend pipeline — item/NPC validation, GE valuation, dedupe,
high-value verification, per-group manual-submission policies, notifications
and events — applies identically to Discord and web submissions.
"""

import asyncio
import os
import secrets
import time

import httpx
from interactions import (
    Attachment,
    AutocompleteContext,
    Embed,
    Extension,
    OptionType,
    SlashCommandChoice,
    SlashContext,
    listen,
    slash_command,
    slash_option,
)
from interactions.api.events import Component, MessageCreate
from sqlalchemy import text

from data.submissions.manual_discord import (
    CA_TIERS,
    MAX_SPLIT_SIZE,
    POLICY_NOTICE,
    POLICY_NOTICE_FALLBACK,
    build_manual_payload,
    parse_kill_time_ms,
    payload_to_form,
    resolve_pet_input,
    summarize_submission,
)
from data.submissions.manual_event_task import (
    NOTE_MAX,
    ClaimError as EventTaskClaimError,
)
from data.submissions.manual_event_task import eligible_tasks as eligible_event_tasks
from data.submissions.manual_event_task import file_claim as file_event_task_claim
from data.submissions.manual_event_task import filter_for_query as filter_event_tasks
from data.submissions.manual_event_task import match_typed as match_typed_event_task
from data.submissions.manual_event_task import parse_choice as parse_event_task_choice
from data.submissions.manual_names import (
    ITEM_ALIASES,
    NPC_NAME_ALIASES,
    PICK_AS_TYPED,
    PICK_CANCEL,
    NameCatalog,
    correction_lines,
    log_resolution,
    parse_pick,
    pick_components,
    question_text,
    resolve_fields,
    suggest_names,
)
from data.submissions.manual_proof import (
    PROOF_ATTACH_LOOKBACK_SECONDS,
    PROOF_CONTENT_TYPES,
    PROOF_MAX_BYTES,
    PROOF_POLL_DELAYS,
    PROOF_PROMPT_LOOKBACK_SECONDS,
    attach_proof_url,
    attached_summary_text,
    clear_awaiting_proof,
    events_active,
    latest_batch,
    load_awaiting_proof,
    pending_proof_rows,
    proof_attachment_error,
    proof_extension,
    proof_prompt_text,
    stash_awaiting_proof,
)
from db.models import Player, User, session
from utils.download import download_player_image
from utils.i18n import ctx_locale, ldesc, msg, tr, user_locale
from utils.format import get_command_id, pick_player_by_rsn
from utils.npc_names import npc_match_key
from utils.redis import redis_client
from utils.submission_messages import friendly_rejection

INTAKE_API_URL = os.getenv("INTAKE_API_URL", "http://127.0.0.1:31323")
MANUAL_SUBMIT_KEY_HEADER = "X-DT-Manual-Key"
INTAKE_TIMEOUT_SECONDS = 45.0

# Shares the website's per-user limit AND Redis key, so a user can't double
# their throughput by alternating surfaces (web_api/routes/submissions.py).
_RATE_LIMIT_PER_MIN = int(os.getenv("WEB_MANUAL_SUBMIT_PER_MIN", "20"))

_COLOR_SUCCESS = 0x2ECC71
_COLOR_REJECTED = 0xE67E22
_COLOR_ERROR = 0xE74C3C
_COLOR_PROOF_PROMPT = 0x3498DB
_COLOR_QUESTION = 0x3498DB

_SUBMITTED_TITLES = {
    "drop": msg("Drop submitted"),
    "clog": msg("Collection log submitted"),
    "pb": msg("Personal best submitted"),
    "ca": msg("Combat achievement submitted"),
    "pet": msg("Pet submitted"),
}

# Same catalog queries as the website search (web_api/routes/search.py):
# rank ids that have actually been received (hourly-totals presence) first so
# the real item/NPC outranks cosmetic/duplicate catalog variants, then
# collapse duplicates. Autocomplete shows at most 25 choices.
_ITEM_AC_SQL = text(
    "SELECT i.item_name, "
    "       EXISTS(SELECT 1 FROM player_item_hourly_totals t "
    "              WHERE t.item_id = i.item_id) AS tracked "
    "FROM items i WHERE i.item_name LIKE :pat AND i.noted = 0 "
    "ORDER BY tracked DESC, i.item_name ASC, i.item_id ASC LIMIT 100"
)
_NPC_AC_SQL = text(
    "SELECT n.npc_name, "
    "       EXISTS(SELECT 1 FROM player_npc_hourly_totals t "
    "              WHERE t.npc_id = n.npc_id) AS tracked "
    "FROM npc_list n WHERE n.npc_name LIKE :pat "
    "ORDER BY tracked DESC, n.npc_name ASC, n.npc_id ASC LIMIT 100"
)


# Pets the plugin has recorded at least a few times: catches pets the
# hand-kept catalogue (utils/osrs_pets) hasn't caught up with yet, while a
# one-off junk name stays out.
_RECORDED_PETS_SQL = text(
    "SELECT pet_name FROM player_pets GROUP BY pet_name HAVING COUNT(*) >= 3"
)
_ITEM_EXACT_SQL = text("SELECT item_name FROM items WHERE item_name = :name LIMIT 1")
_RECORDED_PETS_TTL = 3600.0
_recorded_pets_cache: tuple[float, tuple[str, ...]] = (0.0, ())


def recorded_pet_names() -> tuple[str, ...]:
    global _recorded_pets_cache
    loaded_at, names = _recorded_pets_cache
    now = time.monotonic()
    if names and now - loaded_at < _RECORDED_PETS_TTL:
        return names
    try:
        rows = session.execute(_RECORDED_PETS_SQL).fetchall()
        names = tuple(r[0] for r in rows if r[0])
        _recorded_pets_cache = (now, names)
    except Exception:
        session.rollback()
    return names


def _exact_item_name(name: str):
    try:
        row = session.execute(_ITEM_EXACT_SQL, {"name": name}).first()
    except Exception:
        session.rollback()
        return None
    return row[0] if row else None


def resolve_pet_field(raw: str, source: str | None, loc: str = "en"):
    """``(pet_name, error, candidates)``: see manual_discord.resolve_pet_input."""
    return resolve_pet_input(raw, source, recorded=recorded_pet_names(),
                             exact_item=_exact_item_name, loc=loc)


# ── typed item / NPC names (data/submissions/manual_names.py) ───────────────

# The whole catalog with its "has real submissions" flag, for placing a typed
# name. ~0.8 s for items, so it is loaded once an hour and kept on failure.
_ITEM_CATALOG_SQL = text(
    "SELECT i.item_name, "
    "       EXISTS(SELECT 1 FROM player_item_hourly_totals t "
    "              WHERE t.item_id = i.item_id) AS tracked "
    "FROM items i WHERE i.noted = 0 AND i.item_name IS NOT NULL"
)
_NPC_CATALOG_SQL = text(
    "SELECT n.npc_name, "
    "       EXISTS(SELECT 1 FROM player_npc_hourly_totals t "
    "              WHERE t.npc_id = n.npc_id) AS tracked "
    "FROM npc_list n WHERE n.npc_name IS NOT NULL"
)
_CATALOG_TTL = 3600.0
_CATALOG_RETRY = 60.0
_catalogs: dict = {}  # kind -> (reload_after, NameCatalog | None)


def name_catalog(kind: str):
    """The cached :class:`NameCatalog` for ``"item"`` or ``"npc"``, or None when
    it has never loaded (typed names then go to the intake untouched)."""
    reload_after, catalog = _catalogs.get(kind, (0.0, None))
    now = time.monotonic()
    if now < reload_after:
        return catalog
    try:
        if kind == "item":
            rows = session.execute(_ITEM_CATALOG_SQL).fetchall()
            catalog = NameCatalog(rows, ITEM_ALIASES)
        else:
            rows = session.execute(_NPC_CATALOG_SQL).fetchall()
            catalog = NameCatalog(rows, NPC_NAME_ALIASES, npc_match_key)
        _catalogs[kind] = (now + _CATALOG_TTL, catalog)
    except Exception as e:
        print(f"[submit] {kind} name catalog load failed: {e}")
        try:
            session.rollback()
        except Exception:
            pass
        _catalogs[kind] = (now + _CATALOG_RETRY, catalog)
    return catalog


def resolve_typed_names(sub_type: str, fields: dict, confirmed=(), surface: str = "slash"):
    """``(fields, corrections, question)``: see manual_names.resolve_fields.
    Never raises; a failure leaves the names as typed."""
    try:
        needs_items = sub_type in ("drop", "clog") and "item_name" not in confirmed
        out, corrections, question = resolve_fields(
            sub_type, fields,
            items=name_catalog("item") if needs_items else None,
            npcs=name_catalog("npc"), confirmed=confirmed,
        )
    except Exception as e:
        print(f"[submit] typed-name resolution failed: {e}")
        return dict(fields), [], None
    conn = getattr(redis_client, "client", None)
    for field, typed, resolved in corrections:
        log_resolution(conn, surface=surface, kind=field, raw=typed,
                       outcome="auto", chosen=resolved)
    if question:
        log_resolution(conn, surface=surface, kind=question["field"], raw=question["raw"],
                       outcome="asked", candidates=question["candidates"])
    return out, corrections, question


# Submissions waiting on a "did you mean?" button, by token:
# ``(expires_at, discord_id, surface, field, raw, candidates, finish)``.
# ``finish(ctx, field, chosen, confirmed_field)`` re-runs the submission and
# returns ``(embed, components, followup)``. In memory on purpose: a restart
# only means the member submits again.
_PENDING_NAME_PICKS: dict = {}
_NAME_PICK_TTL = 600.0


def stash_name_pick(discord_id, surface: str, field: str, raw: str, candidates, finish) -> str:
    now = time.monotonic()
    for key in [k for k, v in _PENDING_NAME_PICKS.items() if v[0] < now]:
        _PENDING_NAME_PICKS.pop(key, None)
    token = secrets.token_urlsafe(8)
    _PENDING_NAME_PICKS[token] = (now + _NAME_PICK_TTL, str(discord_id), surface,
                                  field, raw, tuple(candidates), finish)
    return token


def _account_option(required: bool = False):
    return slash_option(
        name="account",
        description=ldesc("Which of your claimed accounts this is for (optional if you only have one)"),
        opt_type=OptionType.STRING,
        required=required,
        autocomplete=True,
        max_length=20,
    )


def _proof_option():
    """Optional everywhere, but declared directly under the last REQUIRED option
    of each subcommand: interactions.py builds the option list by inserting each
    decorator at index 0, so the top-to-bottom decorator order is what Discord's
    picker shows — and an optional option may not precede a required one."""
    return slash_option(
        name="proof",
        description=ldesc("Screenshot of it — needed if this counts towards an event (PNG/JPEG/WebP/GIF, 10 MB)"),
        opt_type=OptionType.ATTACHMENT,
        required=False,
    )


# Shared plumbing, module-level so the Submit button (services/submit_panel_discord.py,
# suggestion #198) goes through exactly the checks /submit does.

def claimed_players(discord_id, loc: str = "en"):
    """(players, error_message): every RSN this Discord account has claimed."""
    user = session.query(User).filter(User.discord_id == str(discord_id)).first()
    if user is None:
        return [], tr(
            "You don't have a DropTracker account yet. Claim your RuneScape "
            "account with `/claim-rsn` first, then try again.", loc
        )
    players = (
        session.query(Player)
        .filter(Player.user_id == user.user_id)
        .order_by(Player.player_name)
        .all()
    )
    if not players:
        return [], tr(
            "You haven't claimed any RuneScape accounts yet. Claim one with "
            "`/claim-rsn` first — manual submissions only count for accounts you own.", loc
        )
    return players, None


def rate_limited(user_id: int) -> bool:
    conn = getattr(redis_client, "client", None)
    if conn is None:
        return False
    try:
        key = f"web:ratelimit:manual:{user_id}"
        count = conn.incr(key)
        if count == 1:
            conn.expire(key, 60)
        return count > _RATE_LIMIT_PER_MIN
    except Exception:
        return False


def policy_notices(player, loc: str = "en") -> list[str]:
    """Per-group heads-up lines for groups that hold/exclude this player's
    manual submissions (same preflight the web submit page shows)."""
    try:
        from data.submissions.manual_policy import manual_moderation_for_player

        groups = player.groups or []
        gid_name = {g.group_id: g.group_name for g in groups}
        moderation = manual_moderation_for_player(session, player, list(gid_name))
        lines = [
            tr(POLICY_NOTICE.get(policy, POLICY_NOTICE_FALLBACK), loc,
               group=gid_name.get(gid) or tr("Group {id}", loc, id=gid))
            for gid, (_status, policy) in sorted(
                moderation.items(),
                key=lambda kv: (gid_name.get(kv[0]) or "").lower(),
            )
        ]
        return lines
    except Exception:
        # The heads-up is best-effort; never block a submission on it.
        return []


async def forward_to_intake(payload: dict, image: tuple | None, loc: str = "en"):
    """POST to the intake /manual-submit endpoint. Returns (ok, data|str)."""
    key = (os.getenv("MANUAL_SUBMIT_KEY") or "").strip()
    if not key:
        return False, tr("Manual submissions aren't configured on the server right now.", loc)
    headers = {MANUAL_SUBMIT_KEY_HEADER: key}
    url = f"{INTAKE_API_URL}/manual-submit"
    try:
        async with httpx.AsyncClient(timeout=INTAKE_TIMEOUT_SECONDS) as client:
            if image is not None:
                filename, content, content_type = image
                resp = await client.post(
                    url,
                    data=payload_to_form(payload),
                    files={"image_file": (filename, content, content_type)},
                    headers=headers,
                )
            else:
                resp = await client.post(url, json=payload, headers=headers)
    except Exception:
        return False, tr("The submission pipeline is unavailable right now — try again shortly.", loc)
    try:
        data = resp.json()
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if resp.status_code >= 400 or data.get("success") is False:
        # Same wording the website shows for the same rejection
        # (utils/submission_messages.py) — the pipeline's own messages are
        # written for logs, not for the person who submitted.
        return False, friendly_rejection(
            data,
            fallback=tr("The submission service returned an error ({status}).", loc,
                        status=resp.status_code),
            loc=loc,
        )
    return True, data


class SubmissionCommands(Extension):
    """Extension providing the /submit manual-submission commands."""

    def __init__(self, bot):
        self.bot = bot

    def _refresh_session(self):
        """Drop stale ORM state before handling a new interaction.

        ``expire_all()``, never ``session.remove()`` — the scoped session is
        shared by every coroutine in this bot, and tearing it down detaches
        objects other tasks hold across an await (see
        ``commands/user.py._refresh_session`` for the incident this caused).
        """
        session.expire_all()

    # ------------------------------------------------------------------
    # Shared plumbing
    # ------------------------------------------------------------------

    def _claimed_players(self, discord_id, loc: str = "en"):
        """(players, error_message): every RSN this Discord account has claimed."""
        return claimed_players(discord_id, loc)

    def _resolve_player(self, ctx: SlashContext, account: str | None, loc: str = "en"):
        """(player, error_message): the claimed player this submission is for.

        Mirrors the web rule: you can only submit for accounts you own. With
        one claimed account it's implicit; with several the account option
        (autocompleted) picks one.
        """
        players, err = self._claimed_players(ctx.author.id, loc)
        if err:
            return None, err
        if account:
            player = pick_player_by_rsn(players, account)
            if player is not None:
                return player, None
            names = ", ".join(f"`{p.player_name}`" for p in players[:10])
            return None, tr(
                "`{account}` isn't one of your claimed accounts. Yours: {names}.", loc,
                account=account, names=names,
            )
        if len(players) == 1:
            return players[0], None
        names = ", ".join(f"`{p.player_name}`" for p in players[:10])
        return None, tr(
            "You have multiple claimed accounts ({names}) — pick one with the "
            "`account` option.", loc, names=names,
        )

    def _rate_limited(self, user_id: int) -> bool:
        return rate_limited(user_id)

    def _policy_notices(self, player, loc: str = "en") -> list[str]:
        return policy_notices(player, loc)

    async def _fetch_proof(self, proof: Attachment, loc: str = "en"):
        """(bytes | None, content_type, filename, error | warning).

        A bad attachment type/size is a hard error (4th element set, bytes
        None); a failed CDN download degrades to submitting without proof
        (warning text returned alongside None bytes).
        """
        content_type = (proof.content_type or "").split(";")[0].strip().lower()
        if content_type not in PROOF_CONTENT_TYPES:
            return None, None, None, tr(
                "That proof file type isn't supported — attach a PNG, JPEG, WebP or GIF image.", loc
            )
        if (proof.size or 0) > PROOF_MAX_BYTES:
            return None, None, None, tr("Proof screenshots are capped at 10 MB.", loc)
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.get(proof.url)
                resp.raise_for_status()
                return resp.content, content_type, proof.filename or "proof.png", None
        except Exception:
            return None, None, None, None  # degrade: submit without proof

    async def _forward_to_intake(self, payload: dict, image: tuple | None, loc: str = "en"):
        """POST to the intake /manual-submit endpoint. Returns (ok, data|str)."""
        return await forward_to_intake(payload, image, loc)

    async def _handle_submission(
        self,
        ctx: SlashContext,
        sub_type: str,
        account: str | None,
        proof: Attachment | None,
        **fields,
    ):
        await ctx.defer(ephemeral=True)
        self._refresh_session()
        embed, components, followup = await self._run_submission(
            ctx, sub_type, account, proof, fields)
        sent = await ctx.send(embed=embed, components=components or [], ephemeral=True)
        if followup is not None:
            await followup()
        return sent

    async def _run_submission(self, ctx, sub_type: str, account: str | None,
                              proof: Attachment | None, fields: dict,
                              confirmed: frozenset = frozenset()):
        """``(embed, components, followup)`` for one /submit attempt.

        Either the submission was sent (or refused) and ``components`` is
        empty, or a typed name needs the member to choose: nothing has been
        sent, ``components`` are the "did you mean?" buttons, and the attempt
        is parked until :meth:`on_name_pick` re-runs it with the answer in
        ``confirmed``. ``followup`` is an optional coroutine function to await
        after the reply is on screen (the proof nudge).
        """
        fields = dict(fields)
        loc = ctx_locale(ctx)
        player, err = self._resolve_player(ctx, account, loc)
        if err:
            return self._error_embed(err, loc=loc), [], None

        if self._rate_limited(player.user_id):
            return self._error_embed(
                tr("You're submitting too fast — wait a minute and try again.", loc),
                loc=loc), [], None

        def ask(field, raw, candidates, text_, allow_as_typed=True):
            async def finish(pick_ctx, chosen):
                again = {**fields}
                if chosen is not None:
                    again[field] = chosen
                return await self._run_submission(
                    pick_ctx, sub_type, account, proof, again, confirmed | {field})

            token = stash_name_pick(ctx.author.id, "slash", field, raw, candidates, finish)
            embed = Embed(title=tr("Did you mean…?", loc), description=text_, color=_COLOR_QUESTION)
            return embed, pick_components(token, candidates,
                                          allow_as_typed=allow_as_typed, loc=loc), None

        if sub_type == "pet" and fields.get("item_name") and "item_name" not in confirmed:
            pet_name, pet_err, candidates = resolve_pet_field(
                fields["item_name"], fields.get("npc_name"), loc)
            if pet_err:
                if 0 < len(candidates) <= 5:
                    # The processor refuses a pet it can't place, so "keep
                    # what I typed" would only fail a second time.
                    return ask("item_name", fields["item_name"], candidates,
                               tr("{error} Nothing has been submitted yet.", loc, error=pet_err),
                               allow_as_typed=False)
                return self._error_embed(pet_err, loc=loc), [], None
            fields["item_name"] = pet_name

        fields, corrections, question = resolve_typed_names(sub_type, fields, confirmed)
        if question:
            return ask(question["field"], question["raw"], question["candidates"],
                       question_text(question, loc))

        try:
            payload = build_manual_payload(sub_type, player.player_name, **fields, loc=loc)
        except ValueError as e:
            return self._error_embed(str(e), loc=loc), [], None

        image = None
        proof_warning = None
        if proof is not None:
            content, content_type, filename, err = await self._fetch_proof(proof, loc)
            if err:
                return self._error_embed(err, loc=loc), [], None
            if content is not None:
                image = (filename, content, content_type)
            else:
                proof_warning = tr(
                    "Couldn't fetch your attachment from Discord — the submission "
                    "was sent **without** proof.", loc
                )

        policy_lines = self._policy_notices(player, loc)

        ok, result = await self._forward_to_intake(payload, image, loc)
        if not ok:
            return self._error_embed(result, title=tr("Submission not accepted", loc)), [], None

        summary = summarize_submission(sub_type, payload, loc)
        lines = [tr("{summary} for `{player}`.", loc, summary=summary, player=player.player_name)]
        lines.extend(correction_lines(corrections, loc))
        message = (result.get("message") or "").strip()
        if message:
            lines.append(message)
        notice = (result.get("notice") or "").strip()
        if notice:
            lines.append(f"⚠️ {notice}")
        if proof_warning:
            lines.append(f"⚠️ {proof_warning}")
        if policy_lines:
            lines.append("")
            lines.append(tr("**Heads up about your groups:**", loc))
            lines.extend(policy_lines)

        embed = Embed(
            title=tr(_SUBMITTED_TITLES[sub_type], loc),
            description="\n".join(lines),
            color=_COLOR_SUCCESS,
        )
        embed.set_footer(text=tr("Manual submission • notifications post shortly if it was accepted", loc))
        if image is not None and proof is not None:
            embed.set_thumbnail(url=proof.url)
        followup = None
        if image is None:
            # Only nags when the events engine actually parked this submission
            # for review — a casual submission outside any event stays silent.
            async def followup():
                await self._prompt_for_proof(ctx, player, summary)
        return embed, [], followup

    @listen(Component)
    async def on_name_pick(self, event: Component):
        """A "did you mean?" button, from /submit or the Submit button: finish
        the parked submission with the answer, in place of the question."""
        ctx = event.ctx
        parsed = parse_pick(getattr(ctx, "custom_id", "") or "")
        if parsed is None:
            return
        token, choice = parsed
        loc = ctx_locale(ctx)
        try:
            pending = _PENDING_NAME_PICKS.get(token)
            if pending is None or pending[0] < time.monotonic():
                _PENDING_NAME_PICKS.pop(token, None)
                return await ctx.edit_origin(
                    embeds=[Embed(title=tr("That expired", loc),
                                  description=tr("Nothing was submitted. Send it again.", loc),
                                  color=_COLOR_ERROR)],
                    components=[])
            _expires, discord_id, surface, field, raw, candidates, finish = pending
            if str(ctx.author.id) != discord_id:
                return await ctx.send(tr("That button isn't for you.", loc), ephemeral=True)
            if isinstance(choice, int) and choice >= len(candidates):
                return await ctx.send(tr("That option is no longer available.", loc), ephemeral=True)
            # One submission per question, however many times it's tapped.
            _PENDING_NAME_PICKS.pop(token, None)
            conn = getattr(redis_client, "client", None)
            if choice == PICK_CANCEL:
                log_resolution(conn, surface=surface, kind=field, raw=raw,
                               outcome="cancelled", candidates=candidates)
                return await ctx.edit_origin(
                    embeds=[Embed(title=tr("Cancelled", loc),
                                  description=tr("Nothing was submitted.", loc),
                                  color=_COLOR_ERROR)],
                    components=[])
            chosen = None if choice == PICK_AS_TYPED else candidates[choice]
            log_resolution(conn, surface=surface, kind=field, raw=raw,
                           outcome="as_typed" if chosen is None else "picked",
                           chosen=chosen, candidates=candidates)
            await ctx.defer(edit_origin=True)
            self._refresh_session()
            embed, components, followup = await finish(ctx, chosen)
            await ctx.edit_origin(embeds=[embed], components=components or [])
            if followup is not None:
                await followup()
        except Exception as e:
            print(f"[submit] name pick failed: {e}")
            try:
                await ctx.send(tr("Something went wrong. Please try again.", loc), ephemeral=True)
            except Exception:
                pass

    def _error_embed(self, message: str, title: str | None = None, loc: str = "en") -> Embed:
        if title is None:
            title = tr("Couldn't submit that", loc)
        return Embed(title=title, description=message, color=_COLOR_ERROR)

    # ------------------------------------------------------------------
    # Proof follow-up (data/submissions/manual_proof.py)
    # ------------------------------------------------------------------

    async def _prompt_for_proof(self, ctx: SlashContext, player, summary: str):
        """Ask for a screenshot iff this proofless submission landed in an
        event's review queue.

        "Qualifies" is decided by reading back the pending ``EventCompletion``
        rows the events worker wrote for this player — the engine's own verdict,
        not a second copy of its matching rules. The worker applies the queue
        asynchronously, so the rows appear a beat after /submit returns; this
        runs after the confirmation embed has already been sent, and only when
        the ``events:active`` gate says an event is running at all.
        """
        conn = getattr(redis_client, "client", None)
        if not events_active(conn):
            return
        rows = []
        try:
            for delay in PROOF_POLL_DELAYS:
                await asyncio.sleep(delay)
                rows = pending_proof_rows(
                    session, [player.player_id], PROOF_PROMPT_LOOKBACK_SECONDS
                )
                if rows:
                    break
        except Exception as e:
            print(f"[submit] proof prompt lookup failed: {e}")
            return
        if not rows:
            return
        stash_awaiting_proof(
            conn, ctx.author.id,
            player_id=player.player_id, player_name=player.player_name,
            completion_ids=[r["id"] for r in rows],
            channel_id=getattr(ctx, "channel_id", None), summary=summary,
        )
        embed = Embed(
            title=tr("📸 One screenshot away", ctx_locale(ctx)),
            description=proof_prompt_text(summary, rows, await self._proof_command_hint(),
                                          loc=ctx_locale(ctx)),
            color=_COLOR_PROOF_PROMPT,
        )
        try:
            await ctx.send(embed=embed, ephemeral=True)
        except Exception as e:
            print(f"[submit] proof prompt send failed: {e}")

    async def _proof_command_hint(self) -> str:
        """A clickable `</submit proof:id>` mention when the command id is
        known, else the plain command text."""
        try:
            cmd_id = await get_command_id(self.bot, "submit")
            if str(cmd_id).isdigit():
                return f"</submit proof:{cmd_id}>"
        except Exception:
            pass
        return "`/submit proof`"

    async def _host_proof(self, player, proof: Attachment, entry_id: int):
        """Store a follow-up screenshot where the submission pipeline stores the
        ones attached up front (static/assets/img/user-upload, served at /img)
        and return its public URL. Discord's own CDN links are signed and expire,
        so they can't be persisted as ``EventCompletion.proof_url``."""
        try:
            _path, url = await download_player_image(
                submission_type="proof",
                file_name="proof",
                player=player,
                attachment_url=proof.url,
                file_extension=proof_extension(proof.content_type, proof.filename),
                entry_id=entry_id,
                entry_name="proof",
            )
            return url
        except Exception as e:
            print(f"[submit] proof upload failed: {e}")
            return None

    async def _attach_proof(self, discord_id, proof: Attachment, players, registry,
                            loc: str = "en"):
        """Attach ``proof`` to the caller's still-pending completions and return
        the reply embed. Shared by `/submit proof` and the DM upload path."""
        err = proof_attachment_error(proof.content_type, proof.size, loc)
        if err:
            return self._error_embed(err, title=tr("Couldn't use that screenshot", loc))

        player_ids = [p.player_id for p in players]
        try:
            rows = pending_proof_rows(session, player_ids, PROOF_ATTACH_LOOKBACK_SECONDS)
        except Exception as e:
            print(f"[submit] pending-proof lookup failed: {e}")
            rows = []
        # The registry pins the submission they were prompted about; without it
        # (expired, or they never saw the prompt) fall back to their newest
        # batch of rows still waiting on a screenshot.
        wanted = {int(cid) for cid in ((registry or {}).get("completion_ids") or [])}
        targets = [r for r in rows if r["id"] in wanted] or latest_batch(rows)
        if not targets:
            return self._error_embed(
                tr("Nothing of yours is waiting on a screenshot right now. Attach one "
                   "with the `proof` option when you submit — or if an admin already "
                   "reviewed it, ask them to take another look.", loc),
                title=tr("Nothing to attach it to", loc),
            )

        by_id = {p.player_id: p for p in players}
        owner = by_id.get(targets[0]["player_id"]) or players[0]
        url = await self._host_proof(owner, proof, targets[0]["id"])
        if url is None:
            return self._error_embed(
                tr("Couldn't save that screenshot — try again in a moment.", loc),
                title=tr("Couldn't attach it", loc),
            )
        try:
            updated = attach_proof_url(session, [t["id"] for t in targets], player_ids, url)
        except Exception as e:
            print(f"[submit] proof attach failed: {e}")
            try:
                session.rollback()
            except Exception:
                pass
            return self._error_embed(
                tr("Couldn't save that screenshot — try again in a moment.", loc),
                title=tr("Couldn't attach it", loc),
            )

        clear_awaiting_proof(getattr(redis_client, "client", None), discord_id)
        if updated > 0:
            # The "awaiting review" card posted before the screenshot existed;
            # give it the thumbnail the website's review queue already shows.
            try:
                from services.event_pending_cards import refresh_cards

                await refresh_cards(self.bot, session, [t["id"] for t in targets])
            except Exception as e:
                print(f"[submit] review card refresh failed: {e}")
        if updated <= 0:
            return self._error_embed(
                attached_summary_text(targets, updated, loc), title=tr("Nothing to attach it to", loc)
            )
        embed = Embed(
            title=tr("Screenshot attached", loc),
            description=attached_summary_text(targets, updated, loc),
            color=_COLOR_SUCCESS,
        )
        embed.set_thumbnail(url=url)
        return embed

    # ------------------------------------------------------------------
    # /submit drop
    # ------------------------------------------------------------------

    @slash_command(
        name="submit",
        description=ldesc("Manually submit something you received to the DropTracker"),
        sub_cmd_name="drop",
        sub_cmd_description=ldesc("Submit a drop you received from an NPC or boss — screenshot proof recommended"),
    )
    @slash_option(
        name="item",
        description=ldesc("The item you received (start typing to search)"),
        opt_type=OptionType.STRING,
        required=True,
        autocomplete=True,
        max_length=100,
    )
    @slash_option(
        name="npc",
        description=ldesc("The NPC or boss it came from (start typing to search)"),
        opt_type=OptionType.STRING,
        required=True,
        autocomplete=True,
        max_length=100,
    )
    @_proof_option()
    @_account_option()
    @slash_option(
        name="quantity",
        description=ldesc("How many you received (default 1)"),
        opt_type=OptionType.INTEGER,
        required=False,
        min_value=1,
        max_value=1_000_000,
    )
    @slash_option(
        name="value",
        description=ldesc("GP value of ONE item — leave blank to use the GE price"),
        opt_type=OptionType.INTEGER,
        required=False,
        min_value=0,
    )
    @slash_option(
        name="split_with",
        description=ldesc("Others you split it with, comma-separated (RSNs)"),
        opt_type=OptionType.STRING,
        required=False,
        max_length=300,
    )
    @slash_option(
        name="split_size",
        description=ldesc("How many people it was split between INCLUDING you (for untracked members)"),
        opt_type=OptionType.INTEGER,
        required=False,
        min_value=2,
        max_value=MAX_SPLIT_SIZE,
    )
    @slash_option(
        name="raid_solo",
        description=ldesc("Raid loot only: set True if you did the raid on your own"),
        opt_type=OptionType.BOOLEAN,
        required=False,
    )
    @slash_option(
        name="vestige_itself",
        description=ldesc("DT2 vestiges only: True if it was the vestige itself, not a Gold ring"),
        opt_type=OptionType.BOOLEAN,
        required=False,
    )
    async def submit_drop(
        self,
        ctx: SlashContext,
        item: str,
        npc: str,
        account: str | None = None,
        quantity: int | None = None,
        value: int | None = None,
        split_with: str | None = None,
        split_size: int | None = None,
        raid_solo: bool | None = None,
        vestige_itself: bool | None = None,
        proof: Attachment | None = None,
    ):
        # split_with and split_size are independent on purpose: naming everyone
        # covers the all-tracked case, while split_size is what lets a share
        # taken by someone not on the DropTracker still count against the
        # divisor (e.g. "4 ways, but only 3 of us are tracked").
        await self._handle_submission(
            ctx, "drop", account, proof,
            item_name=item.strip(), npc_name=npc.strip(),
            quantity=quantity, value=value,
            split_with=split_with, split_size=split_size,
            raid_solo=bool(raid_solo),
            vestige_confirmed=bool(vestige_itself),
        )

    # ------------------------------------------------------------------
    # /submit clog
    # ------------------------------------------------------------------

    @slash_command(
        name="submit",
        description=ldesc("Manually submit something you received to the DropTracker"),
        sub_cmd_name="clog",
        sub_cmd_description=ldesc("Submit a new collection log unlock — screenshot proof recommended"),
    )
    @slash_option(
        name="item",
        description=ldesc("The collection log item you unlocked (start typing to search)"),
        opt_type=OptionType.STRING,
        required=True,
        autocomplete=True,
        max_length=100,
    )
    @_proof_option()
    @_account_option()
    @slash_option(
        name="source",
        description=ldesc("The NPC or boss it came from (optional)"),
        opt_type=OptionType.STRING,
        required=False,
        autocomplete=True,
        max_length=100,
    )
    @slash_option(
        name="kc",
        description=ldesc("Your kill count when it dropped (optional)"),
        opt_type=OptionType.INTEGER,
        required=False,
        min_value=0,
        max_value=1_000_000,
    )
    async def submit_clog(
        self,
        ctx: SlashContext,
        item: str,
        account: str | None = None,
        source: str | None = None,
        kc: int | None = None,
        proof: Attachment | None = None,
    ):
        await self._handle_submission(
            ctx, "clog", account, proof,
            item_name=item.strip(), npc_name=(source or "").strip() or None, kc=kc,
        )

    # ------------------------------------------------------------------
    # /submit pb
    # ------------------------------------------------------------------

    @slash_command(
        name="submit",
        description=ldesc("Manually submit something you received to the DropTracker"),
        sub_cmd_name="pb",
        sub_cmd_description=ldesc("Submit a new personal best kill time — screenshot proof recommended"),
    )
    @slash_option(
        name="boss",
        description=ldesc("The boss the personal best is for (start typing to search)"),
        opt_type=OptionType.STRING,
        required=True,
        autocomplete=True,
        max_length=100,
    )
    @slash_option(
        name="time",
        description=ldesc("The kill time, e.g. 1:23.40 (minutes:seconds, decimals allowed)"),
        opt_type=OptionType.STRING,
        required=True,
        max_length=20,
    )
    @_proof_option()
    @_account_option()
    @slash_option(
        name="team_size",
        description=ldesc("Team size (leave blank for solo)"),
        opt_type=OptionType.INTEGER,
        required=False,
        min_value=1,
        max_value=100,
    )
    async def submit_pb(
        self,
        ctx: SlashContext,
        boss: str,
        time: str,
        account: str | None = None,
        team_size: int | None = None,
        proof: Attachment | None = None,
    ):
        time_ms = parse_kill_time_ms(time)
        if time_ms is None:
            loc = ctx_locale(ctx)
            return await ctx.send(
                embed=self._error_embed(
                    tr("`{time}` doesn't look like a kill time — try a format like "
                       "`1:23.40` (minutes:seconds) or `45.6` (seconds).", loc, time=time),
                    loc=loc,
                ),
                ephemeral=True,
            )
        await self._handle_submission(
            ctx, "pb", account, proof,
            npc_name=boss.strip(), time_ms=time_ms, team_size=team_size,
        )

    # ------------------------------------------------------------------
    # /submit ca
    # ------------------------------------------------------------------

    @slash_command(
        name="submit",
        description=ldesc("Manually submit something you received to the DropTracker"),
        sub_cmd_name="ca",
        sub_cmd_description=ldesc("Submit a completed combat achievement task — screenshot proof recommended"),
    )
    @slash_option(
        name="task",
        description=ldesc("The combat achievement task name, e.g. Perfect Zulrah"),
        opt_type=OptionType.STRING,
        required=True,
        min_length=3,
        max_length=120,
    )
    @slash_option(
        name="tier",
        description=ldesc("The task's tier"),
        opt_type=OptionType.STRING,
        required=True,
        choices=[SlashCommandChoice(name=t.capitalize(), value=t) for t in CA_TIERS],
    )
    @_proof_option()
    @_account_option()
    async def submit_ca(
        self,
        ctx: SlashContext,
        task: str,
        tier: str,
        account: str | None = None,
        proof: Attachment | None = None,
    ):
        await self._handle_submission(
            ctx, "ca", account, proof, task=task, tier=tier,
        )

    # ------------------------------------------------------------------
    # /submit pet
    # ------------------------------------------------------------------

    @slash_command(
        name="submit",
        description=ldesc("Manually submit something you received to the DropTracker"),
        sub_cmd_name="pet",
        sub_cmd_description=ldesc("Submit a pet drop — screenshot proof recommended"),
    )
    @slash_option(
        name="pet",
        description=ldesc("The pet you received (start typing to search, e.g. Vorki)"),
        opt_type=OptionType.STRING,
        required=True,
        autocomplete=True,
        max_length=100,
    )
    @_proof_option()
    @_account_option()
    @slash_option(
        name="source",
        description=ldesc("The NPC or boss it came from (optional)"),
        opt_type=OptionType.STRING,
        required=False,
        autocomplete=True,
        max_length=100,
    )
    @slash_option(
        name="kc",
        description=ldesc("Your kill count when it dropped (optional)"),
        opt_type=OptionType.INTEGER,
        required=False,
        min_value=0,
        max_value=1_000_000,
    )
    async def submit_pet(
        self,
        ctx: SlashContext,
        pet: str,
        account: str | None = None,
        source: str | None = None,
        kc: int | None = None,
        proof: Attachment | None = None,
    ):
        await self._handle_submission(
            ctx, "pet", account, proof,
            item_name=pet.strip(), npc_name=(source or "").strip() or None, kc=kc,
        )

    # ------------------------------------------------------------------
    # /submit proof
    # ------------------------------------------------------------------

    @slash_command(
        name="submit",
        description=ldesc("Manually submit something you received to the DropTracker"),
        sub_cmd_name="proof",
        sub_cmd_description=ldesc("Add a screenshot to a submission of yours that is waiting for an admin to review it"),
    )
    @slash_option(
        name="screenshot",
        description=ldesc("The screenshot proving the submission you already made (PNG/JPEG/WebP/GIF, max 10 MB)"),
        opt_type=OptionType.ATTACHMENT,
        required=True,
    )
    async def submit_proof(self, ctx: SlashContext, screenshot: Attachment):
        """Attach proof after the fact, so a held submission doesn't have to be
        made again. A modal can't take a file and neither can a button, so a
        command option is the deterministic in-channel way to hand us an upload —
        the bot does receive guild messages now (GUILD_MESSAGES added 2026-08-20
        for the clan chat bridge), but a bare channel upload carries no link to
        a specific held submission, so the explicit command stays."""
        await ctx.defer(ephemeral=True)
        self._refresh_session()
        loc = ctx_locale(ctx)

        players, err = self._claimed_players(ctx.author.id, loc)
        if err:
            return await ctx.send(embed=self._error_embed(err, loc=loc), ephemeral=True)

        registry = load_awaiting_proof(getattr(redis_client, "client", None), ctx.author.id)
        embed = await self._attach_proof(ctx.author.id, screenshot, players, registry, loc)
        return await ctx.send(embed=embed, ephemeral=True)

    # ------------------------------------------------------------------
    # /submit event-task  (ticket #551)
    # ------------------------------------------------------------------

    @slash_command(
        name="submit",
        description=ldesc("Manually submit something you received to the DropTracker"),
        sub_cmd_name="event-task",
        sub_cmd_description=ldesc("Send proof for a manual (custom) event task so an organizer can approve it"),
    )
    @slash_option(
        name="task",
        description=ldesc("The event task (start typing — lists the manual tasks of events you're in)"),
        opt_type=OptionType.STRING,
        required=True,
        autocomplete=True,
        max_length=100,
    )
    @slash_option(
        name="screenshot",
        description=ldesc("Proof that you did it (PNG/JPEG/WebP/GIF, max 10 MB)"),
        opt_type=OptionType.ATTACHMENT,
        required=True,
    )
    @slash_option(
        name="note",
        description=ldesc("Anything the organizer should know, e.g. which skill you rolled"),
        opt_type=OptionType.STRING,
        required=False,
        max_length=NOTE_MAX,
    )
    async def submit_event_task(
        self,
        ctx: SlashContext,
        task: str,
        screenshot: Attachment,
        note: str | None = None,
    ):
        await ctx.defer(ephemeral=True)
        self._refresh_session()
        embed = await self._run_event_task_claim(ctx, task, screenshot, note)
        return await ctx.send(embed=embed, ephemeral=True)

    async def _run_event_task_claim(self, ctx, task: str, screenshot: Attachment,
                                    note: str | None) -> Embed:
        loc = ctx_locale(ctx)
        players, err = self._claimed_players(ctx.author.id, loc)
        if err:
            return self._error_embed(err, loc=loc)
        user = session.query(User).filter(User.discord_id == str(ctx.author.id)).first()
        if user is not None and self._rate_limited(user.user_id):
            return self._error_embed(
                tr("You're submitting too quickly — wait a minute and try again.", loc), loc=loc)

        err = proof_attachment_error(screenshot.content_type, screenshot.size, loc)
        if err:
            return self._error_embed(err, title=tr("Couldn't use that screenshot", loc))

        try:
            tasks = eligible_event_tasks(session, [p.player_id for p in players], loc)
        except Exception as e:
            print(f"[submit event-task] eligibility lookup failed: {e}")
            try:
                session.rollback()
            except Exception:
                pass
            return self._error_embed(
                tr("Couldn't load your events — try again in a moment.", loc), loc=loc)
        if not tasks:
            return self._error_embed(
                tr("None of your accounts is on a team in a running event with a "
                   "manual task left to complete. Tasks that track drops, kills or "
                   "XP count by themselves — use `/submit drop` (etc.) for those.", loc),
                title=tr("No manual event tasks for you", loc),
            )

        picked = parse_event_task_choice(task)
        if picked is not None:
            claim = next((t for t in tasks
                          if (t.event_id, t.task_id, t.player_id) == picked), None)
            matches = [claim] if claim else []
        else:
            matches = match_typed_event_task(tasks, task)
        if not matches:
            return self._error_embed(
                tr("`{task}` isn't a manual task you can submit for. Pick one "
                   "from the list that appears as you type.", loc, task=task[:100]),
                title=tr("Task not found", loc),
            )
        if len(matches) > 1:
            listed = "\n".join(f"• {m.choice_name(True)}" for m in matches[:10])
            return self._error_embed(
                tr("That matches more than one task — pick one from the list:\n{listed}",
                   loc, listed=listed),
                title=tr("Which task?", loc),
            )
        claim = matches[0]

        owner = next((p for p in players if p.player_id == claim.player_id), None)
        url = await self._host_event_task_proof(owner, screenshot, claim)
        if url is None:
            return self._error_embed(
                tr("Couldn't save that screenshot — try again in a moment.", loc),
                title=tr("Couldn't submit that", loc))
        try:
            completion_id = file_event_task_claim(
                session, claim, proof_url=url, note=note,
                actor_user_id=getattr(user, "user_id", None))
        except EventTaskClaimError as e:
            try:
                session.rollback()
            except Exception:
                pass
            return self._error_embed(e.text(loc), loc=loc)
        except Exception as e:
            print(f"[submit event-task] claim failed: {e}")
            try:
                session.rollback()
            except Exception:
                pass
            return self._error_embed(
                tr("Couldn't submit that — try again in a moment.", loc), loc=loc)

        lines = [
            tr("**{task}** for **{team}** in **{event}** (as `{player}`).", loc,
               task=claim.task_label, team=claim.team_name, event=claim.event_name,
               player=claim.player_name),
            tr("An event organizer will review your screenshot — the tile counts once "
               "they approve it.", loc),
        ]
        if note:
            lines.append(tr("-# Note: {note}", loc, note=note.strip()[:NOTE_MAX]))
        embed = Embed(title=tr("Sent for review", loc), description="\n".join(lines),
                      color=_COLOR_SUCCESS)
        embed.set_thumbnail(url=url)
        embed.set_footer(text=tr("Submission #{id}", loc, id=completion_id))
        return embed

    async def _host_event_task_proof(self, player, proof: Attachment, claim):
        """Store the screenshot where /submit proof stores its own (Discord CDN
        links expire, so they can't be the persisted proof_url)."""
        if player is None:
            return None
        try:
            _path, url = await download_player_image(
                submission_type="proof",
                file_name="event_task",
                player=player,
                attachment_url=proof.url,
                file_extension=proof_extension(proof.content_type, proof.filename),
                entry_id=int(time.time() * 1000),
                entry_name=f"event_{claim.event_id}_task_{claim.task_id}",
            )
            return url
        except Exception as e:
            print(f"[submit event-task] proof upload failed: {e}")
            return None

    @listen(MessageCreate)
    async def on_proof_dm(self, event: MessageCreate):
        """Attach a screenshot DM'd to the bot to whatever the sender was just
        prompted about.

        DMs are the deliberate surface for this: guild messages do reach the
        gateway now (GUILD_MESSAGES + MESSAGE_CONTENT since 2026-08-20, for the
        clan chat bridge), but a guild upload can't be tied to a specific held
        submission, so `/submit proof` covers the in-channel case. Gated on the
        awaiting-proof registry, so an unrelated DM costs one Redis GET and
        nothing else.
        """
        message = getattr(event, "message", None)
        if message is None or getattr(message, "_guild_id", None) is not None:
            return
        try:
            author = getattr(message, "author", None)
            if author is None or getattr(author, "bot", False):
                return
            attachments = getattr(message, "attachments", None) or []
            if not attachments:
                return
            conn = getattr(redis_client, "client", None)
            registry = load_awaiting_proof(conn, author.id)
            if registry is None:
                return
            self._refresh_session()
            loc = user_locale(session, discord_id=author.id)
            players, err = self._claimed_players(author.id, loc)
            if err:
                return
            embed = await self._attach_proof(author.id, attachments[0], players, registry, loc)
            await message.reply(embed=embed)
        except Exception as e:
            print(f"[submit] proof DM handling failed: {e}")

    # ------------------------------------------------------------------
    # Autocompletes
    # ------------------------------------------------------------------

    def _search_names(self, sql, pattern: str, dedupe_npc: bool = False) -> list[str]:
        rows = session.execute(sql, {"pat": pattern}).fetchall()
        names: list[str] = []
        seen: set = set()
        for name, _tracked in rows:
            key = npc_match_key(name) if dedupe_npc else name
            if not name or key in seen:
                continue
            seen.add(key)
            names.append(name)
            if len(names) >= 25:
                break
        return names

    async def _send_name_choices(self, ctx: AutocompleteContext, sql, dedupe_npc: bool = False):
        self._refresh_session()
        query = (ctx.input_text or "").strip()
        if len(query) < 2:
            # An unanchored LIKE over the whole catalog is slow (~900 ms) and
            # returns alphabetical noise; wait until the search is meaningful.
            return await ctx.send(choices=[])
        try:
            names = self._search_names(sql, f"%{query}%", dedupe_npc=dedupe_npc)
        except Exception:
            names = []
        try:
            # What the typed text would resolve to on submit ("tbow", "Zulra"):
            # first if a plain search missed it, the whole list if it found
            # nothing.
            guesses = suggest_names(query, name_catalog("npc" if dedupe_npc else "item"))
            if not names:
                names = guesses[:25]
            elif len(guesses) == 1 and guesses[0] not in names:
                names = (guesses + names)[:25]
        except Exception:
            pass
        await ctx.send(choices=[{"name": n[:100], "value": n[:100]} for n in names])

    @submit_drop.autocomplete("item")
    @submit_clog.autocomplete("item")
    async def item_autocomplete(self, ctx: AutocompleteContext):
        await self._send_name_choices(ctx, _ITEM_AC_SQL)

    @submit_pet.autocomplete("pet")
    async def pet_autocomplete(self, ctx: AutocompleteContext):
        from utils.osrs_pets import pet_name_choices

        self._refresh_session()
        names = pet_name_choices(ctx.input_text, extra_names=recorded_pet_names())
        await ctx.send(choices=[{"name": n[:100], "value": n[:100]} for n in names[:25]])

    @submit_drop.autocomplete("npc")
    @submit_pb.autocomplete("boss")
    @submit_clog.autocomplete("source")
    @submit_pet.autocomplete("source")
    async def npc_autocomplete(self, ctx: AutocompleteContext):
        await self._send_name_choices(ctx, _NPC_AC_SQL, dedupe_npc=True)

    @submit_event_task.autocomplete("task")
    async def event_task_autocomplete(self, ctx: AutocompleteContext):
        self._refresh_session()
        try:
            players, err = self._claimed_players(ctx.author.id)
            if err:
                return await ctx.send(choices=[])
            tasks = filter_event_tasks(
                eligible_event_tasks(session, [p.player_id for p in players], ctx_locale(ctx)),
                ctx.input_text or "")
            show_player = len({t.player_id for t in tasks}) > 1
            choices = [{"name": t.choice_name(show_player), "value": t.value}
                       for t in tasks[:25]]
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass
            choices = []
        await ctx.send(choices=choices)

    @submit_drop.autocomplete("account")
    @submit_clog.autocomplete("account")
    @submit_pb.autocomplete("account")
    @submit_ca.autocomplete("account")
    @submit_pet.autocomplete("account")
    async def account_autocomplete(self, ctx: AutocompleteContext):
        self._refresh_session()
        try:
            user = session.query(User).filter(User.discord_id == str(ctx.author.id)).first()
            if user is None:
                return await ctx.send(choices=[])
            players = (
                session.query(Player)
                .filter(Player.user_id == user.user_id)
                .order_by(Player.player_name)
                .all()
            )
            query = (ctx.input_text or "").strip().lower()
            names = [
                p.player_name for p in players
                if p.player_name and (not query or query in p.player_name.lower())
            ]
        except Exception:
            names = []
        await ctx.send(choices=[{"name": n, "value": n} for n in names[:25]])
