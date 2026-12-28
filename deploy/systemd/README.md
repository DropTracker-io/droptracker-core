# systemd units

Canonical copies of the production systemd units. The live files are installed
at `/etc/systemd/system/` — if you change one here, reinstall it:

```bash
sudo cp deploy/systemd/<unit>.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart <unit>
```

| Unit | Entry point | Port |
|---|---|---|
| `droptracker-api` | `api:create_app()` via Hypercorn (6 workers) | 31323 |
| `droptracker-api-dev` | same, dev instance (disabled by default) | 31324 |
| `droptracker-webapi` | `web_api/app.py` | 31325 |
| `droptracker-node-blue` | Next.js server, blue (separate `droptracker-web` repo) | 31380 |
| `droptracker-node-green` | Next.js server, green (blue-green standby) | 31381 |
| `droptracker-node` | **Deploy trigger** (oneshot → web `scripts/deploy.sh`); `systemctl restart` = zero-downtime deploy. Not a server. | — |
| `droptracker-core` | `bots/main.py` | — |
| `droptracker-webhooks` | `bots/webhook_bot.py` | — |
| `droptracker-hof` | `bots/hall_of_fame.py` | — |
| `droptracker-heartbeat` | `bots/heartbeat.py` | — |
| `droptracker-lootboards` | `lootboard/_board_generator.py` | — |
| `droptracker-player-updates` | `data/player_total_updater.py` (also the GuildTracker link loop, dev-tracker #47: needs `GUILDTRACKER_API_KEY`, idles without it; `python -m scripts.guildtracker_status`) | — |
| `droptracker-video-worker` | `services/video_worker.py` | — |
| `droptracker-events` | `workers/event_consumer.py` | — |
| `droptracker-webhook-consumer` | `workers/webhook_consumer.py` | — |
| `droptracker-dev-sync` | `workers/dev_sync.py` — production only; pushes the Bug Tester roster to the dev instance (needs `DEV_SYNC_URL` + `DEV_SYNC_KEY`) | — |
| `droptracker-player-clips` | `scripts/convert_player_clips.py` (oneshot, started by its `.path` unit when someone opens a recorder clip; works on the dev box over ssh) | — |
| `droptracker-prune-images` | `scripts/prune_drop_images.py` (timer-driven oneshot) | — |
| `droptracker-prune-renders` | `scripts/prune_gear_renders.py` (timer-driven oneshot, ~05:00 UTC; gear renders past 5d) | — |
| `droptracker-quest-reference` | `scripts/sync_quest_names.py` + `scripts/sync_quest_points.py` (timer-driven oneshot, daily ~05:25 UTC; rewrites `data/quests.json`, runs as debian) | — |

Notes:

- **CPU priority (`user.slice.d/50-cpuweight.conf`).** Not a unit — a drop-in for
  the *user* slice, installed separately:

  ```bash
  sudo mkdir -p /etc/systemd/system/user.slice.d
  sudo cp deploy/systemd/user.slice.d/50-cpuweight.conf /etc/systemd/system/user.slice.d/
  sudo systemctl daemon-reload   # applies immediately, no restart needed
  ```

  Anything you launch from a shell or an agent session runs in `user.slice`;
  the services above run in `system.slice`. They default to equal CPU weight,
  so one runaway interactive command can starve production. This drops
  `user.slice` to weight 50 (vs 100) and `droptracker-core` is raised to 400,
  because a missed Discord gateway heartbeat (41s) forces a full reconnect.
  Both are weights, not quotas — an idle box is unaffected.
- All services run as `User=user` with `WorkingDirectory=/store/droptracker/disc`
  and read config from `.env` (python-dotenv).
- The bots use `Type=notify` with a 30s systemd watchdog (see
  `monitor/sdnotifier.py`); the queue consumers and workers are `Type=simple`.
- `droptracker-prune-images` is timer-driven (`.timer`, ~04:00 UTC), not a
  long-running service — enable the **timer**, never the service. It keeps a
  drop screenshot only while the drop is worth >= 1,000,000 gp or is under 5
  days old (30 until 2026-09-22). It is scheduled ahead of `droptracker-db-backup` (08:30 UTC) on
  purpose: the backup aborts below 25 GiB free, so the prune clears space for
  it. Dry-run it any time with
  `venv/bin/python -m scripts.prune_drop_images` (no `--apply` = no changes).
- `droptracker-webhook-consumer` pairs with `WEBHOOK_QUEUE_MODE=true` in `.env`
  (fast-accept intake). It idles harmlessly when the flag is off. Because both
  it and the API run with `PrivateTmp=true`, `WEBHOOK_TEMP_DIR` must point at a
  shared path outside `/tmp` (see `.env.example`).
