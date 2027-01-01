"""
Test bootstrap: sets environment variables and stubs heavy modules in sys.modules
BEFORE any app code is imported, so tests can run without a live DB/Redis/Discord.
"""

import os
import sys
from unittest.mock import AsyncMock, MagicMock, NonCallableMock

import _pytest.monkeypatch as _pytest_monkeypatch
import pytest

# ── Environment variables (must come before any app imports) ──────────────────
os.environ.setdefault("DB_USER", "test_user")
os.environ.setdefault("DB_PASS", "test_pass")
os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_NAME", "test_data")
os.environ.setdefault("DISCORD_MESSAGE_FOOTER", "DropTracker | droptracker.io")
os.environ.setdefault("BOT_TOKEN", "fake-bot-token")
os.environ.setdefault("DEV_TOKEN", "fake-dev-token")
os.environ.setdefault("WOM_API_KEY", "fake-wom-key")
os.environ.setdefault("ENCRYPTION_KEY", "fake-enc-key")
os.environ.setdefault("STATE", "dev")
os.environ.setdefault("API_PORT", "31323")
os.environ.setdefault("WEBHOOK_TOKEN", "fake-webhook-token")
os.environ.setdefault("XF_KEY", "fake-xf-key")
# The suite must not inherit the box's storage backend: load_dotenv() (called
# at import by several real modules) never overrides existing vars, so this
# pins unit tests to local-filesystem mode whatever the prod .env says.
# B2-mode tests opt in with monkeypatch.setenv.
os.environ.setdefault("IMG_B2_OFFLOAD", "false")

# ── Stub heavy modules BEFORE any test module imports them ────────────────────
# These modules either connect to DB/Redis at import time or are very large;
# replacing them with MagicMock prevents import failures in unit tests.
_STUBS = [
    # Database layer
    "db.ops",
    "db.app_logger",
    "db.clan_sync",
    "db.group_creation",
    "db.xf",
    "db.xf.recent_submissions",
    "db.xf.upgrades",
    # API core (creates loggers/metrics at import)
    "api.core",
    "api.services",
    "api.services.metrics",
    # Redis
    "utils.redis",
    # External APIs
    "utils.wiseoldman",
    "utils.ge_value",
    "utils.download",
    "utils.logger",
    # NOTE: utils.video_storage is deliberately NOT stubbed. It is pure (stdlib
    # + the stubbed utils.b2_storage above), and tests/test_video_storage.py
    # asserts on its real key-building and path-traversal behaviour.
    "utils.b2_storage",
    "utils.messages",
    "utils.encrypter",
    "utils.patreon",
    "utils.cloudflare_update",
    "utils.github",
    "osrs_api",
    # Service layer
    "services",
    "services.redis_updates",
    "services.points",
    "services.nitro_attribution",
    "services.submission_status",
    "services.seasonal_state",
    "services.event_types",
    "services.item_totals",
    "services.notification_service",
    "services.hall_of_fame",
    "services.message_handler",
    "services.channel_names",
    "services.components",
    "services.entry_modifier",
    "services.user_context",
    "services.group_poll",
    "services.ticket_system",
    "services.video_worker",
    "services.wiki",
    "services.xf_services",
    "services.bot_state",
    # SOTW/BOTW competition kinds (web105a). services.competition itself is
    # pure/stdlib and some tests swap the real module in; the stub keeps
    # route modules importable for everything else.
    "services.competition",
    "services.competition_setup",
    "services.competition_wom",
    # Discord library
    "interactions",
    # Monitor / systemd integration
    "monitor",
    "monitor.sdnotifier",
]

# ── The real ORM models ───────────────────────────────────────────────────────
# `db` is registered as a real package (its true __path__) WITHOUT running
# db/__init__.py, which pulls in db.ops (Discord, Redis). Every `db.*`
# submodule then imports for real, and `db.models` is the real model registry:
# a new model or column needs no stub, and a test can no longer pass against a
# name the code base doesn't have. Importing the models never touches a
# database (engines connect lazily); the session factories are swapped for
# mocks below so nothing in the unit suite can reach one either.
import types as _types
from pathlib import Path as _Path

_REPO = _Path(__file__).resolve().parent.parent
if "db" not in sys.modules:
    _db_pkg = _types.ModuleType("db")
    _db_pkg.__path__ = [str(_REPO / "db")]
    _db_pkg.__file__ = str(_REPO / "db" / "__init__.py")
    sys.modules["db"] = _db_pkg

import db.models.base as _real_base  # noqa: E402

