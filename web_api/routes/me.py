"""Task 02 + Task 03 — current user identity and account settings.

  GET   /api/v1/me                     -> Me (identity, players, groups+role, is_superadmin)
  GET   /api/v1/me/settings            -> AccountSettings
  PATCH /api/v1/me                     -> AccountSettings (apply a subset, return full)
  PATCH /api/v1/me/players/{player_id} -> AccountSettings (toggle one account's visibility)
  DELETE /api/v1/me/players/{player_id}/pinned-model -> profile follows the latest outfit again
  GET    /api/v1/me/group-memberships                        -> clans per account + clans left
  POST   /api/v1/me/players/{pid}/groups/{gid}/opt-out       -> leave a clan for good (ticket #571)
  DELETE /api/v1/me/players/{pid}/groups/{gid}/opt-out       -> take a leave back
"""
from __future__ import annotations

import asyncio
import json

from quart import Blueprint, jsonify

from db import GroupAdmin, Player, User, UserConfiguration
from web_api.common import (
    abort_problem,
    db_session,
    money,
    period_to_partition,
    player_global_rank,
    player_month_total,
    private_no_store,
)
from web_api.flair import group_flairs
from web_api.deps import (
    current_user_id,
    is_developer,
    is_group_admin_role,
    json_body,
    load_user,
    manageable_guild_ids,
    manageable_guild_meta,
    resolve_group_role,
)
from web_api.routes.auth import get_cached_profile
from services.nitro_attribution import (
    NITRO_BOOST_CENTS,
    get_designated_group,
    pick_group_for_user,
    set_designated_group,
    user_group_ids,
)

me_bp = Blueprint("v1_me", __name__)


# Settings field -> User column mapping (Task 03 / AccountSettingsSchema).
# Only settings the backend actually enforces are exposed: `hidden` filters the
# user's accounts from public surfaces (leaderboards/search/profiles/feed), the
# ping trio gates Discord @-mentions in db.ops.get_formatted_name().
_BOOL_SETTINGS = [
    "hidden",
    "global_ping",
    "group_ping",
    "never_ping",
]
# Settings stored in user_configurations, shared with the Discord bot.
# `dm_account_changes` gates the RSN-change DM in data/submissions/common.py.
# `dm_monthly_recap` gates repeat monthly recap DMs — everyone receives their
# first one unsolicited (the delivery ledger records that it happened), and this
# is how they ask for the ones after it. Absent row = off, so no backfill.
_CONFIG_SETTINGS = ["dm_account_changes", "dm_monthly_recap"]
# Settings stored the same way but defaulting to ON, so an absent row means
# "yes". `dm_clan_invites` gates the DM a clan leader gets when someone
# challenges their clan (web96a) — an administrative duty notification, not a
# perk, so it must not require opting in. Absent = on, and turning it off
# writes an explicit "false" row.
_CONFIG_SETTINGS_DEFAULT_ON = ["dm_clan_invites"]
# Supporter submission-DM opt-ins (user_configurations), read by
# data/submissions/* at queue time. Saving them is allowed for everyone;
# they only take effect with the `dm_submissions` supporter entitlement.
_DM_CONFIG_SETTINGS = [
    "dm_drops",
    "dm_pbs",
    "dm_cas",
    "dm_clogs",
    "dm_pets",
    "dm_quests",
    "dm_deaths",
    "dm_diaries",
    "dm_levels",
]
# Minimum drop value (GP) for dm_drop DMs; stored as an int string.
_DM_MIN_VALUE_KEY = "dm_min_value"
_DM_MIN_VALUE_MAX = 2_147_483_647
# Set true by the bot when a DM bounces (Discord privacy settings); the site
# shows a fix-it banner. Users may PATCH it false to dismiss; the bot clears
# it automatically on the next successful DM.
_DM_DELIVERY_ISSUE_KEY = "dm_delivery_issue"
# IANA timezone deciding when a monthly recap DM lands. Seeded once from the
# browser the first time the settings page is opened, so the default is the
# user's own midnight rather than a number they have to pick. Empty means UTC,
# and so does anything unparseable — a recap arriving an hour off is not worth
# failing a save over.
_RECAP_TIMEZONE_KEY = "recap_timezone"
_RECAP_TIMEZONE_MAX_LEN = 64
# Which linked account(s) the monthly recap DM covers (services/recap_delivery.py
# reads it as `recap_accounts`). Empty means the default — the account with the
# biggest month — `all` means one card per account, and anything else is one or
# more player ids the caller owns, comma-separated ("12", "12,34"). Stored as a
# string because it is a three-way choice, not an id that happens to be
# optional. The "Choose accounts" button on the recap DM
# (services/recap_buttons.py) writes the same value, in the same canonical
# form (services.recap_delivery.format_account_preference).
_RECAP_ACCOUNTS_KEY = "recap_accounts"
_RECAP_ACCOUNTS_ALL = "all"


