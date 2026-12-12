"""Run real Discord component builders outside the unit-test module stubs.

All network boundaries are mocks. No bot token, guild or live database required.
"""

import asyncio
import subprocess
import sys
from pathlib import Path


def test_discord_command_and_board():
    subprocess.run(
        [sys.executable, "-m", "tests.integration.test_loot_rush_discord_bot"],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        timeout=60,
    )


async def exercise():
    from contextlib import ExitStack
    from datetime import datetime, timedelta
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock, Mock, patch

    from commands.user import UserCommands
    from services import (
        activity_launch,
        discord_relay,
        event_board_image,
        event_prizes,
        loot_rush_runtime,
    )
    from services import event_board as b
    from services import event_message_layouts as layouts
    from services import loot_rush_discord as lr

    event = NS(
        id=6,
        name="Red vs Blue",
        group_id=7,
        kind="loot_rush",
        status="active",
        starts_at=datetime.now() - timedelta(hours=2),
        ends_at=datetime.now() + timedelta(hours=1),
    )
    row = NS(channel_id="900", group_id=7, message_id=None)
    message = NS(id=1000, edit=AsyncMock())
    channel = NS(
        send=AsyncMock(return_value=message), fetch_message=AsyncMock(return_value=message)
    )
    s = Mock()
    s.query.return_value.filter.return_value.count.return_value = 1
    data = {
        "rules": {
            "competitors": "individual",
            "ranking": "total_gp",
            "credit": "full_value",
            "sources": {"mode": "all"},
        },
        "standings": [{"rank": 1, "name": "A", "gp": "9400000000"}],
        "pending_count": 2,
    }
    with ExitStack() as stack:

        def stub(module, name, value):
            stack.enter_context(patch.object(module, name, value))

        stub(b, "_board_rows", lambda *_: [(row, {"leaderboard": {"live": True, "top_n": 10}})])
        stub(b, "app_logger", Mock())
        stub(b, "group_locale", lambda *_: "en")
        stub(b, "ensure_thread_open", AsyncMock(return_value="ok"))
        stub(discord_relay, "fetch_channel", AsyncMock(return_value=channel))
        stub(event_board_image, "board_image_png", AsyncMock(return_value=None))
        stub(activity_launch, "channel_supports_launch", lambda *_: True)
        stub(layouts, "deeplink_enabled", lambda: True)
        stub(layouts, "load_layout", lambda *a, **kw: layouts.DEFAULT_LAYOUTS["event_board"])
        stub(event_prizes, "pot_summary", lambda *a, **kw: {"enabled": False})
        stub(loot_rush_runtime, "standings", lambda *a: data)
        for state in ("live", "held", "past"):
            assert await b._refresh_event_board_locked(NS(http=None), s, event, force=True)
            kw = channel.send.call_args.kwargs if state == "live" else message.edit.call_args.kwargs
            result = str([o.to_dict() for o in kw["components"]])

            assert "9,400,000,000 GP" in result and "pts" not in result
            assert "Open interactive board" not in result and "Full standings" in result
            if state == "live":
                assert "2 pending" in result and "Live" in result
                event.ends_at = datetime.now() - timedelta(minutes=1)
            elif state == "held":
                assert "Awaiting final results" in result and "2 pending" in result
                data["pending_count"] = 0
                event.status = "past"
            else:
                assert "Final standings" in result and "pending" not in result

        channel.send.assert_awaited_once()
        assert message.edit.await_count == 2
        assert row.message_id == "1000"
        stub(lr, "_eligible_event", lambda *_: event)
        stub(lr, "load_command", lambda *args: lr.command_view(s, *args))
        stack.enter_context(patch("commands.user.ctx_locale", return_value="en"))
        ctx = NS(author=NS(id=123), guild_id=7, defer=AsyncMock(), send=AsyncMock())
        cmd = UserCommands.loot_rush_cmd
        await cmd.callback(None, ctx, event_id=6, page=1)
        ctx.defer.assert_awaited_once_with(ephemeral=True)
        assert ctx.send.call_args.kwargs["ephemeral"] is True
        assert "9,400,000,000 GP" in ctx.send.call_args.kwargs["embeds"][0].description
        ctx.guild_id = None
        ctx.send.reset_mock()
        await cmd.callback(None, ctx)
        assert ctx.send.call_args.kwargs["ephemeral"]
        assert "embeds" not in ctx.send.call_args.kwargs


if __name__ == "__main__":
    asyncio.run(exercise())