# Unit tests get mock sessions, exactly as before the models were real. The
# real engines stay (lazy, never connected) so model modules import cleanly.
_mock_session = MagicMock(name="db.session")
_mock_Session = MagicMock(name="db.Session", return_value=_mock_session)
_mock_xf_Session = MagicMock(name="db.XenforoSession")


def _mock_db_session():
    import contextlib

    @contextlib.contextmanager
    def _cm():
        yield _mock_Session()

    return _cm()


for _name, _value in (("Session", _mock_Session), ("session", _mock_session),
                      ("XenforoSession", _mock_xf_Session), ("db_session", _mock_db_session),
                      ("get_fresh_session", _mock_Session),
                      ("get_fresh_xenforo_session", _mock_xf_Session)):
    setattr(_real_base, _name, _value)

import db.models as _real_models  # noqa: E402

for _name in ("Session", "session", "XenforoSession", "db_session"):
    if hasattr(_real_models, _name):
        setattr(_real_models, _name, getattr(_real_base, _name))

# What db/__init__.py would export: the models and the session surface.
for _name in dir(_real_models):
    if not _name.startswith("_"):
        setattr(sys.modules["db"], _name, getattr(_real_models, _name))
sys.modules["db"].models = _real_models
sys.modules["db"].engine = _real_base.engine
sys.modules["db"].xenforo_engine = _real_base.xenforo_engine

for _stub_name in _STUBS:
    if _stub_name not in sys.modules:
        sys.modules[_stub_name] = MagicMock()
    _parent, _, _leaf = _stub_name.rpartition(".")
    if _parent == "db":
        setattr(sys.modules["db"], _leaf, sys.modules[_stub_name])
sys.modules["db"].get_xf_option = sys.modules["db.ops"].get_xf_option

# ── Real modules that live under stubbed packages ─────────────────────────────
# Only `services` is still a stub package, so its pure modules are loaded by
# file path under their dotted names. (`db.*` needs none of this any more:
# `db` is a real package above, so its submodules import normally.)
import importlib.util as _importlib_util

# services/notification_text.py — message text + footer resolution. Module
# imports are stdlib-only (DB, entitlement and formatting imports are lazy), so
# load the real module: the notification senders call it on every send, and a
# MagicMock there would turn every message text into a mock.
_NOTIFICATION_TEXT_PATH = _Path(__file__).resolve().parent.parent / "services" / "notification_text.py"
if "services.notification_text" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.notification_text", _NOTIFICATION_TEXT_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.notification_text"] = _mod
    _spec.loader.exec_module(_mod)
    sys.modules["services"].notification_text = _mod

# services/event_effort.py — the Bingo EHB scoring core. Pure by design
# (stdlib-only module imports, injected lookups), so load the real module: the
# effort tests assert on its relevance/EHB decisions directly.
_EFFORT_PATH = _Path(__file__).resolve().parent.parent / "services" / "event_effort.py"
if "services.event_effort" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.event_effort", _EFFORT_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.event_effort"] = _mod
    _spec.loader.exec_module(_mod)

# services/event_skill_effort.py — skilling effort's read side. Its database
# imports are all inside functions, so the real module loads here too.
_SKILL_EFFORT_PATH = _Path(__file__).resolve().parent.parent / "services" / "event_skill_effort.py"
if "services.event_skill_effort" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.event_skill_effort", _SKILL_EFFORT_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.event_skill_effort"] = _mod
    _spec.loader.exec_module(_mod)

# services/task_generator.py — the event "Fill for me" core. Pure by design
# (stdlib-only, catalog injected), so load the real module: the generator
# tests assert on its sizing and selection decisions directly.
_TASK_GEN_PATH = _Path(__file__).resolve().parent.parent / "services" / "task_generator.py"
if "services.task_generator" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.task_generator", _TASK_GEN_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.task_generator"] = _mod
    _spec.loader.exec_module(_mod)
    # ``from services import task_generator`` (the routes' lazy import) reads
    # the attribute off the stub package, not sys.modules.
    setattr(sys.modules["services"], "task_generator", _mod)

# services/group_bank.py — the clan bank's pure rules (signs, amount limits,
# status moves, summary roll-ups). stdlib-only, so load the real module: the
# bank route tests depend on its decisions, not a MagicMock's.
_GROUP_BANK_PATH = _Path(__file__).resolve().parent.parent / "services" / "group_bank.py"
if "services.group_bank" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.group_bank", _GROUP_BANK_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.group_bank"] = _mod
    _spec.loader.exec_module(_mod)
    setattr(sys.modules["services"], "group_bank", _mod)