def _is_known_timezone(name: str) -> bool:
    """Whether the tz database recognises this name.

    Rejecting an unknown name on save is worth it here even though the sender
    tolerates one: the value arrives from a browser we don't control, and a typo
    caught at the settings page is a fixable mistake, where the same typo caught
    at 00:00 on the 1st is a recap that quietly went out at the wrong hour.
    """
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(name)
        return True
    except Exception:
        return False


def _config_bool(s, user_id: int, key: str) -> bool:
    row = (
        s.query(UserConfiguration)
        .filter(UserConfiguration.user_id == user_id, UserConfiguration.config_key == key)
        .first()
    )
    return bool(row and str(row.config_value).lower() in ("true", "1"))


def _set_config_bool(s, user_id: int, key: str, value: bool) -> None:
    row = (
        s.query(UserConfiguration)
        .filter(UserConfiguration.user_id == user_id, UserConfiguration.config_key == key)
        .first()
    )
    if row:
        row.config_value = "true" if value else "false"
    else:
        s.add(UserConfiguration(user_id=user_id, config_key=key, config_value="true" if value else "false"))


def _config_bool_default_on(s, user_id: int, key: str) -> bool:
    """Like :func:`_config_bool` but an ABSENT row means True — the opt-out
    shape. Only an explicit "false"/"0" turns the setting off, so shipping a
    new default-on notification needs no backfill."""
    row = (
        s.query(UserConfiguration)
        .filter(UserConfiguration.user_id == user_id, UserConfiguration.config_key == key)
        .first()
    )
    if row is None:
        return True
    return str(row.config_value).lower() not in ("false", "0")


def _config_value(s, user_id: int, key: str):
    row = (
        s.query(UserConfiguration)
        .filter(UserConfiguration.user_id == user_id, UserConfiguration.config_key == key)
        .first()
    )
    return row.config_value if row else None


def _set_config_value(s, user_id: int, key: str, value: str) -> None:
    row = (
        s.query(UserConfiguration)
        .filter(UserConfiguration.user_id == user_id, UserConfiguration.config_key == key)
        .first()
    )
    if row:
        row.config_value = value
    else:
        s.add(UserConfiguration(user_id=user_id, config_key=key, config_value=value))


_LANGUAGE_KEY = "language"  # utils/i18n.LANGUAGE_KEY


def _settings_dict(s, user: User) -> dict:
    from web_api.entitlements import resolve_user_entitlements

    out = {k: bool(getattr(user, k, False)) for k in _BOOL_SETTINGS}
    for k in _CONFIG_SETTINGS + _DM_CONFIG_SETTINGS:
        out[k] = _config_bool(s, user.user_id, k)
    for k in _CONFIG_SETTINGS_DEFAULT_ON:
        out[k] = _config_bool_default_on(s, user.user_id, k)
    raw_min = _config_value(s, user.user_id, _DM_MIN_VALUE_KEY)
    try:
        out[_DM_MIN_VALUE_KEY] = int(raw_min) if raw_min else 0
    except (TypeError, ValueError):
        out[_DM_MIN_VALUE_KEY] = 0
    out[_DM_DELIVERY_ISSUE_KEY] = _config_bool(s, user.user_id, _DM_DELIVERY_ISSUE_KEY)
    out[_RECAP_TIMEZONE_KEY] = _config_value(s, user.user_id, _RECAP_TIMEZONE_KEY) or ""
    out[_RECAP_ACCOUNTS_KEY] = _config_value(s, user.user_id, _RECAP_ACCOUNTS_KEY) or ""
    # The website's language switch; the bot answers this user in it
    # (utils/i18n.user_locale). Empty = never chosen (Discord's own language).
    out[_LANGUAGE_KEY] = _config_value(s, user.user_id, _LANGUAGE_KEY) or ""
    out["supporter_entitlements"] = resolve_user_entitlements(s, user.user_id, user=user)
    out["players"] = [
        {"id": p.player_id, "name": p.player_name, "hidden": bool(p.hidden)}
        for p in s.query(Player).filter(Player.user_id == user.user_id).order_by(Player.player_name.asc()).all()
    ]
    out.update(_main_account_dict(s, user))
    return out


