# DropTracker — Agent Reference

This file is auto-loaded by Claude Code. It gives a full orientation to the codebase so agents can work efficiently without repeating broad exploration.

Active development branch: **`new-api`** (branch from it, target it in PRs). The frontend is a **separate repo** at `/store/droptracker/web` (Next.js; see its own CLAUDE.md).

---

## What Is This?

DropTracker is an Old School RuneScape (OSRS) loot and achievement tracking platform for clans and individual players. A custom RuneLite plugin (separate repo) sends submissions to this backend, which processes them, stores results in MySQL, updates Redis leaderboards, generates lootboard images, and posts Discord notifications.

---

## Technology Stack

| Layer | Technology |
|---|---|
| Language | **Python 3.11** (`venv/` is 3.11.2 — see the version gotcha below) |
| Web / API | Quart 0.19.6 + Hypercorn 0.17 (ASGI) |
| Discord | discord-py-interactions 5.16 |
| Database | MySQL/MariaDB (two schemas: `data` + `xenforo`) via SQLAlchemy 2.0 + PyMySQL |
| Cache / Leaderboards / queues | Redis (sorted sets, key-value, lists, pub/sub) |
| Migrations | Alembic 1.13 (`alembic/versions/` is tracked since 2026-09-16; `alembic.ini` is not) |
| Image generation | Pillow 12 (+ `services/boardgen/` SVG canvas for board-game maps) |
| External APIs | Wise Old Man (WOM), OSRS Wiki/GE, OpenAI (semantic NPC checks) |
| Billing | **Stripe** (primary) + legacy PayPal IPN (see Billing below) |
| Video storage | Backblaze B2 (prod) or local filesystem |
| Auth / crypto | Fernet (cryptography), PyJWT |
| Forum | XenForo (separate DB, integrated via API) |
| Local embeddings | fastembed (ONNX/CPU) for the knowledgebase |
| Process management | systemd units + watchdog (unit files in `deploy/systemd/`) |
| Config | python-dotenv (`.env`) |

> **Python version gotcha.** CI (`.github/workflows/ci.yml`) installs **3.12**, but the production `venv/` this box actually runs is **3.11.2**. Anything 3.12-only (PEP 695 `type` aliases, new generic syntax) passes CI and then crashes the services. Target 3.11.

---

## Running Processes

Production runs as **systemd units** (`/etc/systemd/system/droptracker-*.service`; canonical copies in `deploy/systemd/`).

> **Two service accounts.** The bots, intake API and workers run as `User=user`; **`droptracker-webapi` and the node units run as `User=debian`**. Any directory both sides write (shared `clans/` asset trees, generated images) must be group-writable/0777 or one process silently fails to write the other's files.

| Systemd Unit | Entry Point | Purpose | Port |
|---|---|---|---|
| `droptracker-api` | `api/app.py` (`api:create_app()`, 6 hypercorn workers) | Submission intake + plugin endpoints + public read API | 31323 |
| `droptracker-webapi` | `web_api/app.py` | Website backend `/api/v1` (auth, profiles, config, events, admin, SSE) | 31325 |
| `droptracker-node-blue` / `droptracker-node-green` | Next.js servers (separate repo at `/store/droptracker/web`); zero-downtime blue-green pair behind nginx `upstream droptracker_node` | Website frontend / BFF | 31380 / 31381 |
| `droptracker-node` | **Deploy trigger** — oneshot that runs web `scripts/deploy.sh`; `systemctl restart droptracker-node` = full zero-downtime deploy. NOT a server. | Web deploy | — |
| `droptracker-core` | `bots/main.py` | Primary Discord bot (slash commands, notifications, lootboard + event-board updates, outbox drain) | — |
| `droptracker-webhooks` | `bots/webhook_bot.py` | Webhook-channel reader bot (legacy fallback) + suggestion-forum sync | — |
| `droptracker-lootboards` | `lootboard/_board_generator.py` | Redraws lootboard images on each tier's schedule (`lootboard/schedule.py`); the core bot posts any board newer than the last one it posted | — |
| `droptracker-hof` | `bots/hall_of_fame.py` | Hall of Fame image bot | — |
| `droptracker-player-updates` | `data/player_total_updater.py` | Background WOM sync + Redis leaderboard maintenance | — |
| `droptracker-video-worker` | `services/video_worker.py` | MJPEG→MP4 conversion via FFmpeg + Backblaze B2 | — |
| `droptracker-heartbeat` | `bots/heartbeat.py` | Uptime heartbeat bot | — |
| `droptracker-events` | `workers/event_consumer.py` | Events v2: drains `events:submissions`, applies task/bingo/team progress | — |
| `droptracker-webhook-consumer` | `workers/webhook_consumer.py` | Drains `webhook:queue` — **live** (`WEBHOOK_QUEUE_MODE=true` in prod `.env`) | — |
| `droptracker-dev-sync` | `workers/dev_sync.py` | Production only: pushes the Bug Tester roster to the dev instance within seconds of a change | — |

**Timers:** `droptracker-db-backup.timer` (08:30 UTC → `scripts/db_backup.sh`, MariaDB + Redis to local + B2) and `droptracker-prune-images.timer` (04:00 UTC → `scripts.prune_drop_images --apply`, low-value screenshots past 5d, other types past 30d; screenshots a recap card renders, or that are attached to an event, are protected — event ones until 30d after the event ends, `--event-retention-days`), and `droptracker-prune-renders.timer` (05:00 UTC → `scripts.prune_gear_renders --apply`, gear renders past 5d). B2 deletes only *hide* a version; the bucket's lifecycle rule (set 2026-09-21) frees the bytes a day later.

Canonical unit files live in `deploy/systemd/` (install with `cp` + `daemon-reload`, see its README). Dev API runs on port **31324** via `droptracker-api-dev` (disabled by default, same `.env` as prod).

---

## Directory Map