# services/event_bank.py — buy-ins in the clan bank (suggestion #312).
# stdlib-only at import (DB models are lazy), so load the real module.
_EVENT_BANK_PATH = _Path(__file__).resolve().parent.parent / "services" / "event_bank.py"
if "services.event_bank" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.event_bank", _EVENT_BANK_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.event_bank"] = _mod
    _spec.loader.exec_module(_mod)
    setattr(sys.modules["services"], "event_bank", _mod)

# services/group_bank_discord.py — clan bank activity posts and board
# (suggestion #230). stdlib-only at import (DB, Redis, Discord are lazy), so
# load the real module: the embed wording and post rules are what's tested.
_GROUP_BANK_DISCORD_PATH = _Path(__file__).resolve().parent.parent / "services" / "group_bank_discord.py"
if "services.group_bank_discord" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location(
        "services.group_bank_discord", _GROUP_BANK_DISCORD_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.group_bank_discord"] = _mod
    _spec.loader.exec_module(_mod)
    setattr(sys.modules["services"], "group_bank_discord", _mod)

# services/bot_profile.py — custom bot profile rules (validation, diffing, the
# PATCH payload). stdlib-only at import (Pillow, DB and Discord are lazy), so
# load the real module: what it sends Discord is the thing worth testing.
_BOT_PROFILE_PATH = _Path(__file__).resolve().parent.parent / "services" / "bot_profile.py"
if "services.bot_profile" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.bot_profile", _BOT_PROFILE_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.bot_profile"] = _mod
    _spec.loader.exec_module(_mod)
    setattr(sys.modules["services"], "bot_profile", _mod)

# services/activity_launch_core.py — the Discord Activity launcher's pure half
# (deliberately free of any `interactions` import; db access is lazy). web_api's
# /events/by-channel deep-link fallback calls pick_channel_event, so the route
# tests need the real ranking rather than a MagicMock.
_ALC_PATH = _Path(__file__).resolve().parent.parent / "services" / "activity_launch_core.py"
if "services.activity_launch_core" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.activity_launch_core", _ALC_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.activity_launch_core"] = _mod
    _spec.loader.exec_module(_mod)

# services/discord_relay_core.py + services/discord_relay.py — the Discord
# delivery relay (web153a). Every send site that a relay may take over
# lazy-imports ``services.discord_relay.fetch_channel`` (and the web API's
# desired-state writers ``relay_owned_guild_ids``), so a MagicMock there would
# break every Discord-path test. Both modules import only stdlib + the core at
# module level; the real ones are loaded with routing pinned to "no active
# integrations", which makes ``fetch_channel`` exactly ``bot.fetch_channel`` —
# the behaviour those tests were written against. tests/unit/test_discord_relay.py
# loads its own copies to exercise the relay itself.
for _name in ("discord_relay_core", "discord_relay"):
    _full = f"services.{_name}"
    if _full not in sys.modules:
        _spec = _importlib_util.spec_from_file_location(
            _full, _Path(__file__).resolve().parent.parent / "services" / f"{_name}.py")
        _mod = _importlib_util.module_from_spec(_spec)
        sys.modules[_full] = _mod
        _spec.loader.exec_module(_mod)
        setattr(sys.modules["services"], _name, _mod)
sys.modules["services.discord_relay"].routes = lambda force=False: {}
sys.modules["services.discord_relay"].relay_owned_guild_ids = lambda session, feature="events": set()

# combined_notifications, event_server_roles and boardgame_engine — pure at
# import. The notification sender, team-channel pass and board route import them lazily;
# without this they resolved only if an earlier test file had registered them,
# so those tests passed or failed by run order.
for _name in ("combined_notifications", "event_server_roles", "boardgame_engine"):
    _full = f"services.{_name}"
    if _full not in sys.modules:
        _spec = _importlib_util.spec_from_file_location(
            _full, _Path(__file__).resolve().parent.parent / "services" / f"{_name}.py")
        _mod = _importlib_util.module_from_spec(_spec)
        sys.modules[_full] = _mod
        _spec.loader.exec_module(_mod)
        setattr(sys.modules["services"], _name, _mod)

# services/channel_name_render.py — the pure half of the vc_to_display_* voice
# channel counters (same shape as activity_launch_core: no `interactions`
# import, no DB access). The counter tests assert on its channel-id parsing and
# its name rendering directly, so they must run against the real module rather
# than the ``services.channel_names`` stub.
_CHANNEL_NAME_RENDER_PATH = _Path(__file__).resolve().parent.parent / "services" / "channel_name_render.py"
if "services.channel_name_render" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.channel_name_render", _CHANNEL_NAME_RENDER_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.channel_name_render"] = _mod
    _spec.loader.exec_module(_mod)