def _main_account_dict(s, user) -> dict:
    """The member's main-account pick (dev-tracker #47 t504) and whether the
    picker is shown: only while the GuildTracker link is rolled out to them or
    one of their clans (feature flag ``guildtracker_link``)."""
    try:
        from db.main_accounts import get_choice
        from services import feature_flags

        groups = sorted(user_group_ids(s, user.user_id) or [])
        available = feature_flags.is_enabled(
            "guildtracker_link", user_id=user.user_id, group_ids=groups,
            is_staff=_is_staff_user(user), session=s)
        return {"main_player_id": get_choice(s, user.user_id), "main_account_available": bool(available)}
    except Exception:
        return {"main_player_id": None, "main_account_available": False}


def _is_staff_user(user) -> bool:
    try:
        from web_api.deps import is_superadmin

        return bool(is_superadmin(user))
    except Exception:
        return False


@me_bp.get("/me")
async def get_me():
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            if not user:
                return None
            partition = period_to_partition("all")
            manage_ids = manageable_guild_ids(user_id)

            # Players owned by this user.
            players = []
            for p in s.query(Player).filter(Player.user_id == user_id).all():
                loot = player_month_total(p.player_id, partition)
                rank = player_global_rank(p.player_id, partition)
                entry = {"id": p.player_id, "name": p.player_name, "total_loot": money(loot)}
                if rank is not None:
                    entry["global_rank"] = rank
                players.append(entry)

            # Groups: union of memberships + admin grants + MANAGE_GUILD guilds
            # + event-manager grants (web64a).
            group_roles: dict[int, str] = {}
            group_names: dict[int, str] = {}
            for g in user.groups:
                group_names[g.group_id] = g.group_name
            for ga in s.query(GroupAdmin).filter(GroupAdmin.user_id == user_id).all():
                group_names.setdefault(ga.group_id, None)
            # Custom group roles (suggestion #275): anyone holding a role is
            # listed, with the permissions it gives. One query for all groups.
            from db import group_roles as _gr

            perms_by_group = _gr.permissions_by_group(s, user_id)
            mgr_ids = {gid for gid, p in perms_by_group.items() if "events.manage" in p}
            for gid in perms_by_group:
                group_names.setdefault(gid, None)
            for gid in list(group_names.keys()):
                role = resolve_group_role(s, user_id, gid, manage_ids, user=user)
                # A role holder who isn't otherwise a member still gets the
                # group listed; floor the role to "member" so the role enum stays
                # valid (permissions is the real capability signal).
                if role is None and perms_by_group.get(gid):
                    role = "member"
                if role:
                    group_roles[gid] = role
                    if group_names.get(gid) is None:
                        grp = _lookup_group_name(s, gid)
                        group_names[gid] = grp

            # Who owns each of these groups (web86a) — one batched query, not
            # one per group. Exposed only to people who administer the group:
            # it drives the "transfer ownership" affordance and the ownerless
            # "claim" prompt, neither of which a plain member can act on.
            admin_gids = [
                gid for gid, role in group_roles.items() if is_group_admin_role(role)
            ]
            owner_by_group: dict[int, int] = {}
            if admin_gids:
                owner_by_group = {
                    int(g): int(u)
                    for g, u in s.query(GroupAdmin.group_id, GroupAdmin.user_id)
                    .filter(
                        GroupAdmin.group_id.in_(admin_gids),
                        GroupAdmin.role == "owner",
                    )
                    .all()
                }

            groups = []
            for gid, role in group_roles.items():
                entry = {
                    "id": gid,
                    "name": group_names.get(gid) or f"Group {gid}",
                    "role": role,
                    "can_manage_events": is_group_admin_role(role) or gid in mgr_ids,
                    # What the site may show this user for the group. Admins
                    # (owner, MANAGE_GUILD, superadmin) hold the whole catalog;
                    # owner-only powers are not listed here.
                    "permissions": sorted(
                        _gr.ALL_PERMISSIONS if is_group_admin_role(role)
                        else perms_by_group.get(gid, frozenset())
                    ),
                }
                if is_group_admin_role(role):
                    # Present-and-null means "this group has no owner" (the
                    # claim prompt); absent means "you aren't an admin here".
                    entry["owner_user_id"] = owner_by_group.get(gid)
                groups.append(entry)
            # Flair for the user's subscribed groups (one query for all).
            group_flair_map = group_flairs(s, [g["id"] for g in groups])
            for g in groups:
                flair = group_flair_map.get(g["id"])
                if flair:
                    g["flair"] = flair

            from db.entitlements import resolve_user_entitlements as _resolve_supporter

            try:
                is_supporter = bool(_resolve_supporter(s, user.user_id).get("supporter_flair"))
            except Exception:
                is_supporter = False

            return {
                "user_id": user.user_id,
                "discord_id": str(user.discord_id or ""),
                "is_superadmin": bool(getattr(user, "is_superadmin", False)),
                # The EFFECTIVE right, not the raw column: superadmin implies
                # developer everywhere on the server (deps.is_developer), and
                # returning the bare flag made every client re-derive that —
                # which one of them then forgot, hiding a staff action from
                # the two superadmins who don't carry the developer flag.
                # Clients that need to tell the tiers apart check
                # is_superadmin, which is still the raw thing.
                "is_developer": is_developer(user),
                "is_supporter": is_supporter,
                "players": players,
                "groups": groups,
            }

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(401, "Not authenticated", "User not found for this session.")

    profile = get_cached_profile(user_id)
    if profile.get("display_name"):
        payload["display_name"] = profile["display_name"]
    if profile.get("avatar_url"):
        payload["avatar_url"] = profile["avatar_url"]
    if profile.get("discord_id") and not payload.get("discord_id"):
        payload["discord_id"] = profile["discord_id"]

    return private_no_store(jsonify(payload))


