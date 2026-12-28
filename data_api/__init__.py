"""DropTracker external data API (v2) — the third HTTP service.

Serves authenticated player/group data at ``api.droptracker.io/v2/`` from its
own process (port 31326, ``droptracker-data-api.service``) so that expensive
reads can never block submission intake (:31323) or the site backend (:31325).
That isolation is the reason this package exists; do not fold these routes
into either existing app.

Ground rules for every route added here (dev-tracker #15):
    * Auth is mandatory. Everything except /v2/health goes through the bearer
      key check in ``data_api.auth``; there are no anonymous endpoints.
    * All ORM work runs inside ``asyncio.to_thread`` — sync DB calls on the
      event loop are how the export API stalls its worker; never copy that.
    * Sessions come from ``data_api.core`` (dedicated engine, 10s server-side
      statement ceiling). A timeout surfaces as a clean 503, never a 500.
    * Privacy parity with the site: a hidden player/user 404s identically to
      a missing one, and per-account visibility settings are honored. The
      external API never reveals more than droptracker.io would.
"""
import os

from quart import Quart, g, jsonify, request

API_PREFIX = "/v2"
#: WOM's own base path is ``/v2``; a client swaps only the host and this prefix.
WOM_PREFIX = "/wom/v2"

#: Paths under /v2 that skip authentication (exact match).
_PUBLIC_PATHS = frozenset({f"{API_PREFIX}/health"})


def create_app() -> Quart:
    # Report which repo files this process loads (scripts/release.py).
    try:
        from utils import loaded_modules

        loaded_modules.start()
    except Exception:
        pass
    app = Quart(__name__)
    app.config["JSON_SORT_KEYS"] = False

    from data_api.routes.event_standings import event_standings_bp
    from data_api.routes.events import events_bp
    from data_api.routes.groups import groups_bp
    from data_api.routes.health import health_bp
    from data_api.routes.meta import meta_bp
    from data_api.routes.npcs import npcs_bp
    from data_api.routes.players import players_bp
    from data_api.routes.points import points_bp
    from data_api.routes.members import members_bp
    from data_api.routes.reference import reference_bp
    from data_api.routes.relay import relay_bp
    from data_api.routes.submissions import submissions_bp
    from data_api.routes.wom import wom_bp
    from data_api.routes import wom_more  # noqa: F401  (more routes on wom_bp)

    app.register_blueprint(health_bp, url_prefix=API_PREFIX)
    app.register_blueprint(meta_bp, url_prefix=API_PREFIX)
    app.register_blueprint(players_bp, url_prefix=API_PREFIX)
    app.register_blueprint(groups_bp, url_prefix=API_PREFIX)
    app.register_blueprint(events_bp, url_prefix=API_PREFIX)
    app.register_blueprint(points_bp, url_prefix=API_PREFIX)
    app.register_blueprint(members_bp, url_prefix=API_PREFIX)
    app.register_blueprint(event_standings_bp, url_prefix=API_PREFIX)
    app.register_blueprint(reference_bp, url_prefix=API_PREFIX)
    app.register_blueprint(npcs_bp, url_prefix=API_PREFIX)
    app.register_blueprint(submissions_bp, url_prefix=API_PREFIX)
    app.register_blueprint(relay_bp, url_prefix=API_PREFIX)
    # Wise Old Man's API shape over our own stat history (data_api/routes/wom.py).
    app.register_blueprint(wom_bp, url_prefix=WOM_PREFIX)

    @app.before_request
    async def _authenticate():
        import time

        g.dataapi_started = time.perf_counter()
        if request.path in _PUBLIC_PATHS:
            return None
        from data_api.auth import authenticate_request

        error_response = await authenticate_request()
        return error_response  # None lets the request through

    @app.after_request
    async def _account_for_failures(response):
        """Log every failed request, and meter the ones no route metered.

        ``serving`` meters what it handles; a request refused before that (a
        401, an unknown section, a bad parameter, an unknown path) used to
        leave no trace at all, which is exactly the traffic that says a client
        is broken or probing. Best-effort: never alters the response.
        """
        try:
            await _note_request(response)
        except Exception:
            pass
        return response

    async def _note_request(response):
        import time

        from data_api import usage

        if request.path in _PUBLIC_PATHS:
            return
        status = int(response.status_code)
        started = g.get("dataapi_started")
        duration = (time.perf_counter() - started) * 1000 if started else 0.0
        key = g.get("api_key")
        endpoint = request.endpoint or "unrouted"
        if key is not None and not g.get("dataapi_metered"):
            usage.record(key["key_id"], endpoint, status, duration, 0,
                         players=0, limited=status == 429)
        if status < 400:
            return
        error = detail = None
        try:
            body = await response.get_json(force=True, silent=True)
            if isinstance(body, dict):
                error = body.get("error")
                # WOM-shaped routes answer {"message": ...}.
                detail = body.get("detail") or body.get("message")
        except Exception:
            pass
        usage.record_failure({
            "ts": int(time.time()),
            "key_id": key["key_id"] if key is not None else g.get("dataapi_claimed_key"),
            "authenticated": key is not None,
            "auth_reason": g.get("dataapi_auth_reason"),
            "method": request.method,
            "path": request.path[:200],
            "query": request.query_string.decode("utf-8", "replace")[:300],
            "endpoint": endpoint,
            "status": status,
            "error": str(error)[:64] if error else None,
            "detail": str(detail)[:200] if detail else None,
            "ms": int(duration),
            "user_agent": request.headers.get("User-Agent", "")[:120] or None,
        })

    @app.errorhandler(404)
    async def _not_found(_error):
        return jsonify({"error": "not_found"}), 404

    @app.errorhandler(405)
    async def _bad_method(_error):
        return jsonify({"error": "method_not_allowed"}), 405

    @app.errorhandler(500)
    async def _server_error(_error):
        return jsonify({"error": "internal_error"}), 500

    return app