# services/ca_tiers.py — Combat Achievement tier thresholds + progress maths.
# stdlib-only imports (osrs_api is imported lazily inside the fetch), so load
# the real module: the CA notification tests assert on its tier decisions.
_CA_TIERS_PATH = _Path(__file__).resolve().parent.parent / "services" / "ca_tiers.py"
if "services.ca_tiers" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.ca_tiers", _CA_TIERS_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.ca_tiers"] = _mod
    _spec.loader.exec_module(_mod)

# services/event_buyins.py — the buy-in <-> roster invariant (web71a). Same
# shape (stdlib-only module imports, lazy db) and MUST be registered before
# services.event_signup, which imports it at module level.
_BUYINS_PATH = _Path(__file__).resolve().parent.parent / "services" / "event_buyins.py"
if "services.event_buyins" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.event_buyins", _BUYINS_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.event_buyins"] = _mod
    _spec.loader.exec_module(_mod)

# services/plugin_manifest.py — assembly + versioning of the manifest served to
# plugin clients. Stdlib-only by design (sections are duck-typed, the ORM model
# is never imported), so load the real module and assert on it directly.
_PLUGIN_MANIFEST_PATH = _Path(__file__).resolve().parent.parent / "services" / "plugin_manifest.py"
if "services.plugin_manifest" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.plugin_manifest", _PLUGIN_MANIFEST_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.plugin_manifest"] = _mod
    _spec.loader.exec_module(_mod)

# services/component_layout.py — validation + rendering of group-authored V2
# layouts. Stdlib-only at import time (the placeholder helper is imported
# lazily), so the real module loads under the stubbed packages.
_COMPONENT_LAYOUT_PATH = _Path(__file__).resolve().parent.parent / "services" / "component_layout.py"
if "services.component_layout" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.component_layout", _COMPONENT_LAYOUT_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.component_layout"] = _mod
    _spec.loader.exec_module(_mod)

# services/hof_layout.py — the Hall of Fame layout DSL. Pure (it renders from
# already-formatted values and imports only component_layout, loaded above).
_HOF_LAYOUT_PATH = _Path(__file__).resolve().parent.parent / "services" / "hof_layout.py"
if "services.hof_layout" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.hof_layout", _HOF_LAYOUT_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.hof_layout"] = _mod
    _spec.loader.exec_module(_mod)

# services/rank_milestones.py — the hiscores-rank crossing logic. Pure at
# import time (WOM/DB/Redis access is lazy inside functions), and its
# seed/crossing decisions are exactly what the tests must exercise for real.
_RANK_MILESTONES_PATH = _Path(__file__).resolve().parent.parent / "services" / "rank_milestones.py"
if "services.rank_milestones" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.rank_milestones", _RANK_MILESTONES_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.rank_milestones"] = _mod
    _spec.loader.exec_module(_mod)

# services/pb_components.py — the Components V2 personal best layout. Pure
# dict-building with no gateway or DB, so load the real module.
_PB_COMPONENTS_PATH = _Path(__file__).resolve().parent.parent / "services" / "pb_components.py"
if "services.pb_components" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.pb_components", _PB_COMPONENTS_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.pb_components"] = _mod
    _spec.loader.exec_module(_mod)

# services/player_model.py — validation/storage of uploaded character models.
# Stdlib-only; the tests assert on its rejection of malformed GLB containers and
# path-traversal fingerprints.
_PLAYER_MODEL_PATH = _Path(__file__).resolve().parent.parent / "services" / "player_model.py"
if "services.player_model" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.player_model", _PLAYER_MODEL_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.player_model"] = _mod
    _spec.loader.exec_module(_mod)

# services/gear_image.py — render paths/keys for the character images. Imports
# stdlib + the real services.player_model just loaded above; player_avatar's
# B2 branch resolves its render key through it, so it must be real too.
_GEAR_IMAGE_PATH = _Path(__file__).resolve().parent.parent / "services" / "gear_image.py"
if "services.gear_image" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.gear_image", _GEAR_IMAGE_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.gear_image"] = _mod
    _spec.loader.exec_module(_mod)

# services/player_avatar.py — geometry of the torso-up avatar crop. Imports only
# stdlib at module level (Pillow and numpy are pulled in inside the functions),
# so the real module loads here and the tests can assert on the crop it picks
# for a figure holding a weapon overhead.
_PLAYER_AVATAR_PATH = _Path(__file__).resolve().parent.parent / "services" / "player_avatar.py"
if "services.player_avatar" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.player_avatar", _PLAYER_AVATAR_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.player_avatar"] = _mod
    _spec.loader.exec_module(_mod)