def _lookup_group_name(s, group_id: int):
    from db import Group

    g = s.query(Group).filter(Group.group_id == group_id).first()
    return g.group_name if g else None


@me_bp.get("/me/guilds")
async def my_guilds():
    """Discord servers the caller can manage, for the group wizard's picker.

    Backed by the ``web:guildmeta:{uid}`` cache written at login. An empty list
    with ``cached: false`` means the cache is cold (pre-existing session or
    declined guilds scope) — the frontend keeps its paste-a-server-id fallback.
    """
    user_id = current_user_id()
    meta = manageable_guild_meta(user_id)

    def _load():
        from db import Guild

        ids = [str(g.get("id")) for g in meta if g.get("id")]
        linked: dict[str, int] = {}
        if ids:
            with db_session() as s:
                for row in s.query(Guild).filter(Guild.guild_id.in_(ids)).all():
                    if row.group_id is not None:
                        linked[str(row.guild_id)] = row.group_id
        guilds = []
        for g in meta:
            gid = str(g.get("id") or "")
            if not gid:
                continue
            icon = g.get("icon")
            guilds.append({
                "id": gid,
                "name": g.get("name") or f"Server {gid}",
                "icon_url": (
                    f"https://cdn.discordapp.com/icons/{gid}/{icon}.png" if icon else None
                ),
                "has_group": gid in linked,
                "group_id": linked.get(gid),
            })
        guilds.sort(key=lambda g: (g["name"] or "").lower())
        return guilds

    guilds = await asyncio.to_thread(_load)
    return private_no_store(jsonify({"guilds": guilds, "cached": bool(meta)}))


@me_bp.get("/me/settings")
async def get_settings():
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            return _settings_dict(s, user) if user else None

    settings = await asyncio.to_thread(_load)
    if settings is None:
        abort_problem(401, "Not authenticated", "User not found for this session.")
    return private_no_store(jsonify(settings))


