"""Exercise the real Quart handlers in a process without conftest's module stubs."""

import asyncio
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock


def test_loot_rush_routes():
    subprocess.run(
        [sys.executable, "-m", "tests.integration.test_loot_rush_routes"],
        cwd=Path(__file__).resolve().parents[2],
        timeout=60,
        check=True,
    )


async def _exercise_routes():
    from quart import Quart

    from web_api.common import ProblemException
    from web_api.routes import events

    app = Quart(__name__)
    app.register_blueprint(events.events_bp)

    @app.errorhandler(ProblemException)
    def error(err):
        return {}, err.status

    event = SimpleNamespace(id=6, kind="loot_rush", status="active", visibility="private")
    session = MagicMock()
    session.scalar.return_value = False
    session.get.return_value = SimpleNamespace(
        live_standings={"status": "provisional", "standings": []},
        final_standings={"status": "final", "standings": []},
    )
    events.db_session = lambda: nullcontext(session)
    events._load_event_or_404 = lambda *_: event
    events._can_view_restricted = lambda *_: False
    client = app.test_client()
    path = "/events/6/loot-rush"
    for viewer, expected in [(None, 404), (2, 403)]:
        events.optional_user_id = lambda viewer=viewer: viewer
        assert (await client.get(path)).status_code == expected
    session.get.assert_not_called()

    events._can_view_restricted = lambda *_: True
    for event.status, expected_status in [("active", "provisional"), ("past", "final")]:
        response = await client.get(path)
        assert response.status_code == 200
        assert "no-store" in response.headers["Cache-Control"]
        assert (await response.get_json())["status"] == expected_status

    event.status = "active"
    events.current_user_id = lambda: 2
    for method in ("GET", "POST"):
        response = await client.open(path + "/review", method=method, json={})
        assert response.status_code == 403
    session.commit.assert_not_called()
    event.kind = "standard"
    assert (await client.get(path)).status_code == 404


if __name__ == "__main__":
    asyncio.run(_exercise_routes())