# services/loadout.py — decoding of the PB gear/inventory wire format.
# Stdlib-only; the tests assert on its handling of malformed client input.
_LOADOUT_PATH = _Path(__file__).resolve().parent.parent / "services" / "loadout.py"
if "services.loadout" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.loadout", _LOADOUT_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.loadout"] = _mod
    _spec.loader.exec_module(_mod)

# services/group_loot_totals.py — the one reader of the lootboard's published
# group total. Stdlib-only at import time (utils.redis is imported lazily inside
# the function, and the connection is injectable), so load the real module: the
# voice-channel counter tests assert on its missing-board handling.
_GROUP_LOOT_TOTALS_PATH = _Path(__file__).resolve().parent.parent / "services" / "group_loot_totals.py"
if "services.group_loot_totals" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.group_loot_totals", _GROUP_LOOT_TOTALS_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.group_loot_totals"] = _mod
    _spec.loader.exec_module(_mod)

# services/state_sync.py — snapshot parsing/decoding/diffing. Stdlib-only and
# free of DB access by design, so load the real module: the sync tests assert on
# its hostile-input handling and diff rules directly.
_STATE_SYNC_PATH = _Path(__file__).resolve().parent.parent / "services" / "state_sync.py"
if "services.state_sync" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.state_sync", _STATE_SYNC_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.state_sync"] = _mod
    _spec.loader.exec_module(_mod)

# services/status_metrics.py — the #status channel counters. Stdlib-only module
# imports (Redis access is lazy and injectable), so load the real module: the
# status tests assert on window sums / heartbeats with a fake Redis.
_STATUS_METRICS_PATH = _Path(__file__).resolve().parent.parent / "services" / "status_metrics.py"
if "services.status_metrics" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.status_metrics", _STATUS_METRICS_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.status_metrics"] = _mod
    _spec.loader.exec_module(_mod)

# services/bot_presence.py — the homepage bot card's figures. Same contract as
# status_metrics.
_BOT_PRESENCE_PATH = _Path(__file__).resolve().parent.parent / "services" / "bot_presence.py"
if "services.bot_presence" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.bot_presence", _BOT_PRESENCE_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.bot_presence"] = _mod
    _spec.loader.exec_module(_mod)

# services/split_observer.py — TEMP split-source observation counters. Stdlib-
# only module imports (Redis access is lazy and injectable), same contract as
# status_metrics; its tests assert counters/bucketing against a fake Redis.
_SPLIT_OBSERVER_PATH = _Path(__file__).resolve().parent.parent / "services" / "split_observer.py"
if "services.split_observer" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.split_observer", _SPLIT_OBSERVER_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.split_observer"] = _mod
    _spec.loader.exec_module(_mod)

# services/group_sync_gate.py — the scheduling half of the hourly WOM
# membership sync (same shape as channel_name_render: no `interactions` import,
# no DB access). The tests drive the round ordering directly, so they need the
# real module rather than the ``services`` stub.
_GROUP_SYNC_GATE_PATH = _Path(__file__).resolve().parent.parent / "services" / "group_sync_gate.py"
if "services.group_sync_gate" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.group_sync_gate", _GROUP_SYNC_GATE_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.group_sync_gate"] = _mod
    _spec.loader.exec_module(_mod)

# services/channel_cache.py — the guild channel-cache shaper plus the
# on-demand refresh request (stdlib-only). web_api.routes.event_discord now
# imports the refresh key from it at module level, so it must resolve here.
_CHANNEL_CACHE_PATH = _Path(__file__).resolve().parent.parent / "services" / "channel_cache.py"
if "services.channel_cache" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.channel_cache", _CHANNEL_CACHE_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.channel_cache"] = _mod
    _spec.loader.exec_module(_mod)

# services/suggestion_naming.py — forum thread names carrying the suggestion id
# (stdlib-only). discord_outbox and suggestion_sync import it, so it must
# resolve here instead of falling through to the ``services`` stub.
_SUGGESTION_NAMING_PATH = _Path(__file__).resolve().parent.parent / "services" / "suggestion_naming.py"
if "services.suggestion_naming" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.suggestion_naming", _SUGGESTION_NAMING_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.suggestion_naming"] = _mod
    _spec.loader.exec_module(_mod)

# services/status_channel.py — the #status card renderers. Module imports are
# stdlib + the stubbed db.app_logger; interactions is lazy-imported inside the
# builders, so tests can substitute fake component classes.
_STATUS_CHANNEL_PATH = _Path(__file__).resolve().parent.parent / "services" / "status_channel.py"
if "services.status_channel" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.status_channel", _STATUS_CHANNEL_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.status_channel"] = _mod
    _spec.loader.exec_module(_mod)