@me_bp.patch("/me")
async def patch_me():
    user_id = current_user_id()
    body = await json_body()

    # Validate keys/types up-front (reject unknown keys silently ignored? -> 422).
    updates = {}
    for key, value in body.items():
        if (
            key in _BOOL_SETTINGS
            or key in _CONFIG_SETTINGS
            or key in _CONFIG_SETTINGS_DEFAULT_ON
            or key in _DM_CONFIG_SETTINGS
        ):
            if not isinstance(value, bool):
                abort_problem(422, "Invalid value", f"'{key}' must be a boolean.")
            updates[key] = value
        elif key == _DM_MIN_VALUE_KEY:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > _DM_MIN_VALUE_MAX:
                abort_problem(422, "Invalid value", f"'{key}' must be a non-negative integer.")
            updates[key] = value
        elif key == _DM_DELIVERY_ISSUE_KEY:
            # Dismiss-only: the bot is the sole writer of `true`.
            if value is not False:
                abort_problem(422, "Invalid value", f"'{key}' can only be set to false (dismiss).")
            updates[key] = value
        elif key == _RECAP_TIMEZONE_KEY:
            if not isinstance(value, str) or len(value) > _RECAP_TIMEZONE_MAX_LEN:
                abort_problem(422, "Invalid value", f"'{key}' must be a short string.")
            if value and not _is_known_timezone(value):
                abort_problem(422, "Invalid value", f"'{key}' must be an IANA timezone name.")
            updates[key] = value
        elif key == _RECAP_ACCOUNTS_KEY:
            # Shape here; ownership below, where there is a session to ask.
            if not isinstance(value, str):
                abort_problem(422, "Invalid value", f"'{key}' must be a string.")
            value = value.strip().lower()
            if value not in ("", _RECAP_ACCOUNTS_ALL) and not all(
                part.strip().isdigit() for part in value.split(",")
            ):
                abort_problem(
                    422,
                    "Invalid value",
                    f"'{key}' must be '', '{_RECAP_ACCOUNTS_ALL}', or player ids "
                    "separated by commas.",
                )
            updates[key] = value
        elif key == _LANGUAGE_KEY:
            from utils.i18n import LOCALES

            if value not in LOCALES:
                abort_problem(422, "Invalid value", f"'{key}' must be one of {', '.join(LOCALES)}.")
            updates[key] = value
        else:
            abort_problem(422, "Unknown setting", f"'{key}' is not a settable field.")

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            if not user:
                return None
            for key, value in updates.items():
                if key == _DM_MIN_VALUE_KEY:
                    _set_config_value(s, user.user_id, key, str(value))
                elif key in (_RECAP_TIMEZONE_KEY, _LANGUAGE_KEY):
                    _set_config_value(s, user.user_id, key, value)
                elif key == _RECAP_ACCOUNTS_KEY:
                    # Naming someone else's account would have the sender look
                    # for it among this user's and find nothing — a recap that
                    # silently stops rather than an error anyone can see. Refuse
                    # it at the point the choice is made instead.
                    if value not in ("", _RECAP_ACCOUNTS_ALL):
                        from services.recap_delivery import (
                            MODE_SOME,
                            format_account_preference,
                            parse_account_preference,
                        )

                        _mode, ids = parse_account_preference(value)
                        owned = set()
                        if ids:
                            owned = {
                                int(pid)
                                for (pid,) in s.query(Player.player_id)
                                .filter(
                                    Player.player_id.in_(ids),
                                    Player.user_id == user.user_id,
                                )
                                .all()
                            }
                        if not ids or any(pid not in owned for pid in ids):
                            abort_problem(
                                422,
                                "Invalid value",
                                f"'{key}' must name only your linked accounts.",
                            )
                        # Canonical form (sorted, deduplicated), so this page
                        # and the Discord picker store the same set the same
                        # way and either can tell "changed" from "same".
                        value = format_account_preference(MODE_SOME, ids)
                    _set_config_value(s, user.user_id, key, value)
                elif (
                    key in _CONFIG_SETTINGS
                    or key in _CONFIG_SETTINGS_DEFAULT_ON
                    or key in _DM_CONFIG_SETTINGS
                    or key == _DM_DELIVERY_ISSUE_KEY
                ):
                    _set_config_bool(s, user.user_id, key, value)
                else:
                    setattr(user, key, value)
            s.commit()
            if "hidden" in body:
                from db.main_accounts import user_changed

                user_changed(user.user_id)
            return _settings_dict(s, user)

    settings = await asyncio.to_thread(_apply)
    if settings is None:
        abort_problem(401, "Not authenticated", "User not found for this session.")
    return private_no_store(jsonify(settings))


