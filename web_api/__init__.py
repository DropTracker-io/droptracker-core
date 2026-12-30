"""DropTracker Web API v1.

A separate Quart application (recommended port :31325) that backs the first-party
Next.js front-end (droptracker-web). It reuses the existing ORM models and Redis
leaderboard data by import, but is a distinct process with its own connection
pool — the RuneLite intake API on :31323 is never touched.

Implemented surface:
  Public reads (Task 04): leaderboards, profiles, members, search.
  Auth (Task 02):    POST /auth/discord, POST /auth/logout.
  Identity (Task 02/03): GET /me, GET /me/settings, PATCH /me.
  Health/ops (Task 01):  GET /health, GET /ping, GET /metrics, GET /openapi.json.
"""
from __future__ import annotations

import json
import logging
import os
import time

from quart import Quart, jsonify, request

from web_api.common import ProblemException, problem
from web_api.routes.admin import admin_bp
from web_api.routes.announcements import announcements_bp
from web_api.routes.auth import auth_bp
from web_api.routes.api_keys import api_keys_bp
from web_api.routes.discord_relay_admin import discord_relay_admin_bp
from web_api.routes.badges import badges_bp
from web_api.routes.chat import chat_bp
from web_api.routes.config import config_bp
from web_api.routes.data_removal import data_removal_bp
from web_api.routes.dev_tracker import dev_tracker_bp
from web_api.routes.docs import docs_bp
from web_api.routes.embeds import embeds_bp
from web_api.routes.sites import sites_bp
from web_api.routes.page_layouts import page_layouts_bp
from web_api.routes.event_sites import event_sites_bp
from web_api.routes.group_setup import group_setup_bp
from web_api.routes.bot_profile import bot_profile_bp
from web_api.routes.rank_roles import rank_roles_bp
from web_api.routes.notification_footers import notification_footers_bp
from web_api.routes.event_admin import event_admin_bp
from web_api.routes.event_audit import event_audit_bp
from web_api.routes.event_board import event_board_bp
from web_api.routes.event_conquest import event_conquest_bp
from web_api.routes.event_lightning import event_lightning_bp
from web_api.routes.event_banners import event_banners_bp
from web_api.routes.event_discord import event_discord_bp
from web_api.routes.event_layouts import event_layouts_bp
from web_api.routes.event_participants import event_participants_bp
from web_api.routes.event_prizes import event_prizes_bp
from web_api.routes.group_bank import group_bank_bp
from web_api.routes.event_points import event_points_bp
from web_api.routes.event_templates import event_templates_bp
from web_api.routes.event_task_generator import event_task_generator_bp
from web_api.routes.event_task_io import event_task_io_bp
from web_api.routes.events import events_bp
from web_api.routes.file_transfers import file_transfers_bp
from web_api.routes.group_admin import group_admin_bp
from web_api.routes.group_roles import group_roles_bp
from web_api.routes.group_audit import group_audit_bp
from web_api.routes.group_blacklist import group_blacklist_bp
from web_api.routes.submit_cards import submit_cards_bp
from web_api.routes.group_always_list import group_always_list_bp
from web_api.routes.member_messages import member_messages_bp
from web_api.routes.item_values import item_values_bp
from web_api.routes.items import items_bp
from web_api.routes.leaderboards import leaderboards_bp
from web_api.routes.pvp import pvp_bp
from web_api.routes.lootboard import lootboard_bp
from web_api.routes.manual_submissions import manual_submissions_bp
from web_api.routes.me import me_bp
from web_api.routes.meta import meta_bp
from web_api.routes.notification_layouts import notification_layouts_bp
from web_api.routes.hof_layouts import hof_layouts_bp
from web_api.routes.notification_defaults import notification_defaults_bp
from web_api.routes.npcs import npcs_bp
from web_api.routes.paypal_ipn import paypal_ipn_bp
from web_api.routes.personal_bests import personal_bests_bp
from web_api.routes.platform import platform_bp
from web_api.routes.popup_notices import popup_notices_bp
from web_api.routes.feedback import feedback_bp
from web_api.routes.player_claims import player_claims_bp
from web_api.routes.player_clips import player_clips_bp
from web_api.routes.points import points_bp
from web_api.routes.member_confirm import member_confirm_bp
from web_api.routes.guildtracker import guildtracker_bp
from web_api.routes.guildtracker_settings import guildtracker_settings_bp
from web_api.routes.guildtracker_tickets import guildtracker_tickets_bp
from web_api.routes.profiles import profiles_bp
from web_api.routes.player_state import player_state_bp
from web_api.routes.player_overview import player_overview_bp
from web_api.routes.plugin_config import plugin_config_bp
from web_api.routes.realtime import realtime_bp
from web_api.routes.clan_log import clan_log_bp
from web_api.routes.recaps import recaps_bp
from web_api.routes.wrapped import wrapped_bp
from web_api.routes.group_stats import group_stats_bp
from web_api.routes.redirects import redirects_bp
from web_api.routes.status import status_bp
from web_api.routes.community_listings import community_listings_bp
from web_api.routes.resolve import resolve_bp
from web_api.routes.search import search_bp
from web_api.routes.submissions import submissions_bp
from web_api.routes.subscriptions import subscriptions_bp
from web_api.routes.group_notices import group_notices_bp
from web_api.routes.inbox import inbox_bp
from web_api.routes.staff_chats import staff_chats_bp
from web_api.routes.suggestions import suggestions_bp
from web_api.routes.tester_builds import tester_builds_bp
from web_api.routes.plugin_registration import plugin_registration_bp
from web_api.routes.admin_widget import admin_widget_bp
from web_api.routes.feature_flags import feature_flags_bp
from web_api.routes.lootboard_seasons import lootboard_seasons_bp
from web_api.routes.product_analytics import product_analytics_bp
from web_api.routes.tickets import tickets_bp