# services/event_signup.py — the shared sign-up rules (web70a's window gate
# among them), imported lazily by the web routes and the bot. Module imports
# are stdlib-only by design (DB models are lazy-imported inside functions), so
# load the real thing rather than a MagicMock: the route tests assert on its
# decisions.
_SIGNUP_PATH = _Path(__file__).resolve().parent.parent / "services" / "event_signup.py"
if "services.event_signup" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.event_signup", _SIGNUP_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.event_signup"] = _mod
    _spec.loader.exec_module(_mod)

# services/event_prizes.py (web52a; moved out of web_api/ 2026-08-17 so bot
# and worker processes can read the pot without importing the web_api
# package). Stdlib-only at import time; the prize routes import it at module
# top, so the real thing must be present before route tests collect.
_PRIZES_PATH = _Path(__file__).resolve().parent.parent / "services" / "event_prizes.py"
if "services.event_prizes" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.event_prizes", _PRIZES_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.event_prizes"] = _mod
    _spec.loader.exec_module(_mod)

# services/chat.py (web96a) — the threaded-messaging domain layer. Same shape
# again: stdlib-only module imports, every DB/Redis/web_api touch lazy inside a
# function. The chat routes and the invite flow both delegate their access
# decisions to it, so tests must exercise the real thing.
#
# NOTE the extra `setattr` on the stubbed parent package: `import services.chat
# as chat` binds the name via `getattr(services, "chat")`, and a MagicMock
# happily invents that attribute — so registering sys.modules alone hands the
# test a mock and every assertion silently passes against it.
_CHAT_PATH = _Path(__file__).resolve().parent.parent / "services" / "chat.py"
if "services.chat" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location("services.chat", _CHAT_PATH)
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.chat"] = _mod
    _spec.loader.exec_module(_mod)
    setattr(sys.modules["services"], "chat", _mod)

# services/inbox.py + staff_dm.py + group_notices.py + ticket_transcripts.py
# (web102a) — the support-widget read state, staff-DM relay half, group-notice
# state machine, and the transcript mirror's echo firewall. Same lazy-import
# contract (DB/Redis inside functions); ticket_transcripts' module-level
# db.models import resolves against the stub, which is fine — its pure parts
# (_is_web_relay, marker regex) are what the tests drive.
#
# web103a adds chat_delivery: same contract again (the outbox/roster queries
# all live inside functions).
for _name in ("inbox", "staff_dm", "group_notices", "ticket_transcripts",
              "chat_delivery"):
    _mod_key = f"services.{_name}"
    if _mod_key not in sys.modules:
        _path = _Path(__file__).resolve().parent.parent / "services" / f"{_name}.py"
        _spec = _importlib_util.spec_from_file_location(_mod_key, _path)
        _mod = _importlib_util.module_from_spec(_spec)
        sys.modules[_mod_key] = _mod
        _spec.loader.exec_module(_mod)
        setattr(sys.modules["services"], _name, _mod)

# services/event_invites.py (web96a) — clan-vs-clan challenge notifications.
# Imports services.chat lazily, so it must be registered after it.
_INVITES_PATH = _Path(__file__).resolve().parent.parent / "services" / "event_invites.py"
if "services.event_invites" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location(
        "services.event_invites", _INVITES_PATH
    )
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.event_invites"] = _mod
    _spec.loader.exec_module(_mod)
    setattr(sys.modules["services"], "event_invites", _mod)

# services/clan_chat_bridge.py — the two-way chat bridge. Stdlib-only at import
# time by contract (redis/db/discord are lazy-imported inside the functions), and
# the clan_chat intake reaches into it for the loop guard `is_bridge_echo` — a
# MagicMock would answer every echo check truthy and hide the guard entirely.
_BRIDGE_PATH = _Path(__file__).resolve().parent.parent / "services" / "clan_chat_bridge.py"
if "services.clan_chat_bridge" not in sys.modules:
    _spec = _importlib_util.spec_from_file_location(
        "services.clan_chat_bridge", _BRIDGE_PATH
    )
    _mod = _importlib_util.module_from_spec(_spec)
    sys.modules["services.clan_chat_bridge"] = _mod
    _spec.loader.exec_module(_mod)
    setattr(sys.modules["services"], "clan_chat_bridge", _mod)