@me_bp.patch("/me/players/<int:player_id>")
async def patch_my_player(player_id: int):
    """Toggle one linked account's public visibility (players.hidden) —
    the web equivalent of the bot's `/hideme <account>`."""
    user_id = current_user_id()
    body = await json_body()
    hidden = body.get("hidden")
    if not isinstance(hidden, bool):
        abort_problem(422, "Invalid value", "'hidden' must be a boolean.")

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            if not user:
                return None
            player = (
                s.query(Player)
                .filter(Player.player_id == player_id, Player.user_id == user.user_id)
                .first()
            )
            if not player:
                abort_problem(404, "Player not found", "That account is not linked to you.")
            player.hidden = hidden
            s.commit()
            from db.main_accounts import user_changed

            user_changed(user.user_id)
            return _settings_dict(s, user)

    settings = await asyncio.to_thread(_apply)
    if settings is None:
        abort_problem(401, "Not authenticated", "User not found for this session.")
    return private_no_store(jsonify(settings))


@me_bp.delete("/me/players/<int:player_id>/pinned-model")
async def delete_my_pinned_model(player_id: int):
    """Undo the plugin's "Send Player Model" button: the profile goes back to
    showing the latest outfit instead of the one that was sent.

    Only the pin is cleared. The model file may be the current outfit or one a
    personal best was set in; if it is neither, the ordinary prune removes it.
    Safe to repeat, and fine for an account that has nothing pinned.
    """
    user_id = current_user_id()

    def _apply():
        from db.models import PlayerState

        with db_session() as s:
            user = load_user(s, user_id)
            if not user:
                return False
            player = (
                s.query(Player)
                .filter(Player.player_id == player_id, Player.user_id == user.user_id)
                .first()
            )
            if not player:
                abort_problem(404, "Player not found", "That account is not linked to you.")
            state = s.query(PlayerState).filter(PlayerState.player_id == player_id).first()
            if state is not None and state.pinned_model_fingerprint is not None:
                state.pinned_model_fingerprint = None
                s.commit()
            return True

    if not await asyncio.to_thread(_apply):
        abort_problem(401, "Not authenticated", "User not found for this session.")
    return private_no_store(jsonify({"ok": True}))


@me_bp.put("/me/main-account")
async def put_my_main_account():
    """Pick the account used for the member's Discord nickname and voice time
    points (dev-tracker #47 t504). ``{"player_id": <id> | null}``; null goes
    back to the automatic choice. Only their own, visible accounts."""
    user_id = current_user_id()
    body = await json_body()
    raw = body.get("player_id")
    if raw is not None and (isinstance(raw, bool) or not isinstance(raw, int)):
        abort_problem(422, "Invalid value", "'player_id' must be an account id or null.")

    def _apply():
        from db.main_accounts import set_choice, user_changed

        with db_session() as s:
            user = load_user(s, user_id)
            if not user:
                return None
            result = set_choice(s, user.user_id, raw)
            if result == "not_yours":
                abort_problem(404, "Account not found", "That account is not linked to you.")
            if result == "hidden":
                abort_problem(409, "Account hidden", "Hidden accounts can't be your main account.")
            s.commit()
            user_changed(user.user_id)
            return _settings_dict(s, user)

    settings = await asyncio.to_thread(_apply)
    if settings is None:
        abort_problem(401, "Not authenticated", "User not found for this session.")
    return private_no_store(jsonify(settings))


# --------------------------------------------------------------------------- #
# Clan memberships: leave a clan for good, or take that back (ticket #571).
# The rules live in db/group_opt_outs.py.
# --------------------------------------------------------------------------- #
_OPT_OUT_STATUS = {"not_found": (404, "Not found"), "not_allowed": (409, "Not allowed")}


def _memberships_payload(s, user_id: int) -> dict:
    from db.group_opt_outs import memberships_for_user

    return {"players": memberships_for_user(s, user_id)}


@me_bp.get("/me/group-memberships")
async def get_my_group_memberships():
    """Each linked account, the clans it is in, and the clans it left."""
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            if not user:
                return None
            return _memberships_payload(s, user.user_id)

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(401, "Not authenticated", "User not found for this session.")
    return private_no_store(jsonify(payload))


