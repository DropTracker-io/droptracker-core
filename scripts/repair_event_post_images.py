"""Re-upload event screenshots that reached Discord as 0-byte files (bug #265).

Before 1fce87a an event message sent to several channels (the event channel
plus a team channel, or several clans' channels) reused one in-memory upload,
and every channel after the first received an empty file: the post shows
"Image failed to load". This finds those posts and edits the real screenshot
back in.

How it works, per event:
  1. Channels: every ``web_event_channels`` row and every team channel
     (``web_event_team_discord``) of the event.
  2. Messages: the bot's own posts in those channels since the event started
     (read over REST, paginated).
  3. Broken: a media-gallery item pointing at a Discord attachment whose body
     is 0 bytes.
  4. Source: the attachment name ends in the screenshot's 8-hex hash
     (``..._dc779f90.png``); the event's queued proof URLs are matched on it,
     and the bytes are read from our bucket, the same read the sender does.
  5. Fix: PATCH the message with the same components, the broken item pointed
     at ``attachment://<name>``, and the file uploaded again.

Dry run by default; ``--apply`` edits. Idempotent: a repaired post no longer
has a 0-byte attachment, so a rerun skips it.

    ./venv/bin/python -m scripts.repair_event_post_images            # active events
    ./venv/bin/python -m scripts.repair_event_post_images --events 194 --apply
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from datetime import datetime, timezone

import aiohttp
from dotenv import load_dotenv
from sqlalchemy import text

load_dotenv()

from db.models import session  # noqa: E402
from utils import image_storage  # noqa: E402

API = "https://discord.com/api/v10"
UA = "DropTracker-repair/1.0"
PROOF_TYPES = ("event_completion", "event_task_progress", "event_competition_bonus",
               "event_sweep_item", "event_sweep_group", "event_sweep_set")
HASH_RE = re.compile(r"_([0-9a-f]{8})\.(?:png|jpe?g|gif|webp)$", re.I)
MAX_PAGES = 30  # 100 messages each, per channel


def _events(event_ids):
    if event_ids:
        ids = ",".join(str(int(e)) for e in event_ids)
        where = f"id IN ({ids})"
    else:
        where = "status = 'active'"
    return session.execute(text(
        f"SELECT id, name, starts_at FROM web_events WHERE {where}")).fetchall()


def _channels(event_id):
    rows = session.execute(text(
        "SELECT channel_id FROM web_event_channels WHERE event_id = :e "
        "UNION SELECT channel_id FROM web_event_team_discord "
        "WHERE event_id = :e AND channel_id IS NOT NULL"), {"e": event_id}).fetchall()
    return sorted({str(r[0]) for r in rows if r[0]})


def _proof_by_hash(event_id, since):
    types = ",".join(f"'{t}'" for t in PROOF_TYPES)
    rows = session.execute(text(
        "SET STATEMENT max_statement_time=30 FOR "
        "SELECT JSON_VALUE(data, '$.proof_url') FROM notification_queue "
        f"WHERE created_at >= :since AND notification_type IN ({types}) "
        "AND JSON_VALUE(data, '$.event_id') = :e"), {"since": since, "e": str(event_id)}).fetchall()
    out = {}
    for (url,) in rows:
        if not url:
            continue
        m = HASH_RE.search(url.split("?")[0])
        if m:
            out[m.group(1).lower()] = url
    return out


def _gallery_urls(node, out):
    if isinstance(node, dict):
        if node.get("type") == 12:
            out.extend(i.get("media", {}).get("url") for i in node.get("items", []))
        for v in node.values():
            _gallery_urls(v, out)
    elif isinstance(node, list):
        for v in node:
            _gallery_urls(v, out)
    return out


def _request_components(node, broken_url, ref):
    """The message's components as a PATCH body: media objects cut down to
    their url (the rest is response-only), the broken one re-pointed."""
    if isinstance(node, list):
        return [_request_components(v, broken_url, ref) for v in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for k, v in node.items():
        if k == "media" and isinstance(v, dict):
            url = v.get("url")
            out[k] = {"url": ref if url == broken_url else url}
        else:
            out[k] = _request_components(v, broken_url, ref)
    return out


async def _discord(http, method, path, make_data=None, **kw):
    """One REST call with 429 handling. A multipart body is passed as
    ``make_data`` (a factory): aiohttp's FormData can be sent only once, so a
    retry needs a fresh one."""
    for _ in range(5):
        if make_data is not None:
            kw["data"] = make_data()
        async with http.request(method, API + path, **kw) as r:
            if r.status == 429:
                body = await r.json()
                await asyncio.sleep(float(body.get("retry_after", 1)) + 0.25)
                continue
            body = await r.json(content_type=None) if r.content_length != 0 else None
            return r.status, body
    return 429, None


async def _bot_messages(http, channel_id, bot_id, since):
    before, out = None, []
    for _ in range(MAX_PAGES):
        q = f"?limit=100" + (f"&before={before}" if before else "")
        status, msgs = await _discord(http, "GET", f"/channels/{channel_id}/messages{q}")
        if status != 200 or not msgs:
            if status != 200:
                print(f"  channel {channel_id}: GET {status} {msgs}")
            break
        for m in msgs:
            ts = datetime.fromisoformat(m["timestamp"])
            if ts < since:
                return out
            if m.get("author", {}).get("id") == bot_id:
                out.append(m)
        before = msgs[-1]["id"]
    return out


async def _is_empty(plain, url):
    async with plain.get(url) as r:
        if r.status != 200:
            return False
        return len(await r.read()) == 0


async def main(args):
    token = os.getenv("BOT_TOKEN")
    headers = {"Authorization": f"Bot {token}", "User-Agent": UA}
    events = _events(args.events)
    plan = []
    async with aiohttp.ClientSession(headers=headers) as http, aiohttp.ClientSession() as plain:
        status, me = await _discord(http, "GET", "/users/@me")
        bot_id = me["id"]
        for event_id, name, starts_at in events:
            since = starts_at.replace(tzinfo=timezone.utc)
            proofs = _proof_by_hash(event_id, starts_at)
            channels = _channels(event_id)
            print(f"event {event_id} {name!r}: {len(channels)} channels, {len(proofs)} proof images")
            if not proofs:
                continue
            for cid in channels:
                for m in await _bot_messages(http, cid, bot_id, since):
                    for url in _gallery_urls(m.get("components", []), []):
                        if not url or "cdn.discordapp.com/attachments/" not in url:
                            continue
                        name_ = url.split("?")[0].rsplit("/", 1)[-1]
                        h = HASH_RE.search(name_)
                        if not h or not await _is_empty(plain, url):
                            continue
                        proof = proofs.get(h.group(1).lower())
                        plan.append((event_id, cid, m, url, name_, proof))
                        print(f"  BROKEN {cid}/{m['id']} {m['timestamp'][:19]} {name_}"
                              f" -> {'source found' if proof else 'NO SOURCE'}")
        print(f"\n{len(plan)} broken post(s); {sum(1 for p in plan if p[5])} repairable")
        if not args.apply:
            print("dry run: pass --apply to edit them")
            return
        fixed = failed = 0
        for event_id, cid, m, url, name_, proof in plan:
            if not proof or (args.message and m["id"] not in args.message):
                continue
            key = image_storage.key_from_url(proof)
            data = await image_storage.aget_bytes(key) if key else None
            if not data:
                print(f"  {m['id']}: no bucket object for {proof}")
                failed += 1
                continue
            payload = {
                "components": _request_components(m["components"], url, f"attachment://{name_}"),
                "attachments": [{"id": 0, "filename": name_}],
            }
            def make_form(payload=payload, data=data, name_=name_):
                form = aiohttp.FormData()
                form.add_field("payload_json", json.dumps(payload), content_type="application/json")
                form.add_field("files[0]", data, filename=name_,
                               content_type=image_storage.content_type_for(name_))
                return form

            status, body = await _discord(http, "PATCH", f"/channels/{cid}/messages/{m['id']}",
                                          make_data=make_form)
            if status == 200:
                fixed += 1
                print(f"  fixed {cid}/{m['id']} {name_} ({len(data)} bytes)")
            else:
                failed += 1
                print(f"  FAILED {cid}/{m['id']}: {status} {body}")
            await asyncio.sleep(1.0)
        print(f"\nfixed {fixed}, failed {failed}")
    session.rollback()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--events", type=int, nargs="*", help="event ids (default: every active event)")
    p.add_argument("--message", nargs="*", help="only these message ids (try one first)")
    p.add_argument("--apply", action="store_true", help="edit the broken posts")
    asyncio.run(main(p.parse_args()))