```
droptracker/
├── api/                    # Quart intake API (port 31323)
│   ├── app.py              # Entry point: starts Hypercorn
│   ├── __init__.py         # create_app() – registers all blueprints
│   ├── core.py             # DB session factory, metrics, logger
│   ├── routes/
│   │   ├── webhook.py      # POST /webhook  ← primary submission intake
│   │   ├── notifications.py# Plugin event endpoints: /notifications (long-poll
│   │   │                   #   inbox), /event_state (HUD), /events/<id>/board.png
│   │   ├── players.py      # /top_players, /player_search, /player, etc.
│   │   ├── groups.py       # /top_groups, /group_search, /groups/…
│   │   ├── group_create.py # /groups/create (web wizard flow)
│   │   ├── group_export.py # /groups/<id>/export/… (key-authed group data API)
│   │   ├── video.py        # /presigned_upload_url, /video/…
│   │   ├── utils.py        # /debug_logs, /check, /metrics
│   │   ├── health.py       # /ping, /health
│   │   └── helpers.py      # assemble_submission_data()
│   └── services/metrics.py # Per-request metrics tracker
│
├── web_api/                # Quart website API (port 31325, systemd droptracker-webapi)
│   ├── app.py              # Entry point
│   ├── __init__.py         # create_app() – registers 38 blueprints under /api/v1
│   ├── session.py          # JWT mint/verify (HS256, JWT_TOKEN_KEY), Redis deny-list
│   ├── deps.py             # current_user_id(), resolve_group_role()
│   ├── config_registry.py  # Group config schema (~59 keys): defs, coercion, limits
│   ├── entitlements*.py    # Premium feature gates by subscription tier
│   ├── admin_registry.py   # Superadmin data-browser table registry
│   ├── billing.py          # Stripe checkout/portal/webhook (falls back to `manual`)
│   ├── payments.py         # subscription_payments ledger (Stripe + PayPal + backfill)
│   ├── event_*.py          # Event read-model helpers (breakdown, leadership, loot, players, prizes)
│   └── routes/             # 41 modules. Site: auth, me, profiles, search, leaderboards,
│                           #   config, group_admin, badges, announcements, docs (CMS),
│                           #   submissions, manual_submissions, subscriptions, paypal_ipn,
│                           #   lootboard, realtime (SSE), npcs, items, item_values,
│                           #   personal_bests, points, player_claims, embeds, redirects,
│                           #   resolve, meta, suggestions, tickets, file_transfers,
│                           #   chat (generic threaded messaging), inbox (unified
│                           #   widget inbox), staff_chats, group_notices, admin, health
│                           # Events v2: events, event_admin, event_audit, event_board,
│                           #   event_discord, event_layouts, event_participants,
│                           #   event_prizes, event_task_validation, event_templates
│
├── workers/                # Redis queue consumers
│   ├── event_consumer.py   # Events v2: BRPOP events:submissions → engine apply
│   └── webhook_consumer.py # Fast-accept intake: drains webhook:queue (LIVE in prod)
│
├── bots/
│   ├── main.py             # Primary Discord bot (core)
│   ├── webhook_bot.py      # Webhook-channel reader + suggestion-forum sync
│   ├── hall_of_fame.py     # HOF image bot
│   └── heartbeat.py        # Heartbeat bot
│
├── commands/               # Discord slash command handlers
│   ├── user.py             # /help, /accounts, /settings, /claim-rsn, etc.
│   ├── admin.py            # /create-group, /webhooks, etc.
│   ├── group_admin.py      # Point adjustments, audit log
│   ├── points.py           # /group-points (paged board), /my-points, /lookup
│   ├── submissions.py      # /submit drop|clog|pb|ca|pet|proof|event-task — manual submissions
│   │                       #   (item/NPC autocomplete; forwards to /manual-submit)
│   └── utils.py            # try_create_user, is_admin, is_user_authorized
│
├── data/
│   ├── player_total_updater.py  # WOM sync + leaderboard maintenance loop
│   └── submissions/        # All submission processor functions
│       ├── __init__.py     # Re-exports all processors
│       ├── common.py       # Shared helpers: auth, player/NPC lookup, notifications
│       ├── drop.py         # drop_processor()       ← most complex, most important
│       ├── pb.py  clog.py  ca.py  pet.py  quest.py  experience.py
│       ├── death.py  diary.py  adventure_log.py
│       ├── manual_policy.py     # Rules for web/manual (non-plugin) submissions
│       ├── manual_discord.py    # Pure helpers for the Discord /submit commands
│       ├── manual_names.py      # Typed item/NPC names: resolve, "did you mean?" buttons, aliases
│       ├── manual_event_task.py # Player claims on custom event tasks → pending completion (ticket #551)
│       └── point_awards.py      # check_and_award_points()
│
├── db/
│   ├── models/             # ORM models (see Database Overview)
│   ├── ops.py              # DatabaseOperations (create_drop_object, etc.)
│   ├── clan_sync.py        # WOM group ↔ Group membership reconciliation
│   ├── group_creation.py   # Shared group-creation service (bot + web wizard)
│   ├── player_claims.py    # Shared RSN claim/unclaim service (bot + web)
│   ├── point_standings.py  # Who stands where on a clan's points board — the ONLY
│   │                       #   place that decides it (site, bot and notifications)
│   ├── entitlements.py     # Tier lookups used outside web_api
│   ├── event_rate_limits.py# Per-tier event frequency caps
│   ├── app_logger.py       # Structured JSON logger
│   └── xf/                 # XenForo DB operations
│
├── services/
│   ├── notification_service.py  # Polls notification_queue (3s), sends Discord embeds
│   ├── discord_outbox.py        # Web API enqueues → core bot drains (web_api never
│   │                            #   opens a Discord connection — hard architectural rule)
│   ├── redis_updates.py         # RedisLootTracker – incremental leaderboard updates
│   ├── realtime.py              # Publishes rt:* pub/sub + feed:recent (web SSE)
│   ├── chat.py                  # Generic threads/parties/messages/read-state domain
│   │                            #   layer — the ONLY place "may X speak for clan Y?"
│   │                            #   is answered (web96a)
│   ├── points.py                # Premium point system (award/debit ledger)
│   ├── badges.py                # Badge award engine
│   ├── event_engine.py          # Events v2: producer / matcher / apply layers
│   ├── event_lifecycle.py       # Events v2 state machine (draft → active → past) + sweep
│   ├── event_notifications.py   # Events v2 Discord routing / embed specs
│   ├── event_message_layouts.py # DB-seeded message layouts (V2 line tokens)
│   ├── event_board.py           # Live standings message, edited in place (2-min sweep)
│   ├── event_board_image.py     # Board → PNG via page_screenshot of web /board-image/[id]
│   ├── event_signup*.py         # Sign-up window, Discord prompt, pool
│   ├── event_invites.py         # Clan-vs-clan challenge: negotiation thread +
│   │                            #   system entries + DM fan-out to the invited
│   │                            #   clan's admins (best-effort by contract)
│   ├── event_team_discord*.py   # Per-team channels/categories
│   ├── event_scheduled_events.py, event_types.py, event_wom_reconciler.py
│   ├── loot_sweep.py            # `loot_sweep` event kind scoring (nested groups, decay)
│   ├── boardgame_*.py, boardgen/ # Board-game event kind: engine, effects, shop, map render
│   ├── plugin_notifications.py  # Per-player Redis inbox drained by GET /notifications
│   ├── activity_launch*.py      # Discord Activity entry-point handler + launch card
│   ├── ticket_system.py, ticket_transcripts.py  # Support tickets (Discord + web)
│   ├── suggestion_sync.py       # Discord forum → web suggestions mirror
│   ├── channel_cache.py, channel_names.py, components.py, message_handler.py
│   ├── drop_moderation.py, submission_status.py, item_totals.py, npc_totals.py
│   ├── kb/                      # Knowledgebase (see its section below)
│   ├── hall_of_fame.py, video_worker.py, page_screenshot.py, wiki.py, xf_services.py
│   └── ...
│
├── lootboard/              # Lootboard image generation
│   ├── _board_generator.py # Watchdog loop (subprocess every minute, sooner for instant redraws)
│   ├── board_generator.py  # One pass: redraws the boards that are due
│   ├── schedule.py         # Per-tier cadence (lootboard_refresh_minutes / lootboard_instant
│   │                       #   entitlements), instant-redraw debounce, posted markers
│   ├── generator.py        # generate_server_board()
│   ├── flexible_generator.py, player_board.py, timeframe.py
│   └── themes/             # PNG asset sets (gitignored)
│
├── utils/
│   ├── redis.py            # RedisClient singleton
│   ├── wiseoldman.py       # WOM API helpers
│   ├── ge_value.py         # get_true_item_value() from GE API
│   ├── value_overrides.py  # item_value_overrides table application
│   ├── npc_names.py        # npc_match_key/NPC_ALIASES/ENCOUNTER_NAME_ALIASES
│   │                       #   ← the ONLY correct way to compare two NPC names
│   ├── embeds.py           # Discord embed builders
│   ├── site_urls.py        # droptracker.io links — always built from the id
│   ├── app_emojis.py       # the bot's custom emoji, owned by the application
│   ├── rank_emojis.py      # OSRS clan rank icons, ditto (clan chat bridge)
│   ├── game_emojis.py      # ~1000 item/NPC glyphs, ditto (notification surfaces)
│   ├── format.py           # format_number(), replace_placeholders(), etc.
│   ├── encrypter.py        # Fernet webhook URL encryption
│   ├── b2_storage.py       # Backblaze B2 presigned URLs
│   ├── item_images.py, pb_rank.py, pb_blocklist.py, partitions.py, group_config.py
│   └── ...
│
├── osrs_api/               # External clients: WOM, GE pricing, semantic drop verification
├── monitor/                # systemd watchdog integration (sdnotifier)
├── games/events/task_store/# Seed data for the events task library (only default.json is tracked)
├── alembic/                # DB migration env + versions/ (committed; see CONTRIBUTING.md)
├── docs/                   # ARCHITECTURE, SUBMISSION_PIPELINE, GROUP_EXPORT_API, LOOT_SWEEP,
│                           #   REFACTOR_PLAN + event plans; archive/ holds legacy-events backup
├── scripts/                # Maintenance + backfill + seed scripts (dry-run by default,
│                           #   `--apply`/`--commit` to write; see the idiom note below)
├── tests/                  # pytest: unit/ (89 modules, ~2300 tests, CI) + integration/ (DB+Redis)
├── deploy/systemd/         # Canonical unit + timer files
├── .env.example            # All environment variable keys
└── requirements.txt
```