async def _change_opt_out(player_id: int, group_id: int, leave: bool):
    from db.group_opt_outs import OptOutError, leave_group, rejoin_group

    user_id = current_user_id()

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            if not user:
                return None
            fn = leave_group if leave else rejoin_group
            try:
                fn(s, user_id=user.user_id, player_id=player_id, group_id=group_id)
            except OptOutError as err:
                s.rollback()
                status, title = _OPT_OUT_STATUS.get(err.code, (400, "Bad request"))
                abort_problem(status, title, err.message)
            return _memberships_payload(s, user.user_id)

    payload = await asyncio.to_thread(_apply)
    if payload is None:
        abort_problem(401, "Not authenticated", "User not found for this session.")
    return private_no_store(jsonify(payload))


@me_bp.post("/me/players/<int:player_id>/groups/<int:group_id>/opt-out")
async def opt_out_of_group(player_id: int, group_id: int):
    """Leave a clan and stay out: no roster sync or claim re-adds this account."""
    return await _change_opt_out(player_id, group_id, leave=True)


@me_bp.delete("/me/players/<int:player_id>/groups/<int:group_id>/opt-out")
async def clear_group_opt_out(player_id: int, group_id: int):
    """Take back a leave. The account rejoins at the clan's next roster sync."""
    return await _change_opt_out(player_id, group_id, leave=False)


# --------------------------------------------------------------------------- #
# Nitro-boost group designation — which group a boost on the DropTracker
# Discord supports when the user belongs to more than one group. See
# services/nitro_attribution.py.
# --------------------------------------------------------------------------- #
def _nitro_payload(s, user_id: int) -> dict:
    from db import Group

    gids = user_group_ids(s, user_id)
    names: dict[int, str] = {}
    if gids:
        names = dict(
            s.query(Group.group_id, Group.group_name)
            .filter(Group.group_id.in_(gids))
            .all()
        )
    # Slots the user has placed. A member can boost more than once, and all of
    # their slots credit the one designated group.
    from services.nitro_attribution import get_boost_count_override, get_observed_boost_count

    slots = get_boost_count_override(s, user_id) or get_observed_boost_count(s, user_id) or 1
    return {
        "per_boost_cents": NITRO_BOOST_CENTS,
        "boost_slots": int(slots),
        "monthly_cents": int(slots) * NITRO_BOOST_CENTS,
        "designated_group_id": get_designated_group(s, user_id),
        # What the reconciler would credit right now (designation, else an
        # owned/admin group, else the lowest group_id).
        "effective_group_id": pick_group_for_user(s, user_id),
        "groups": [{"id": gid, "name": names.get(gid) or f"Group {gid}"} for gid in gids],
    }


@me_bp.get("/me/nitro-boost")
async def get_nitro_boost():
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            if not user:
                return None
            return _nitro_payload(s, user_id)

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(401, "Not authenticated", "User not found for this session.")
    return private_no_store(jsonify(payload))


@me_bp.post("/me/nitro-boost")
async def set_nitro_boost():
    """Choose which of your groups a Nitro boost you place on the DropTracker
    Discord supports. Takes effect only while you are actually boosting; a
    single boost only ever credits one group."""
    user_id = current_user_id()
    body = await json_body()
    group_id = body.get("group_id")
    if group_id is not None and (isinstance(group_id, bool) or not isinstance(group_id, int)):
        abort_problem(422, "Invalid value", "'group_id' must be an integer or null.")

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            if not user:
                return None
            if group_id is not None and group_id not in user_group_ids(s, user_id):
                abort_problem(403, "Not a member", "You are not a member of that group.")
            set_designated_group(s, user_id, group_id)
            s.commit()
            return _nitro_payload(s, user_id)

    payload = await asyncio.to_thread(_apply)
    if payload is None:
        abort_problem(401, "Not authenticated", "User not found for this session.")
    return private_no_store(jsonify(payload))