# ── SQLAlchemy column expression stub ─────────────────────────────────────────
# Real SQLAlchemy column attributes implement comparison operators to return
# BinaryExpression objects.  When tests do `Model.date_added > cutoff`,
# Python would otherwise try datetime.__lt__(MagicMock) which raises TypeError.
class _ColExpr:
    """Lightweight stand-in for a SQLAlchemy column expression."""
    def __eq__(self, other): return _ColExpr()
    def __ne__(self, other): return _ColExpr()
    def __gt__(self, other): return _ColExpr()
    def __lt__(self, other): return _ColExpr()
    def __ge__(self, other): return _ColExpr()
    def __le__(self, other): return _ColExpr()
    def __and__(self, other): return _ColExpr()
    def __or__(self, other): return _ColExpr()
    def __bool__(self): return True
    def ilike(self, val): return _ColExpr()
    def in_(self, vals): return _ColExpr()


class _ModelMock(MagicMock):
    """MagicMock subclass where attribute access yields comparison-safe _ColExpr objects."""
    def __getattr__(self, name):
        if name.startswith("_"):
            return super().__getattr__(name)
        return _ColExpr()


# ── Wire up commonly-accessed attributes on stubs ─────────────────────────────
# api.core stub needs a logger attribute
sys.modules["api.core"].logger = MagicMock()

# utils.wiseoldman stubs – return 4-tuples matching check_user_by_username signature
_wom_stub = sys.modules["utils.wiseoldman"]
_wom_stub.check_user_by_username = AsyncMock(return_value=(None, None, None, -1))
_wom_stub.check_user_by_id = AsyncMock(return_value=(None, None, None, -1))
_wom_stub.check_group_by_id = AsyncMock(return_value=None)
_wom_stub.fetch_group_members = AsyncMock(return_value=[])
_wom_stub.get_collections_logged = AsyncMock(return_value=0)
_wom_stub.get_player_boss_kills = AsyncMock(return_value=0)
_wom_stub.get_player_metric = AsyncMock(return_value=0)

# utils.ge_value stub
sys.modules["utils.ge_value"].get_true_item_value = AsyncMock(return_value=0)

# services.redis_updates stub
sys.modules["services.redis_updates"].add_to_player = MagicMock()
sys.modules["services.redis_updates"].add_split_credit = MagicMock()

# services.points stub
sys.modules["services.points"].award_points_to_player = MagicMock()

# services.event_types stub — default to "everything creatable" so the
# event-create guardrail tests (scripted sessions, exact query counts) never
# hit the restricted branch's user lookup.
sys.modules["services.event_types"].creation_restricted = MagicMock(return_value=False)
sys.modules["services.event_types"].is_event_type_creatable = MagicMock(return_value=True)

# db.ops stub – DatabaseOperations and helpers
_ops_stub = sys.modules["db.ops"]
_ops_stub.DatabaseOperations = MagicMock()
_ops_stub.associate_player_ids = MagicMock()
_ops_stub.get_point_divisor = MagicMock(return_value=1000000)


# ── Shared fixtures ───────────────────────────────────────────────────────────

class _MockSafeMonkeyPatch(pytest.MonkeyPatch):
    """``monkeypatch`` that restores attributes on the MagicMock stubs.

    pytest 9.2 records an instance attribute's old value from ``__dict__``
    (pytest #10644). A MagicMock keeps its child attributes in
    ``_mock_children`` instead, so patching ``sys.modules["db.models"].EventTask``
    looked like patching a missing attribute, and undo DELETED it. A deleted
    mock attribute raises AttributeError for the rest of the run, which turned
    one test's patch into hundreds of failures later in the suite (CI,
    2026-10-28). For mock targets, keep the pre-9.2 rule: the old value is
    whatever ``getattr`` returns, and undo puts it back.
    """

    def setattr(self, target, name, value=_pytest_monkeypatch.NOTSET, raising=True):
        if not (isinstance(target, NonCallableMock) and isinstance(name, str)
                and value is not _pytest_monkeypatch.NOTSET):
            return super().setattr(target, name, value, raising=raising)
        old = getattr(target, name, _pytest_monkeypatch.NOTSET)
        super().setattr(target, name, value, raising=raising)
        recorded_target, recorded_name, _ = self._setattr[-1]
        self._setattr[-1] = (recorded_target, recorded_name, old)


@pytest.fixture
def monkeypatch():
    mp = _MockSafeMonkeyPatch()
    yield mp
    mp.undo()


class ModelSpy:
    """Stands in for a real ORM model and records what gets built.

    Class-level reads (``Model.group_id`` in a filter) go to the real model,
    and every call builds a REAL row, so a kwarg that isn't a column fails the
    test instead of production. ``calls`` holds each call's kwargs.
    """

    def __init__(self, model):
        self._model = model
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append(kwargs)
        return self._model(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._model, name)


