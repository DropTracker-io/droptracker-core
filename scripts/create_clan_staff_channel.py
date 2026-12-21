"""Create an event server's #clan-staff channel and record it.

The channel is private: hidden from @everyone, open to the server's Event Staff
role. Once it is recorded as ``event_servers.channels["clan_staff"]`` the
webhook bot lets every clan's "{Clan} - Staff" role in on its next pass, and
adds each new clan's as it joins (services/event_server_roles.py).

Dry run by default; ``--apply`` creates the channel and writes the row.
Idempotent: a server that already has one is left alone.

    venv/bin/python -m scripts.create_clan_staff_channel --guild 1583552004687400964 \\
        [--category 1583560797697740928] [--name clan-staff] [--apply]
"""
from __future__ import annotations

import argparse
import json
import os
import urllib.request

from dotenv import load_dotenv

API = "https://discord.com/api/v10"


def _call(method: str, path: str, token: str, body=None):
    req = urllib.request.Request(
        API + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bot {token}", "Content-Type": "application/json",
                 "User-Agent": "DiscordBot (droptracker, 1)",
                 "X-Audit-Log-Reason": "DropTracker event server clan staff channel"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--guild", required=True)
    p.add_argument("--category", help="parent category id (default: none)")
    p.add_argument("--name", default="clan-staff")
    p.add_argument("--apply", action="store_true")
    args = p.parse_args()

    load_dotenv()
    from db.models.base import Session
    from db.models.event_server import EventServer
    from services.event_server_roles import TEXT_ALLOW, VIEW_CHANNEL
    from services.event_servers import parse_channels

    s = Session()
    try:
        server = s.get(EventServer, str(args.guild))
        if server is None:
            raise SystemExit(f"{args.guild} is not a registered event server")
        channels = parse_channels(server.channels)
        if channels.get("clan_staff"):
            print(f"already has clan_staff = {channels['clan_staff']}; nothing to do")
            return
        overwrites = [{"id": str(args.guild), "type": 0, "allow": "0", "deny": str(VIEW_CHANNEL)}]
        if server.staff_role_id:
            overwrites.append({"id": str(server.staff_role_id), "type": 0,
                               "allow": str(TEXT_ALLOW), "deny": "0"})
        body = {"name": args.name, "type": 0, "permission_overwrites": overwrites,
                "topic": "Clan staff and event staff: questions, rules and coordination."}
        if args.category:
            body["parent_id"] = str(args.category)
        print(("CREATE " if args.apply else "would create ") + json.dumps(body))
        if not args.apply:
            return
        token = os.getenv("WEBHOOK_TOKEN")  # the bot that keeps its access
        made = _call("POST", f"/guilds/{args.guild}/channels", token, body)
        channels["clan_staff"] = str(made["id"])
        server.channels = json.dumps(channels)
        s.commit()
        print(f"created #{made['name']} {made['id']} and recorded it as clan_staff")
    finally:
        s.close()


if __name__ == "__main__":
    main()
