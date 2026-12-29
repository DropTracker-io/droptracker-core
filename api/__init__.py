import os
import asyncio
import time
from datetime import timedelta

from quart import Quart, jsonify, g, request
from quart_jwt_extended import JWTManager
from quart_rate_limiter import RateLimiter

from api.core import metrics
from api.core import log_pool_status
from api import request_timing
from api.routes.health import health_bp
from api.routes.players import players_bp
from api.routes.groups import groups_bp
from api.routes.group_create import group_create_bp
from api.routes.group_export import group_export_bp
from api.routes.personal_bests import personal_bests_bp
from api.routes.utils import utils_bp
from api.routes.webhook import webhook_bp
from api.routes.notifications import notifications_bp
from api.routes.plugin_admin import plugin_admin_bp
from api.routes.plugin_events import plugin_events_bp
from api.routes.video import video_bp
from api.routes.manifest import manifest_bp
from api.routes.edge_config import edge_config_bp
from api.routes.dev_sync import dev_sync_bp
from api.routes.guildtracker_lookup import guildtracker_lookup_bp
from api.routes.state_sync import state_sync_bp
from api.routes.player_model import player_model_bp
from api.routes.player_clip import player_clip_bp
from api.routes.clip_render import clip_render_bp
from api.routes.member_messages import member_messages_bp
from api.routes.player_privacy import player_privacy_bp
from api.routes.wrapped_render import wrapped_render_bp
from api.worker import create_blueprint as create_worker_blueprint


_SLOW_REQUEST_THRESHOLD_MS = float(os.getenv("REQUEST_SLOW_THRESHOLD_MS", "750"))
_LOOP_LAG_THRESHOLD_SECONDS = float(os.getenv("EVENT_LOOP_LAG_THRESHOLD", "0.5"))


def create_app() -> Quart:
    from utils.sentry import init_sentry
    init_sentry("droptracker-api")

    app = Quart(__name__)

    # Configure logging to suppress HTTP access logs
    import logging
    logging.getLogger('quart.serving').setLevel(logging.ERROR)
    logging.getLogger('hypercorn.access').setLevel(logging.CRITICAL + 1)
    logging.getLogger('hypercorn.access').disabled = True

    # Core config
    # Quart stops reading a request at 16 MiB unless told otherwise, and a
    # playable clip from the render machines can be larger (see
    # db.player_clips.MAX_BUNDLE_BYTES). nginx still holds every other path to
    # 16 MB, and each route checks its own limit.
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024
    app.config["JWT_SECRET_KEY"] = os.getenv("JWT_TOKEN_KEY")
    app.config["JWT_ACCESS_TOKEN_EXPIRES"] = timedelta(days=1)

    # Extensions
    JWTManager(app)
    RateLimiter(app)

    @app.before_request
    async def _record_request_start():
        g.request_start_time = time.perf_counter()

    @app.after_request
    async def _log_request_duration(response):
        start_time = getattr(g, "request_start_time", None)
        if start_time is not None:
            duration_ms = (time.perf_counter() - start_time) * 1000
            # Long-poll handlers record the time they deliberately sat idle
            # (api/request_timing.py); judge the work, not the hold, or every
            # expired /notifications?wait=25 logs as a 25,000ms request.
            held = request_timing.held_ms(g)
            submission_type = getattr(g, "submission_type", None)
            subtype_suffix = f" [type={submission_type}]" if submission_type else ""
            if request_timing.work_ms(duration_ms, held) >= _SLOW_REQUEST_THRESHOLD_MS:
                timing = request_timing.describe(duration_ms, held)
                log_pool_status(
                    f"slow request {request.method} {request.path}{subtype_suffix} ({timing})"
                )
                print(
                    f"[RequestTiming] {request.method} {request.path}{subtype_suffix} "
                    f"took {timing}"
                )
        return response

    async def _monitor_event_loop(interval: float = 1.0):
        loop = asyncio.get_running_loop()
        next_expected = loop.time() + interval
        while True:
            await asyncio.sleep(interval)
            now = loop.time()
            lag = now - next_expected
            if lag > _LOOP_LAG_THRESHOLD_SECONDS:
                print(f"[EventLoopLag] Detected {lag:.3f}s lag (threshold {_LOOP_LAG_THRESHOLD_SECONDS:.3f}s)")
                log_pool_status("loop lag")
            next_expected = now + interval

    # Error handlers
    @app.errorhandler(404)
    async def _not_found(e):
        return jsonify({"error": "Resource not found"}), 404

    @app.errorhandler(500)
    async def _server_error(e):
        return jsonify({"error": "Internal server error"}), 500

    # Blueprints
    app.register_blueprint(create_worker_blueprint(), url_prefix='/')
    app.register_blueprint(health_bp, url_prefix='/')
    app.register_blueprint(players_bp, url_prefix='/')
    app.register_blueprint(groups_bp, url_prefix='/')
    app.register_blueprint(group_create_bp, url_prefix='/')
    app.register_blueprint(group_export_bp, url_prefix='/')
    app.register_blueprint(personal_bests_bp, url_prefix='/')
    app.register_blueprint(utils_bp, url_prefix='/')
    app.register_blueprint(webhook_bp, url_prefix='/')
    app.register_blueprint(notifications_bp, url_prefix='/')
    app.register_blueprint(plugin_admin_bp, url_prefix='/')
    app.register_blueprint(plugin_events_bp, url_prefix='/')
    app.register_blueprint(video_bp, url_prefix='/')
    app.register_blueprint(manifest_bp, url_prefix='/')
    app.register_blueprint(edge_config_bp, url_prefix='/')
    app.register_blueprint(dev_sync_bp, url_prefix='/')
    app.register_blueprint(guildtracker_lookup_bp, url_prefix='/')
    app.register_blueprint(state_sync_bp, url_prefix='/')
    app.register_blueprint(player_model_bp, url_prefix='/')
    app.register_blueprint(player_clip_bp, url_prefix='/')
    app.register_blueprint(clip_render_bp)
    app.register_blueprint(member_messages_bp, url_prefix='/')
    app.register_blueprint(player_privacy_bp, url_prefix='/')
    app.register_blueprint(wrapped_render_bp, url_prefix='/')

    @app.before_serving
    async def _start_monitor():
        app.loop_lag_task = asyncio.create_task(_monitor_event_loop())
        from api import notify_wake
        app.notify_wake_task = asyncio.create_task(notify_wake.run_listener())
        from services import gear_render_queue
        app.gear_render_tasks = gear_render_queue.start()

    @app.after_serving
    async def _stop_monitor():
        tasks = [getattr(app, a, None) for a in ("loop_lag_task", "notify_wake_task")]
        tasks += getattr(app, "gear_render_tasks", None) or []
        for task in tasks:
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    return app


__all__ = ["create_app"]