**Repo hygiene — do not be misled by files on disk.** The working tree carries gitignored clutter that greps will hit but git does not track: `*.bak`/`*.bak2` copies beside live modules (e.g. `data/submissions/drop.py.bak`, `api/routes/webhook.py.bak2`), `missing_images.json`, `.trash-20260706/`, `__pycache__/`, and **stale Claude worktrees under `.claude/worktrees/`** holding full older copies of the repo. Always confirm you are editing the tracked path, not a copy. `git ls-files <path>` settles it.

**Legacy:** dead entry points (screen launchers, events v1 `eventBot.py`/`worker.py`, root duplicates, `games/gielinor_race/`, `api/backup/`) were **deleted in the 2026-07-06 audit** — recover from git history or `docs/archive/legacy-events/`. Still present but not for new work: `web/` + `templates/` (old Jinja2 site, still registered as blueprints in the core bot for backward compat), and the `board_cli.py`/`timeframe_board_cli.py` subprocess helpers.

---

## API Endpoints (Quick Reference)

**Submission intake:**
- `POST /webhook` — Primary RuneLite plugin submission (rate: 100/s)
- `POST /submit` — Alias (rate: 10/s)
- `POST /manual-submit` — Web frontend submission (rate: 10/s)

**Plugin event endpoints** (identity = `player_name` + `acc_hash`, hash-first):
- `GET /notifications` — Drains the per-player Redis inbox; `?wait=N` long-polls
- `GET /event_state` — Enhanced Display HUD / Events-tab state
- `GET /events/<id>/board.png` — Server-rendered board, team-scoped, roster-gated

**Players / Groups:** `/top_players`, `/player_search`, `/player`, `/top_groups`, `/group_search`, `POST /groups/create` (`XF_KEY` auth), `/groups/guild-status/<guild_id>`, `POST /generate-timeframe-board`

**Group export** (key-authed via `export_api_key` group config; see `docs/GROUP_EXPORT_API.md`): `/groups/<id>/export/{top-players,drops,members}`

**Video:** `GET /presigned_upload_url`, `POST /video/upload-complete`

**Health:** `GET /ping`, `GET /health`

---

## Submission Processing (Summary)

A full walkthrough is in `docs/SUBMISSION_PIPELINE.md`. Short version:

1. RuneLite plugin posts `multipart/form-data` to `POST /webhook` with `payload_json` + optional screenshot
2. `api/routes/webhook.py` validates, stashes the image, and (queue mode, see below) `RPUSH`es to `webhook:queue`
3. `workers/webhook_consumer.py` routes by `type` to the processor in `data/submissions/`
4. Each processor: deduplicates → validates player/item/NPC → resolves identity → writes DB row → updates Redis leaderboard → creates a `NotificationQueue` entry → queues the submission for Events v2
5. `services/notification_service.py` (polls every 3s) builds Discord embeds and sends them to the group's configured channel

**Submission types:** `drop`, `pb`, `clog`, `ca`, `pet`, `quest`, `experience`, `death`, `diary`, `slayer`, `adventure_log`, `pvp_kill` (webhook.py accepts aliases — `npc`/`other`→drop, `player_death`→death, `achievement_diary`→diary, …). A player kill arrives as a `drop` bundle tagged `source_type=pvp`; `data/submissions/pvp.collapse_pvp_bundle` folds it into one `pvp_kill` before routing, so it never touches the NPC drop pipeline.