@pytest.fixture
def model_spy(monkeypatch):
    """``spy = model_spy(module, "EventGroup")`` swaps the model a module uses
    for a ModelSpy for the rest of the test; ``spy.calls`` lists the rows built."""
    def install(target, name):
        spy = ModelSpy(getattr(target, name))
        monkeypatch.setattr(target, name, spy)
        return spy
    return install


@pytest.fixture
def mock_session():
    """A mock SQLAlchemy session that returns None for all queries by default."""
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = None
    session.query.return_value.filter.return_value.all.return_value = []
    session.query.return_value.all.return_value = []
    return session


@pytest.fixture
def mock_player():
    """A pre-built mock Player object with sensible defaults."""
    player = MagicMock()
    player.player_id = 42
    player.player_name = "TestPlayer"
    player.account_hash = "testhash123"
    player.wom_id = 12345
    player.total_level = 1500
    player.log_slots = 100
    player.user = None
    player.user_id = None
    return player


@pytest.fixture
def mock_group():
    """A pre-built mock Group object."""
    group = MagicMock()
    group.group_id = 5
    group.group_name = "Test Clan"
    group.wom_id = 99
    return group


@pytest.fixture(scope="session", autouse=True)
def shared_web_api_app():
    """Build the website API app once per test session.

    ``web_api.create_app()`` registers ~670 routes, and werkzeug compiles each
    one on registration: about 0.5 s per call, more on a busy box. Route tests
    call it for every test, which was 6 of the suite's 8.5 minutes
    (2026-12-19). The app holds no per-test state (handlers look their
    dependencies up at call time, so monkeypatching still works), so every
    ``web_api.create_app()`` in the suite now returns the same app.

    A test that changes something create_app itself reads (an env var such as
    ``WEB_API_CORS_ORIGINS``, a blueprint list) must build its own with
    ``web_api.create_app.fresh()``.
    """
    import web_api

    real = web_api.create_app
    built = []

    def create_app():
        if not built:
            built.append(real())
        return built[0]

    create_app.fresh = real
    web_api.create_app = create_app
    yield
    web_api.create_app = real


@pytest.fixture(autouse=True)
def ensure_event_loop():
    """Structural order-independence guard for the whole unit suite.

    Any test that calls ``asyncio.run()`` resets the *current* event loop to
    ``None`` on exit (Python 3.10+). A later SYNC test that drives a coroutine
    by hand — ``asyncio.get_event_loop().run_until_complete(...)`` — then raises
    ``RuntimeError: There is no current event loop``, so the same test passes in
    isolation but fails in full-suite order (the recurring CI flake). This
    guarantees every test starts with a live current loop; pytest-asyncio owns
    the loop for ``async def`` tests, so this only backstops the sync ones.
    """
    import asyncio

    created = None
    try:
        loop = asyncio.get_event_loop_policy().get_event_loop()
        if loop.is_closed():
            raise RuntimeError
    except Exception:
        created = asyncio.new_event_loop()
        asyncio.set_event_loop(created)
    yield
    # Only clean up a loop we created ourselves — never touch pytest-asyncio's.
    if created is not None and not created.is_closed():
        created.close()


@pytest.fixture(autouse=True)
def reset_unique_id_cache():
    """
    Reset the module-level unique_id_cache in common.py before and after each test.
    Required because the cache is global state that persists across test runs.
    """
    try:
        import data.submissions.common as common_module
        for key in list(common_module.unique_id_cache.keys()):
            common_module.unique_id_cache[key] = []
    except Exception:
        pass
    yield
    try:
        import data.submissions.common as common_module
        for key in list(common_module.unique_id_cache.keys()):
            common_module.unique_id_cache[key] = []
    except Exception:
        pass


@pytest.fixture(autouse=True)
def reset_notification_cache():
    """
    Reset stored_notifications in common.py between tests.
    """
    try:
        import data.submissions.common as common_module
        common_module.stored_notifications = {}
    except Exception:
        pass
    yield
    try:
        import data.submissions.common as common_module
        common_module.stored_notifications = {}
    except Exception:
        pass


@pytest.fixture(autouse=True)
def reset_participant_cache():
    """Clear point_awards' in-process participant-name cache between tests,
    so a name resolved in one test never answers for another."""
    def _clear():
        mod = sys.modules.get("data.submissions.point_awards")
        cache = getattr(mod, "_participant_cache", None)
        if isinstance(cache, dict):
            cache.clear()
    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def reset_group_config_cache():
    """Clear the in-process TTL cache in utils.group_config between tests."""
    try:
        import utils.group_config as gc
        gc._cache.clear()
    except Exception:
        pass
    yield
    try:
        import utils.group_config as gc
        gc._cache.clear()
    except Exception:
        pass