# --------------------------------------------------------------------------- #
# In-game event notification prefs (docs/EVENT_PLUGIN_NOTIFICATIONS_PLAN.md).
# Per-player (RSN) toggles enforced server-side at inbox-delivery time; the
# plugin's own config gates rendering. event_task_progress is deliberately
# absent — it is a client-side toggle only (never a website pref).
# --------------------------------------------------------------------------- #
_EVENT_PREF_LABELS = {
    "event_completion": "Task completions",
    "event_line": "Bingo line completions",
    "event_blackout": "Bingo blackouts",
    "event_board_turn": "Board rolls & moves",
    "event_board_roll_prompt": "Roll-the-dice prompts",
    "event_lead_change": "Lead changes",
    "event_started": "Event started",
    "event_ended": "Event ended",
    # web82a — recurring-schedule events only; silent for continuous ones.
    "event_window_opened": "Scoring window opens",
    "event_window_closed": "Scoring window closes",
    # Not an event type: the routine "Drop processed" chat line. Plugin
    # 6.0.10+ has its own toggle, which overrides this one.
    "drop_confirmation": "Drop processed confirmations",
    # Not an event type: a clan admin's announcement sent in game.
    "clan_announcement": "Clan announcements",
}


def _event_pref_types() -> tuple:
    # Single source of truth for the allowed keys; lazy so unit-test stubs of
    # the services package never break module import.
    from services.plugin_notifications import PLAYER_PREF_TYPES

    return PLAYER_PREF_TYPES


def _prefs_map(row, types) -> dict:
    """Stored row -> {type: enabled}. Only explicit ``false`` disables; absent
    row/keys mean enabled (matches delivery-time semantics)."""
    disabled = set()
    if row is not None:
        try:
            raw = json.loads(row.prefs or "{}")
            disabled = {k for k, v in raw.items() if v is False}
        except (TypeError, ValueError):
            disabled = set()
    return {t: (t not in disabled) for t in types}


def _notification_prefs_payload(s, user: User) -> dict:
    from db import PlayerNotificationPrefs

    types = _event_pref_types()
    players = (
        s.query(Player)
        .filter(Player.user_id == user.user_id)
        .order_by(Player.player_name.asc())
        .all()
    )
    rows = {}
    if players:
        ids = [p.player_id for p in players]
        rows = {
            r.player_id: r
            for r in s.query(PlayerNotificationPrefs)
            .filter(PlayerNotificationPrefs.player_id.in_(ids))
            .all()
        }
    return {
        "types": [{"key": t, "label": _EVENT_PREF_LABELS.get(t, t)} for t in types],
        "players": [
            {"id": p.player_id, "name": p.player_name,
             "prefs": _prefs_map(rows.get(p.player_id), types)}
            for p in players
        ],
    }


@me_bp.get("/me/notification-prefs")
async def get_notification_prefs():
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            return _notification_prefs_payload(s, user) if user else None

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(401, "Not authenticated", "User not found for this session.")
    return private_no_store(jsonify(payload))


@me_bp.put("/me/players/<int:player_id>/notification-prefs")
async def put_player_notification_prefs(player_id: int):
    """Replace one linked account's in-game notification prefs. Body:
    {"prefs": {type: bool, ...}} — unknown types 422; only ``false`` values
    are persisted (absent = enabled, so future types default on)."""
    user_id = current_user_id()
    body = await json_body()
    prefs = body.get("prefs")
    if not isinstance(prefs, dict):
        abort_problem(422, "Invalid value", "'prefs' must be an object of type -> boolean.")
    types = _event_pref_types()
    for key, value in prefs.items():
        if key not in types:
            abort_problem(422, "Unknown type", f"'{key}' is not a configurable notification type.")
        if not isinstance(value, bool):
            abort_problem(422, "Invalid value", f"'{key}' must be a boolean.")

    def _apply():
        from db import PlayerNotificationPrefs

        with db_session() as s:
            user = load_user(s, user_id)
            if not user:
                return None
            player = (
                s.query(Player)
                .filter(Player.player_id == player_id, Player.user_id == user.user_id)
                .first()
            )
            if not player:
                abort_problem(404, "Player not found", "That account is not linked to you.")
            disabled = {k: False for k, v in prefs.items() if v is False}
            row = (
                s.query(PlayerNotificationPrefs)
                .filter(PlayerNotificationPrefs.player_id == player_id)
                .first()
            )
            if row is None:
                row = PlayerNotificationPrefs(player_id=player_id, prefs="{}")
                s.add(row)
            row.prefs = json.dumps(disabled)
            s.commit()
            return _notification_prefs_payload(s, user)

    payload = await asyncio.to_thread(_apply)
    if payload is None:
        abort_problem(401, "Not authenticated", "User not found for this session.")
    return private_no_store(jsonify(payload))