---

## Key Architectural Rules

**WOM is the identity source of truth.** A `Player` row is only created once WOM confirms the account exists; never trust a submitted `player_name` alone. **But the intake hot path does not call WOM per submission** — resolution is cached/deferred and `droptracker-player-updates` handles refresh on its own cadence.

**Never write a `<:name:id>` emoji into a message.** A guild emoji costs the *sending bot* `USE_EXTERNAL_EMOJIS` in the destination channel, and where that permission is missing the message does not degrade — the reader sees the raw `<:supporter:123>`. Add a key to `utils/app_emojis.SPECS` and call `emoji()` / `partial_emoji()`; `scripts/seed_app_emojis.py` uploads them as **application** emojis (no permission, 2000 per app) and writes `static/app_emojis.json`. The core bot and the Hall of Fame bot are **separate Discord applications** and `services/hall_of_fame.py` runs in both, so the map is keyed by profile and each process declares its own with `use_profile()` at startup. Every key carries a Unicode fallback, so an unseeded app renders sensibly rather than blankly. (`utils/rank_emojis.py` is the same idea for the ~270 clan rank icons, and `utils/game_emojis.py` for ~1000 item/NPC glyphs — each with its own map.)

**Three emoji sets share the core application's 2000 slots**, each with its own seeder and its own `--prune`: `rank_*` (270, `seed_rank_emojis.py`), `item_*`/`npc_*` (1000, `seed_game_emojis.py`) and the `SPECS` keys (44: UI + clan-chat-bridge game icons, account-type badges and `skill_*` level-up icons, `seed_app_emojis.py`). The app sat at 1994/2000 on 2026-10-19. Prune decides "not mine" from a name prefix, so **a new prefixed set must be added to `seed_app_emojis.OTHER_SET_PREFIXES`** or the next run of that seeder deletes it wholesale (`tests/unit/test_game_emojis.py::TestSeedersDoNotDeleteEachOther` fails the build if it is not). The item/NPC set is *deliberately incomplete* — 1000 of 29k items — so `emoji_for_item()`/`emoji_for_npc()` returning `None` is the normal path and callers render the bare name; there is no Unicode fallback, because nothing stands in for "Twisted bow". Which entities are in it is a decision, not a config: `scripts/rank_game_emojis.py` derives it from notification history and writes `data/game_emojis.json` (committed, reviewable); the seeder writes `static/game_emojis.json` (the upload receipt).

**Site links are built from the id, never from a name** — `utils/site_urls.py`. OSRS names carry spaces, and Discord's `[label](url)` parser ends the URL at the first space, so a name-derived URL renders as broken text for exactly the players whose names have a space. The reader only ever sees the label.

**Compare NPC names only via `utils/npc_names.py`.** `npc_match_key()` folds spelling, articles and aliases ("The Gauntlet" / "Crystalline Hunllef" / "gauntlet" → `gauntlet`). Chest/collective encounters attribute ALL loot to one canonical NPC row (Barrows brothers → `Barrows`, the Moons → `Lunar Chest`), so a raw display name is frequently not a real drop source.

**High-value drop verification.** Drops > 1M GP trigger a semantic check via the OSRS Wiki API (backed by OpenAI) to confirm the item can actually drop from the stated NPC. Fail-open by design. See `data/submissions/drop.py`.

**Deduplication is multi-layered.** Each submission includes a `unique_id` (GUID), checked against an in-memory cache (up to 1000 entries per type), then against the DB for duplicates within the past hour.

**Seasonal / League worlds are mirrored.** All submission types have `seasonal_*` DB tables, and group configs use `seasonal_`-prefixed keys. The payload's `world_type` selects the tables.

**Notification flow is async.** Processors write to `notification_queue`; they never send Discord messages directly.

**The Web API never opens a Discord connection.** `web_api` enqueues into `discord_outbox`; the core bot drains it. Anything needing the gateway belongs in a bot, not a route.