API_PREFIX = "/api/v1"

_OPENAPI_PATH = os.path.join(os.path.dirname(__file__), "openapi.json")
_START_TIME = time.time()


def _load_openapi() -> dict:
    try:
        with open(_OPENAPI_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {
            "openapi": "3.1.0",
            "info": {"title": "DropTracker Web API v1", "version": "1.0.0"},
            "paths": {},
        }


def create_app() -> Quart:
    # Report which repo files this process loads (scripts/release.py).
    try:
        from utils import loaded_modules

        loaded_modules.start()
    except Exception:
        pass
    app = Quart(__name__)

    # Quart defaults MAX_CONTENT_LENGTH to 16 MiB, which silently 413s the
    # 25 MB file-transfer uploads (web95a). Raise the ceiling to 25 MB plus
    # room for multipart framing; the per-endpoint caps (25 MB transfers,
    # 10 MB proof images) are what actually bound each upload, and they
    # produce a readable error instead of a bare 413.
    app.config["MAX_CONTENT_LENGTH"] = 28 * 1024 * 1024

    logging.getLogger("quart.serving").setLevel(logging.ERROR)
    logging.getLogger("hypercorn.access").disabled = True

    # --- CORS posture: internal-only by default (§ Task 01). The BFF calls this
    # API server-to-server, so no browser CORS is needed. Enable only if an
    # explicit origin allowlist is configured. ---
    origins = [o.strip() for o in os.getenv("WEB_API_CORS_ORIGINS", "").split(",") if o.strip()]
    if origins:
        try:
            from quart_cors import cors

            app = cors(app, allow_origin=origins, allow_credentials=True)
        except Exception:
            logging.getLogger(__name__).warning("quart_cors unavailable; CORS not enabled")

    openapi_doc = _load_openapi()

    @app.get(f"{API_PREFIX}/health")
    async def health():
        return jsonify({"status": "ok", "service": "web-api-v1"})

    @app.get(f"{API_PREFIX}/ping")
    async def ping():
        return jsonify({"pong": True})

    @app.get(f"{API_PREFIX}/metrics")
    async def metrics():
        return jsonify(
            {
                "service": "web-api-v1",
                "uptime_seconds": int(time.time() - _START_TIME),
                "pid": os.getpid(),
            }
        )

    @app.get(f"{API_PREFIX}/openapi.json")
    async def openapi():
        return jsonify(openapi_doc)

    # --- Scoped-session hygiene (idle-transaction safety net) ---
    # Routes here use the `db_session()` context manager, but shared service /
    # util helpers (e.g. services.points) fall back to the module-level *scoped*
    # session when no session is passed. In an async app that scoped session is
    # thread-local to the event-loop thread, so a helper that issues a read
    # (autobegin) without committing/rolling back leaves an idle transaction — and
    # its connection checked out — for the life of the worker. Clearing it after
    # every request bounds any such leak to a single request. (2026-07-15
    # incident: a webapi worker held a MetaData lock on `web_events` for ~1.7h.)
    from db import session as _scoped_session

    @app.teardown_appcontext
    async def _release_scoped_session(_exc=None):
        try:
            _scoped_session.remove()
        except Exception:
            pass

    # --- Error handling ---
    @app.errorhandler(ProblemException)
    async def _handle_problem(e: ProblemException):
        return e.to_response()

    @app.errorhandler(404)
    async def _not_found(_e):
        return problem(404, "Resource not found")

    @app.errorhandler(405)
    async def _method_not_allowed(_e):
        return problem(405, "Method not allowed")

    @app.errorhandler(413)
    async def _payload_too_large(_e):
        # Quart's own MAX_CONTENT_LENGTH ceiling, hit before any route sees the
        # body — so the upload endpoints' friendlier per-file caps never run.
        # Answer in the same RFC-7807 shape as everything else rather than
        # Quart's HTML page, which the BFF cannot parse.
        return problem(
            413,
            "Request too large",
            "The upload exceeded the maximum request size.",
        )

    @app.errorhandler(500)
    async def _server_error(_e):
        return problem(500, "Internal server error")

    # --- Blueprints ---
    app.register_blueprint(admin_bp, url_prefix=API_PREFIX)
    app.register_blueprint(plugin_config_bp, url_prefix=API_PREFIX)
    app.register_blueprint(announcements_bp, url_prefix=API_PREFIX)
    app.register_blueprint(auth_bp, url_prefix=API_PREFIX)
    app.register_blueprint(data_removal_bp, url_prefix=API_PREFIX)
    app.register_blueprint(api_keys_bp, url_prefix=API_PREFIX)
    app.register_blueprint(discord_relay_admin_bp, url_prefix=API_PREFIX)
    app.register_blueprint(badges_bp, url_prefix=API_PREFIX)
    app.register_blueprint(chat_bp, url_prefix=API_PREFIX)
    app.register_blueprint(config_bp, url_prefix=API_PREFIX)
    app.register_blueprint(dev_tracker_bp, url_prefix=API_PREFIX)
    app.register_blueprint(docs_bp, url_prefix=API_PREFIX)
    app.register_blueprint(embeds_bp, url_prefix=API_PREFIX)
    app.register_blueprint(sites_bp, url_prefix=API_PREFIX)
    app.register_blueprint(page_layouts_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_sites_bp, url_prefix=API_PREFIX)
    app.register_blueprint(group_setup_bp, url_prefix=API_PREFIX)
    app.register_blueprint(bot_profile_bp, url_prefix=API_PREFIX)
    app.register_blueprint(rank_roles_bp, url_prefix=API_PREFIX)
    app.register_blueprint(notification_footers_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_admin_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_audit_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_board_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_conquest_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_lightning_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_banners_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_discord_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_layouts_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_participants_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_prizes_bp, url_prefix=API_PREFIX)
    app.register_blueprint(group_bank_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_points_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_templates_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_task_generator_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_task_io_bp, url_prefix=API_PREFIX)
    app.register_blueprint(events_bp, url_prefix=API_PREFIX)
    app.register_blueprint(file_transfers_bp, url_prefix=API_PREFIX)
    app.register_blueprint(group_admin_bp, url_prefix=API_PREFIX)
    app.register_blueprint(group_roles_bp, url_prefix=API_PREFIX)
    app.register_blueprint(group_audit_bp, url_prefix=API_PREFIX)
    app.register_blueprint(group_blacklist_bp, url_prefix=API_PREFIX)
    app.register_blueprint(submit_cards_bp, url_prefix=API_PREFIX)
    app.register_blueprint(group_always_list_bp, url_prefix=API_PREFIX)
    app.register_blueprint(member_messages_bp, url_prefix=API_PREFIX)
    app.register_blueprint(item_values_bp, url_prefix=API_PREFIX)
    app.register_blueprint(items_bp, url_prefix=API_PREFIX)
    app.register_blueprint(lootboard_bp, url_prefix=API_PREFIX)
    app.register_blueprint(manual_submissions_bp, url_prefix=API_PREFIX)
    app.register_blueprint(me_bp, url_prefix=API_PREFIX)
    app.register_blueprint(player_clips_bp, url_prefix=API_PREFIX)
    app.register_blueprint(meta_bp, url_prefix=API_PREFIX)
    app.register_blueprint(notification_layouts_bp, url_prefix=API_PREFIX)
    app.register_blueprint(hof_layouts_bp, url_prefix=API_PREFIX)
    app.register_blueprint(notification_defaults_bp, url_prefix=API_PREFIX)
    app.register_blueprint(npcs_bp, url_prefix=API_PREFIX)
    app.register_blueprint(paypal_ipn_bp, url_prefix=API_PREFIX)
    app.register_blueprint(leaderboards_bp, url_prefix=API_PREFIX)
    app.register_blueprint(pvp_bp, url_prefix=API_PREFIX)
    app.register_blueprint(personal_bests_bp, url_prefix=API_PREFIX)
    app.register_blueprint(platform_bp, url_prefix=API_PREFIX)
    app.register_blueprint(player_claims_bp, url_prefix=API_PREFIX)
    app.register_blueprint(points_bp, url_prefix=API_PREFIX)
    app.register_blueprint(member_confirm_bp, url_prefix=API_PREFIX)
    app.register_blueprint(guildtracker_bp, url_prefix=API_PREFIX)
    app.register_blueprint(guildtracker_settings_bp, url_prefix=API_PREFIX)
    app.register_blueprint(guildtracker_tickets_bp, url_prefix=API_PREFIX)
    app.register_blueprint(profiles_bp, url_prefix=API_PREFIX)
    app.register_blueprint(clan_log_bp, url_prefix=API_PREFIX)
    app.register_blueprint(player_state_bp, url_prefix=API_PREFIX)
    app.register_blueprint(player_overview_bp, url_prefix=API_PREFIX)
    app.register_blueprint(recaps_bp, url_prefix=API_PREFIX)
    app.register_blueprint(wrapped_bp, url_prefix=API_PREFIX)
    app.register_blueprint(group_stats_bp, url_prefix=API_PREFIX)
    app.register_blueprint(redirects_bp, url_prefix=API_PREFIX)
    app.register_blueprint(status_bp, url_prefix=API_PREFIX)
    app.register_blueprint(community_listings_bp, url_prefix=API_PREFIX)
    app.register_blueprint(resolve_bp, url_prefix=API_PREFIX)
    app.register_blueprint(search_bp, url_prefix=API_PREFIX)
    app.register_blueprint(realtime_bp, url_prefix=API_PREFIX)
    app.register_blueprint(submissions_bp, url_prefix=API_PREFIX)
    app.register_blueprint(subscriptions_bp, url_prefix=API_PREFIX)
    app.register_blueprint(suggestions_bp, url_prefix=API_PREFIX)
    app.register_blueprint(tickets_bp, url_prefix=API_PREFIX)
    app.register_blueprint(inbox_bp, url_prefix=API_PREFIX)
    app.register_blueprint(staff_chats_bp, url_prefix=API_PREFIX)
    app.register_blueprint(group_notices_bp, url_prefix=API_PREFIX)
    app.register_blueprint(popup_notices_bp, url_prefix=API_PREFIX)
    app.register_blueprint(feedback_bp, url_prefix=API_PREFIX)
    app.register_blueprint(tester_builds_bp, url_prefix=API_PREFIX)
    app.register_blueprint(plugin_registration_bp, url_prefix=API_PREFIX)
    app.register_blueprint(admin_widget_bp, url_prefix=API_PREFIX)
    app.register_blueprint(feature_flags_bp, url_prefix=API_PREFIX)
    app.register_blueprint(lootboard_seasons_bp, url_prefix=API_PREFIX)
    app.register_blueprint(product_analytics_bp, url_prefix=API_PREFIX)

    return app


__all__ = ["create_app"]