**Request bodies are capped app-wide at 28 MiB** (`MAX_CONTENT_LENGTH` in `web_api/create_app`, raised from Quart's 16 MiB default for the 25 MB file-transfer uploads). Anything larger is rejected by Quart before the route runs — the endpoint's own friendlier cap never gets a say — so a new upload endpoint above that size needs this raised too. Per-file limits live on the endpoints (`file_transfers` 25 MB, `uploads/proof` 10 MB); nginx allows 1024M on the site host, so this is the binding constraint.

**Fast-accept intake is LIVE.** `WEBHOOK_QUEUE_MODE=true` in the production `.env`: `/webhook` validates + stashes + `RPUSH`es in ~50 ms and `workers/webhook_consumer.py` does the real work. (`.env.example` still ships `false` for fresh installs; `docs/REFACTOR_PLAN.md` describes the pre-queue behaviour.) Consequence: changing a processor requires restarting **`droptracker-webhook-consumer`**, not `droptracker-api`.

**Events v2 pipeline.** Processors call `services/event_engine.queue_submission()` (LPUSH `events:submissions`, gated on `events:active`); `workers/event_consumer.py` matches against active event tasks (pure `match_task()`), applies progress/bingo/team points, and routes Discord notifications via `services/event_notifications.py`. Each event's `submission_policy` gates credit by intake path (envelope `used_api` flag): `all` (default), `confirm_non_api` (non-plugin submissions land as pending completions), or `api_only`. Lifecycle transitions live in `services/event_lifecycle.py`; the admin surface is `web_api/routes/events.py` + `event_admin.py` + `event_discord.py`. Event **kinds** beyond the default task/bingo model: `loot_sweep` (`services/loot_sweep.py`, `docs/LOOT_SWEEP.md`) and the board game (`services/boardgame_*.py`, `services/boardgen/`).

**Agents never publish updates, pop-ups or site-wide posts.** Staff updates are written in `/admin/notices` (web130a): a notice can be a targeted pop-up, a public news post, and a Discord post in HQ's #news (important) or #updates (smaller changes), and only the owner sends one out. Propose one only with `scripts/leader_updates.py draft --title ... --body-file ... [--audience leaders|owners|everyone|staff] [--post] [--discord news|updates] --apply`: it waits in "Waiting for your review" and DMs the owner, who edits it, approves it or sends it back. Never set a notice or announcement live/published yourself, call the send/approve endpoints, mint a session to do it, or queue `news_post` outbox rows (`services/leader_updates.py`).

**Maintenance scripts follow one idiom:** dry-run by default, `--apply`/`--commit` to write, idempotent. Run the dry-run, show the owner, then apply.

---

## Billing

**Stripe is the provider.** `web_api/billing.py` abstracts it and falls back to a `manual` provider when `STRIPE_SECRET_KEY` is unset (checkout grants the tier immediately, no portal). Subscription state is only ever changed by the provider webhook (`POST /api/v1/webhooks/billing`), never by the client. `web_api/payments.py` writes the `subscription_payments` ledger, idempotent on `external_id`.

**`web_api/routes/paypal_ipn.py` is legacy, not the current path.** XenForo-era PayPal agreements have `droptracker.io/payment_callback.php` baked in and cannot be re-pointed, so the Next.js app rewrites that exact path to this handler, which does what XF's callback + downgrade cron used to. Do not build new billing on it.

---

## Database Overview

Two MySQL/MariaDB databases: **`data`** (application) and **`xenforo`** (forum, read/write).

Core models: `Drop`, `Player`, `User`, `Group`, `Guild`, `GroupConfiguration`, `NotificationQueue`, `NotifiedSubmission`, `ItemList`, `NpcList`, `PersonalBestEntry`, `CollectionLogEntry`, `CombatAchievementEntry`, `PlayerPet`, `QuestCompletionEntry`, `PlayerDeath`, `DiaryCompletion`, `VideoUpload`, `GroupEmbed`, `Webhook`

Model families (~90 tables):
- **Events v2** (`db/models/events.py`): `Event`, `EventTask`, `EventTeam`, `EventTeamMember`, `EventBingoCell`, `EventBingoCompletion`, `EventCompletion`, `EventProgress`, `EventTaskLibraryItem`, `EventChannel`
- **Chat** (`db/models/chat.py`, web96a): `ChatThread`, `ChatParticipant`, `ChatMessage`, `ChatRead`. Generic threaded messaging anchored to an arbitrary `(subject_type, subject_id)`; participants are **parties** (a clan, spoken for by any of its authorized admins) rather than users, and which humans a group party resolves to is derived live, never stored
- **Points** (`group_points.py`): `PlayerPoints`, `GroupPointConfig`, `GroupPointMods`, `GroupPointTimedEvent`, `GroupPointSeason`, `GroupPointBlacklist`
- **Web/admin** (`web.py`): `GroupAdmin`, `GroupEventManager`, `Announcement`, `DiscordOutbox`, `AuditLog`, `DocsPage`; plus `UserConfiguration`
- **Support**: `Ticket`, `TicketMessage` (`tickets.py`); suggestions mirror tables
- **Badges** (`badge.py`): `Badge`, `PlayerBadge` (unique `(badge_id, group_key, active_key)`)
- **Subscriptions** (`subscriptions.py`): `SubscriptionTier`, `GroupSubscription`, `SubscriptionPayment`
- **Moderation / valuation**: `DropGroupModeration`, `ItemValueOverride`
- **Knowledgebase** (`knowledgebase.py`): `kb_documents`, `kb_chunks`, `kb_ingest_state`
- **Split tracking**: `DropSplit`
- **Seasonal mirrors**: `Seasonal{Drop,PersonalBestEntry,CollectionLogEntry,CombatAchievementEntry,PlayerPet,QuestCompletionEntry}`
- **Analytics** (`analytics.py`): `PlayerItemHourlyTotals`, `PlayerNpcHourlyTotals`, `GroupRecentDrops`, `PlayerDailyAggregates`, `PlayerLootData`, `PlayerExperience`, `HistoricalMetrics`

See `db/models/` for ORM definitions and `docs/ARCHITECTURE.md` for the schema reference.

**Redis key patterns** (see `services/redis_updates.py`, `services/realtime.py`, `web_api/common.py`):
- `leaderboard:{YYYYMM}` — Monthly global sorted set (player_id → total loot GP)
- `leaderboard:{YYYYMM}:group:{gid}` — Per-group monthly
- `leaderboard:{YYYYMMDD}` / `leaderboard:{ISO-week}` / `leaderboard:all` — Daily / weekly / all-time
- `player:{player_id}:{YYYYMM}:total_loot` — String: total GP this month
- `rt:{scope}` where scope ∈ `global` | `feed` | `group:{id}` | `player:{id}` | `npc:{id}` | `event:{id}` | `chat:{id}` | `user:{id}` — Pub/sub for web SSE (`GET /api/v1/stream`). `chat:` carries message bodies and is membership-gated at subscribe time; `user:` carries badge hints only and compares identities (unlike `player:`, which merely requires *a* session)
- `feed:recent` — Capped list backing the live drop ticker (`GET /api/v1/feed/recent`)
- `events:submissions` / `events:active` — Events v2 queue + active-event gate
- `plugin:notify:{player_id}` — Per-player in-game notification inbox
- `webhook:queue` — Fast-accept intake queue (live)

---

## Common Group Configuration Keys

Stored in `group_configurations` (key-value per group). The authoritative schema — ~59 keys with types, defaults and limits — is `web_api/config_registry.py`; add new keys there (and in the frontend's `packages/api-types`), never hardcoded in a form.

| Key | Purpose |
|---|---|
| `channel_id_to_post_loot` | Drop notification channel (per-type overrides: `channel_id_to_post_{levels,pb,ca,pets,quests,clog,deaths,diaries,slayer}`) |
| `notify_slayer_tasks` / `slayer_excluded_masters` | Slayer task announcements (off by default); skipped masters are comma-separated `SLAYER_MASTER` ids, and no row = Turael/Aya + Spria (`utils/slayer_masters.excluded_master_ids_from_config`) |
| `minimum_value_to_notify` | GP threshold for drop announcements (default: 2,500,000) |
| `only_send_messages_with_images` | Require screenshots before notifying |
| `send_stacks_of_items` | Announce stackable items (e.g. runes) |
| `lootboard_channel_id` / `lootboard_message_id` | Where to post the lootboard |
| `repost_lootboard` | Delete + repost vs. edit existing message |
| `split_gp_tracking` | Enable GP split tracking for raids |
| `loot_board_type` | Visual theme for the lootboard |
| `export_api_key` | Enables the key-authed group export API |
| `activity_launch_channel` | Channel for the standing "Open DropTracker" activity card |
| `seasonal_*` prefixes | Same keys but for League/Seasonal worlds |

---

## Development Setup

```bash
# 1. Install deps  (target Python 3.11 — see the version gotcha above)
pip install -r requirements.txt -r requirements-dev.txt

# 2. Configure
cp .env.example .env
# Fill in: DB_USER, DB_PASS, BOT_TOKEN (or DEV_TOKEN), WOM_API_KEY,
#          XF_KEY, ENCRYPTION_KEY, WEBHOOK_TOKEN, etc.

# 3. Database
cp alembic.ini.template alembic.ini
# Edit alembic.ini sqlalchemy.url with DB credentials
# NOTE: the oldest revisions assume tables that predate Alembic, so a
# fresh clone cannot `alembic upgrade head` from zero. Get a schema dump
# from a maintainer, then `alembic upgrade head`.

# 4. Start individual processes (dev)
python -m api.app                     # intake API :31323
python -m web_api.app                 # website API :31325
python -m bots.main                   # core Discord bot
python -m workers.webhook_consumer    # REQUIRED to process intake in queue mode
python -m workers.event_consumer      # events v2 consumer
python -m lootboard._board_generator  # lootboard generator
```

**Tests:**

```bash
./venv/bin/python -m pytest tests/unit -q          # fast, fully mocked — what CI runs
./venv/bin/python -m pytest tests/integration -q   # needs live MySQL + Redis
```

`tests/conftest.py` loads the **real** ORM models: `db` is registered as a real package without running `db/__init__.py`, so every `db.*` submodule imports normally and a new model or column needs no test setup. Only side-effecting modules stay MagicMocks (`db.ops`, `db.app_logger`, `db.clan_sync`, `db.group_creation`, `db.xf`), and the session factories (`Session`, `session`, `db_session`) are mocks, so no unit test can reach a database. **Never run DB I/O at model import time** (`Table.create(engine)` and the like); `tests/unit/test_orm_models.py` checks mappers and MySQL DDL for every model. Every `web_api.create_app()` in the suite returns ONE shared app (built once per session, it was 6 of 8.5 minutes); a test that changes what create_app itself reads (env vars, blueprints) builds its own with `web_api.create_app.fresh()`. CI runs the suite with `-n auto` (pytest-xdist), so parametrize values must be deterministic across processes (no timestamps, no set ordering). To record rows a route builds, use the `model_spy` fixture (real rows, recorded kwargs) instead of a hand-made fake class. `services` is still a stub package: route modules must lazy-import `services.*` **inside** handlers, and enum/tuple `in` checks against stubbed `services` values silently fail (monkeypatch real tuples in endpoint tests).

Production is managed via systemd: `systemctl status 'droptracker-*'`. `STATE=dev` in `.env` uses `DEV_TOKEN` instead of `BOT_TOKEN` (prod is `STATE="live"`). Dev API port is 31324 (`droptracker-api-dev`).

**Before assuming code or schema state on this box, check live reality** (`alembic current`, `systemctl show <unit> -p ActiveEnterTimestamp`, probe `:31325`) — the owner deploys, migrates and commits mid-session. Prod mutations need explicit approval.

---

## Where to Look for What

| Task | Start here |
|---|---|
| Change how drops are processed | `data/submissions/drop.py` (restart `droptracker-webhook-consumer`) |
| Change how any other submission type works | `data/submissions/<type>.py` |
| Change intake endpoint behavior | `api/routes/webhook.py`, `workers/webhook_consumer.py` |
| Plugin in-game notifications / HUD | `services/plugin_notifications.py`, `api/routes/notifications.py` |
| Add/modify a Discord slash command | `commands/user.py`, `commands/admin.py`, `commands/group_admin.py` |
| Change notification embed format | `utils/embeds.py` + `db/models/embed.py` (GroupEmbed) |
| Put an item or NPC icon inside a message | `utils/game_emojis.py` (`emoji_for_item`/`emoji_for_npc`, name **or** id); regenerate the set with `scripts/rank_game_emojis.py --report` then `--write`, upload with `scripts/seed_game_emojis.py` |
| One post for a batch (a kill's drops, a burst of collection log slots or CAs) | `services/combined_notifications.py` (rules, Redis bundle tally, item grid); opt-in per type via `combine_notification_types`. Intake stamps `_bundle_id` in `api/routes/webhook.stamp_drop_bundle`, the consumer marks the bundle done; the queue side is `NotificationService._combine_siblings` / `_build_combined` (followers settle to the lead's outcome). Modify Entry on a combined post offers a drop picker and never rebuilds, hides or deletes the shared message for one drop (`entry_modifier._shares_message`) |
| Notifications sent as Components V2 instead of an embed | `services/component_layout.py` (DSL, defaults, token docs, pilot allowlist) + `web_api/routes/notification_layouts.py`; the send-path branch is `NotificationService._try_send_component_layout` |
| Site-wide default notification designs (template group 1: embeds, event layouts, component starting layouts) | `web_api/routes/notification_defaults.py` (staff editor behind the web's `/admin/embeds`); quest/death/diary/slayer have no stored default and use `NotificationService._build_default_*_embed` |
| Change event message wording/layout | `services/event_message_layouts.py` (DB-seeded — reseed on default change) |
| Change leaderboard ranking logic | `services/redis_updates.py` |
| PvP kills: intake, counting rules, standings, board, messages | `data/submissions/pvp.py` (collapse + processor + PvP deaths), `db/models/pvp.py` (`pvp_kills` / `pvp_kill_items` / `pvp_kill_groups`, web136a), `services/pvp_standings.py` (`pvp:` Redis namespace; `scripts/rebuild_pvp_standings.py` rebuilds it), `lootboard/pvp_board.py` + `services/pvp_lootboard_poster.py` (board kind `pvp` in `lootboard/schedule.py`), `web_api/routes/pvp.py`. Settings are the registry's `pvp` category; `channel_id_to_post_pvp` has NO drops-channel fallback |
| Change lootboard image layout | `lootboard/generator.py` or `lootboard/flexible_generator.py` |
| Add/change DB schema | Alembic migration in `alembic/versions/` (commit it with the model; `alembic heads` must print one) |
| NPC name matching / aliases | `utils/npc_names.py` |
| Item valuation | `utils/ge_value.py`, `utils/value_overrides.py`, `web_api/routes/item_values.py` |
| Change group configuration options | `web_api/config_registry.py` (+ frontend `packages/api-types`) |
| Rename a group (name lives in 4 places) | `db/group_rename.py` — every rename path must go through it |
| Clan points: awarding | `data/submissions/point_awards.py`, `db/models/group_points.py`, `web_api/routes/points.py` (settings) |
| Clan points: changes made from Discord (`/add-group-points`, `/remove-group-points`, "Modify Entry") | `commands/group_admin.py`, `services/entry_modifier.py`. Replies are public by default; `points_ephemeral_messages` makes them private (read only via `utils/group_config.points_replies_ephemeral`). The Modify Entry menu itself is always private: its buttons have no permission check |
| Clan points: any total, rank or board shown to anyone | `db/point_standings.py` — current members only, RSNs optionally combined per Discord user (`points_combine_accounts`). Never write a fresh `SUM(amount)`; Discord surface is `commands/points.py` + `services/points_cards.py` |
| Premium feature credits (a different ledger) | `services/points.py` |
| Video upload flow | `api/routes/video.py`, `services/video_worker.py`, `utils/b2_storage.py` |
| XenForo integration | `db/xf/`, `services/xf_services.py` |
| Events v2 (tasks, bingo, teams) | `services/event_engine.py`, `workers/event_consumer.py`, `web_api/routes/events.py`, `db/models/events.py` |
| Loot Sweep events | `services/loot_sweep.py`, `docs/LOOT_SWEEP.md` |
| Lightning rounds (timed bonuses inside any event kind) | `services/event_lightning.py` (rules, scoring, announcements, templates; read its header first), `web_api/routes/event_lightning.py`, tables `web_event_lightning_rounds` / `_awards` (web194a). A planned round is secret: every reader goes through `visible_rounds` or an admin gate. Web: `lightning-rounds-manager.tsx`, `lightning-rounds-card.tsx` |
| Submit cards (up to 10 per clan, each its own channel and wording) | `db/models/submit_card.py`, `web_api/routes/submit_cards.py`, `services/submit_panel_core.py` / `submit_panel_discord.py` |
| Board-game events | `services/boardgame_*.py`, `services/boardgen/` |
| Event Discord surfaces | `services/event_notifications.py`, `event_board.py`, `event_team_discord.py`, `event_signup_discord.py` |
| Discord Activity backend | `services/activity_launch*.py` (frontend lives in the web repo) |
| Badges | `services/badges.py`, `db/models/badge.py`, `web_api/routes/badges.py` |
| Discord roles for tiers + Bug Testers (main server) | `services/discord_roles.py` (rules, role specs); synced by the webhook bot; `/bug-tester` in `commands/bug_tester.py`; `scripts/seed_discord_roles.py` / `sync_discord_roles.py` (dry-run by default) |
| Dev instance: tester roster, mirror, setup | Production is the only source of Bug Testers. `services/tester_roster.py` (snapshot, seal, apply) → `workers/dev_sync.py` (prod pusher) → `api/routes/dev_sync.py` (dev receiver); `db/badge_groups.py` (`BADGE_GROUPS`: badge-driven group members); `services/edge_config.py` + `edge/intake-capture` (Off / Bug testers / Everyone mirror, `EDGE_TESTER_KEY` digests); dev box setup after every restore: `scripts/dev_instance.py check` / `all --apply` |
| Tester client builds: Bug Tester download, staff view, who ran which plugin version | `web_api/routes/tester_builds.py` (`/tester-builds`, `/admin/tester-builds`; gate is `deps.is_bug_tester` or developer); `utils/tester_builds.py` reads what the private build job publishes under `TESTER_BUILDS_DIR` (the only reader, never trusts the files); `utils/plugin_versions.py` (`record_sighting`, after commit on both intake transports); `db/models/tester_builds.py` (`plugin_test_downloads`, `player_plugin_versions`); the job reports through `scripts/tester_build_report.py` |
| Website API endpoint (`/api/v1/...`) | `web_api/routes/<area>.py`; auth/roles in `web_api/deps.py` |
| Website auth/session | `web_api/session.py` (JWT), `web_api/routes/auth.py` (Discord OAuth) |
| Live drop feed / SSE | `services/realtime.py` (publish), `web_api/routes/realtime.py` (stream) |
| Subscriptions / billing | `web_api/billing.py` (Stripe), `payments.py`, `routes/subscriptions.py` |
| Data API keys: asking for one, staff approval, the docs' example responses | `db/api_key_requests.py` (rules; request opens an `api_token` ticket), `services/api_key_requests_discord.py` (ticket card + Approve/Deny, webhook bot), `web_api/routes/api_keys.py`; `scripts/capture_api_examples.py --write` regenerates the web repo's `lib/api-examples.json` for `/docs/api` |
| Data API: a group key reading a member before the next roster sync (`POST /v2/groups/{id}/members/confirm`) | `data_api/routes/members.py` (authorizes, rate-limits, forwards) → `web_api/routes/member_confirm.py` (checks that one player with `utils/wiseoldman.player_in_wom_group`, then `Player.add_group`). WOM stays the authority; never add a member it does not list |
| Tickets / suggestions | `services/ticket_system.py`, `services/suggestion_sync.py`, `web_api/routes/{tickets,suggestions}.py` |
| Group creation / RSN claims | `db/group_creation.py`, `db/player_claims.py` (shared by bot + web) |
| Owner's Android admin widget (device pairing + token-gated summary) | `web_api/routes/admin_widget.py` (`/admin/widget-tokens`, `/admin/widget/summary` — the only endpoint a `dtw_` token opens; owner must still be superadmin), `db/models/admin_widget_token.py` (web128a, SHA-256 only); web BFF `/api/widget/admin` + page `/admin/widget`; the app itself lives outside both repos at `~/droptracker-widget` |
| Player stat history (XP, boss KC over time) and the official hiscores poller | `utils/stat_snapshots.py` is the ONLY reader/writer of `player_stat_snapshots` (plugin rows from state sync, hiscores rows from the poller; flagged rows are never a baseline, pinned rows survive retention); `utils/osrs_hiscores.py` (client + the shared request gate: a self-tuning pace with a 300 ms floor platform-wide, breaker, daily cap), `utils/hiscores_schedule.py` (who is due), `services/hiscores_poller.py` (loop in `droptracker-player-updates`); retention in `utils/stat_snapshot_retention.py`. Nothing scores from these rows yet (dev tracker project 40) |
| EHP / EHB computed here, and the shadow comparison with Wise Old Man | `utils/efficiency.py` (literal port of WOM's algorithm; rates in `data/efficiency/rates.json`, synced by `scripts/sync_wom_efficiency.py` from the wom-sync timer; parity fixture in `tests/unit/test_efficiency.py`). Each stats consumer has a switch, `wom` / `shadow` / `ours`: `utils/stats_shadow.py` + `scripts/stats_source.py` (show/set; `ours` is the owner's call, never an agent's); comparisons land in `stats_shadow_diffs` and are read with `scripts/stats_shadow_report.py`. `services/player_stats.py` answers from our store in WOM's row shape |
| Wise Old Man's API shape over our own stats (`api.droptracker.io/wom/v2/...`) | `data_api/routes/wom.py` + `wom_more.py` (read them first: rules, what is and is not offered), shapes in `services/wom_format.py` (pure), derived data in `services/stat_derivations.py` (loop in `droptracker-player-updates`: gains per period in Redis `wom:delta:*`, `player_records`, `player_achievements`, `group_activity`), renames recorded by `db/models/name_changes.py`, narrow WOM fallback in `services/wom_fallback.py`. Player ids are WOM's; no competitions; only tracked players. Check against WOM with `scripts/wom_api_parity.py <wom group id>`; achievement definitions come from `scripts/sync_wom_achievements.py` |
| Player renames: who decides the stored name, name history, telling Wise Old Man | `utils/name_changes.py` (read its header first). A hash-authed submission under a new name renames the row at once (`ensure_player_and_auth`), but only when WOM resolves the new name: a name that is not on the hiscores is never adopted on the hash alone, because one hash also submits for a second character (Hardcore Worlds); and only when the hiscores know the new name now (`submitted_name_is_live`), because the plugin sends its cached, possibly old, name while the local player is not loaded. A submission whose hash does not match the row never renames it. The WOM roster sync (`utils/wiseoldman.fetch_group_members`) must not copy back a name the account left: `wom_name_is_stale` / `name_left_by` (Redis `rsn:plugin_confirmed`, `rsn:left`). Proven renames queue for WOM's `POST /names` (`wom:namechange:queue`, drained in `droptracker-player-updates` only while the `wom_name_change_submit` flag is on). History is `player_name_changes`, written by the flush listener in `db/models/name_changes.py`; profiles show it folded per name (`previous_names`). `scripts/clean_name_change_flaps.py` repairs rows written before the guard. The WOM id stays the identity; none of this moves one |
| Year-end Wrapped: the per-player story, its preview gate, the GIF/video renders and the DM | `services/wrapped.py` (story engine: facts, luck model + crowd calibration, persona, slide choice; stored as `recap_snapshots` scope `wrapped`), `scripts/generate_wrapped.py` (batch: compute / calibrate / rescore), `web_api/routes/wrapped.py` (reads + "make my video"; 404 to all but staff until `wrapped:public:{year}`), `services/wrapped_media.py` (Redis render queue, signed capture links, B2 `wrapped/`), `services/wrapped_capture.py` (STANDALONE frame capture + ffmpeg, no app imports), `api/routes/wrapped_render.py` + `scripts/wrapped_render_worker.py` (the worker on the owner's PC), `scripts/queue_wrapped_media.py` (paid groups' claimed accounts), `scripts/deliver_wrapped.py` (players: DM only if `dm_monthly_recap` is on, accounts per `recap_accounts`; clans: owner DM + post in the monthly recap channel; dry run by default; `--apply` refuses until the year is public and waits per recipient for its renders; run every 15 min by `droptracker-wrapped-delivery.timer`). Web: `app/wrapped`, `app/wrapped-image`, `components/wrapped` |
| Is a pipeline still doing its work? (dead-man alerts) | `utils/deadman.py`: the registry of recurring pipelines and their cadence; bot tasks take `@deadman.task(name)` under `@Task.create`, loops call `deadman.beat(name)` after a good pass. `scripts/health_watch.py` reads it, and also every enabled `droptracker-*.timer`'s last result from systemd. A new recurring job = a registry row + a beat |
| What is on disk but not live, and releasing it in the right order | `python -m scripts.release status` / `plan [--files ...]` / `apply --yes` (owner's call). Units report the repo files they actually loaded (`utils/loaded_modules.py`, Redis `release:loaded:*`); restart order is the `UNITS` tiers in `scripts/release.py`; `apply` refuses while loaded files are uncommitted. **Releases are automatic**: `scripts/auto_release.py` (timer, every 10 min, as `debian`) restarts stale units once their code is committed, pushed, unchanged for 15 min and passing `tests/unit` (and the web `npm test` for a site deploy) at that commit, then DMs the owner what went live. So commit and push only what is ready for production. Pause: `touch logs/auto_release.paused`; why it is holding: `logs/auto_release_state.json` or `--dry-run`. health_watch pages when code sits on disk not live for 12 h, with the hold reason |
| Rolling something out gradually (staff, some groups, a share of users) | `services/feature_flags.py`: declare the flag in `FLAGS` (key, description, safe default, client-visible?), gate with `is_enabled(key, user_id=, group_ids=, is_staff=)`. State lives in `feature_flags` / `feature_flag_targets` (web179a), edited at /admin/flags (superadmin, audit-logged). Order: everyone > user/group target > staff > stable % rollout > default. Website reads `GET /api/v1/flags`. Don't invent another allowlist |
| Product analytics (feature use, sign-up paths, clan retention) | `services/product_analytics.py`: declare the name in `EVENTS`, call `track(name, user_id=, group_id=, props=)` (one RPUSH, never raises) or `track_daily` for once-a-day "active" signals. `scripts/flush_analytics.py` (timer every 5 min) moves `analytics:queue` into `analytics_events` (web180a) and prunes past 400 days. Website beacon: `POST /api/v1/analytics/beacon`, only while the `product_analytics_beacon` flag is on. Report: `GET /api/v1/admin/analytics`. No IPs, user agents or free text |
| Reacting to things that happen (the shared activity stream) | `services/activity_stream.py`: every `services/realtime` publish is mirrored into the Redis Stream `activity` (same envelope as SSE, last ~100k) while the `activity_stream_publish` flag is on. New consumers use `Consumer(group, name, types=...).run(handler)`: at-least-once, so handlers are idempotent on the entry id. `python -m services.activity_stream status` shows lag; health_watch pages on a group 20k behind |
| Owner's project/task board (agents: log progress here) | `scripts/project_tracker.py` (CLI — `list`/`show`/`add-task`/`task-status`/…), `web_api/routes/dev_tracker.py`, `db/models/dev_tracker.py`; UI at `/admin/projects` |
| Tracker inbox: tickets, bugs and suggestions that still need a reply, a decision or a "this is fixed" follow-up | `services/dev_inbox.py` (the state rules, the only place they live), `dev_inbox_items` (web167a), `/api/v1/admin/dev/inbox`; UI at `/admin/projects/inbox`. **After shipping a fix for a report, record it**: `scripts/project_tracker.py inbox-fixed {bug\|suggestion\|ticket} <id> --ref <sha>` (a commit message that says "bug #N" / "suggestion #N" / "ticket #N" is picked up without it). `inbox-link` ties a report to the task covering it; `inbox` lists what is open. Agents never reply to the reporter themselves |
