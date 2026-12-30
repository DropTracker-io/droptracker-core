# SOTW / BOTW — the `sotw` / `botw` competition event kinds (web105a)

Skill of the Week / Boss of the Week: a time-boxed race — most XP gained in
one skill (`sotw`) or most KC gained at one boss / NPC group (`botw`) between
the event's start and end — run between INDIVIDUALS or between the event's
TEAMS (see "Team races"). Any duration ("of the
Week" is branding). Feature parity with WiseOldMan's competition bot
(lifecycle announcements, standings) plus DropTracker-only enrichments:
live plugin tracking between hiscores updates, a self-updating Discord
leaderboard message, and **bonus points** awarded from plugin submissions with
proof attached — pets, sub-threshold kill times, gained milestones, and
anything else the event task builder can express, scoped to the raced target.

This file is the maintained spec. The two kinds share one implementation;
the kind only pins the metric family (`skill` vs `boss`) and presentation.

## Architecture (what an event is made of)

Following the loot_sweep recipe — almost no new storage:

- **One hidden task, `type: "competition"`** carrying the whole scoring
  config in its `config` JSON (below). Every crediting envelope lands on
  this ONE task, so per-player standings fold from a single ledger. It
  never "completes" (`EventProgress.completed` stays False; `record_match`
  would stop recording otherwise). Managed only through the event's
  competition settings — the generic task routes 422 on it
  (`validate_task_payload`, the PATCH/DELETE guards), and serializers flag
  it `"managed": true`.
- **One roster team** ("Participants") on an individual race — a team
  race uses the event's ordinary teams instead (see "Team races").
  Participation mode lives nowhere new: `team.auto_clan` IS the fact — `whole_clan` sets
  `auto_clan=True, group_id` (the matcher expands the clan's current
  membership; `sync_auto_clan_rosters` mirrors it, its `clan_vs_clan` gate
  widened to admit competition kinds), `signup` leaves a plain team with
  `formation_mode="auto_assign"` so the existing sign-up flow places
  players with no team-pick step. Activation requires ≥1 team — the
  scaffold satisfies it.
- **One `web_event_competitions` row** (1:1, hosted rows too): WOM linkage
  + sync state + the standings cache for WOM participants with no DT
  account + the frozen `final_standings`. `wom_competition_code` is a
  SECRET (created mode's edit/delete credential) — never serialized,
  excluded from every payload.
- Scaffold lifecycle: `services/competition_setup.py::ensure_competition_scaffold`
  (create/PATCH/activation-heal), `remove_competition_scaffold` (draft kind
  switch away). Config and source mode lock at activation (409).

## Task config (`services/competition.py` is the parser + pure scoring)

```jsonc
{ "kind": "competition",
  "metric_kind": "skill" | "boss",
  "skill": "mining",                    // sotw; wom_skill_metric-validated ("overall" deferred)
  "npcs": ["Dagannoth Rex", "..."],     // botw; ≤10, canonical NpcList names, aliases expanded
  "ranking": {
    "mode": "gained" | "points",        // gained = WOM-parity board, bonuses a side column
    "gained_per_point": 10000           // points mode: floor(gained/rate) + bonuses, one ranking
  },
  "bonus_rules": [                      // ≤12, mixed freely
    { "id": 1, "type": "pet", "points": 50, "max_awards": 1,
      "pets": ["Rock golem"] },         // auto-filled: sotw = the skill's
                                        // skilling pet, botw = whatever the
                                        // raced boss drops (wiki drop tables)
    { "id": 2, "type": "time_under", "npc": "Dagannoth Rex",
      "threshold_ms": 25200, "points": 5, "max_awards": 3 },  // per-player cap
                                        // (1..100). Any rule may add
                                        // "unlimited": true (stored only when
                                        // on) to pay every time; max_awards
                                        // is kept so the toggle can go back
                                        // off. Scored as UNLIMITED_AWARDS;
                                        // single-award task rules drop it.

    // ANY criteria the task builder can express, embedded verbatim and
    // evaluated by the engine's own match_task against a synthetic task dict.
    { "id": 3, "type": "task", "points": 40, "max_awards": 1,
      "label": "The full Zulrah set",
      "task": { "type": "item_collection", "target": null, "target_value": 3,
                "config": { "kind": "all_of", "items": [...],
                            // INJECTED by the validator — never trusted from
                            // the client. This is the scoping guarantee.
                            "item_npcs": { "Tanzanite fang": ["Zulrah"], ... },
                            "clog_sources": true } },
      // Derived ONCE at write time so services/competition.py needs no task
      // vocabulary, and a config whose shape drifts can't rewrite history.
      "progress_kind": "distinct",      // count|distinct|groups|any_path|points
      "need": 3,                        // progress units per award
      "kinds": ["drop", "clog", "pet"], // envelope pre-filter
      "scope": ["Zulrah"] },            // display only

    // A drop bonus that prices each item on its own (suggestion #312). The
    // task is an item list with per-item points; `drops.mode` picks the fold:
    // "every" (each drop pays) or "distinct" (each item pays once per player,
    // optional "set_bonus" for the full list). max_awards caps DROPS, not
    // points. A rule without `drops` folds exactly as it always has.
    { "id": 5, "type": "task", "points": 1, "max_awards": 10,
      "drops": { "mode": "every" },
      "task": { "type": "item_collection", "target_value": 1,
                "config": { "kind": "point_collection", "items": [
                  { "item_name": "Magic fang", "points": 25 }, ...] } } },

    // Gained milestones. Zero ledger rows — folded straight off `gained`, so
    // they cannot double-count and need no matcher.
    { "id": 4, "type": "milestone", "step": 100, "points": 10,
      "max_awards": 20 }
  ] }
```

Validation: `web_api/routes/event_task_validation.py::validated_competition_config`
(bounds mirrored from `services/competition.py`; `tests/unit/
test_competition_validation.py::TestBoundsMirror` keeps the copies honest).

## Scoring (pure-from-ledger, like loot_sweep)

- Matcher (`event_engine.match_task` competition branch): `experience`
  envelopes → the existing xp baseline fold; `drop`/`wom_kc` → the existing
  per-NPC KC watermarks (plugin+WOM merge by MAX, never sum — no double
  counting); `pet` (duplicates too, unless the rule says
  `duplicate_pets: false`) → a bonus row; `pb` (EVERY kill time is
  queued) → one bonus row PER qualifying time tier (`match_task_all` — a
  0:48 kill under both "sub-1:00" and "sub-0:50" awards both).
- **`task` rules** are the whole task-builder vocabulary for one new rule
  type. `_task_to_dict` turns each embedded `{type, target, target_value,
  config}` into a SYNTHETIC task dict (`_enrich_matcher_precompute`, shared
  with real tasks), and `match_task_all` runs the same `match_task` over it.
  Matches whose `mode` isn't `count`/`first` are DROPPED — a kc/kc_abs/xp
  match would reach the shared KC-watermark and XP-baseline folds, which are
  scoped by task, and the task here IS the race. (The validator 422s
  `kc_target`/`xp_target` as embedded types; this is the second lock.)
- **Scoping is enforced, not promised.** `validated_competition_config`
  overwrites the embedded config's `item_npcs`/`source_npcs` with the raced
  NPCs — wholesale, because `_item_source_npcs` fails OPEN for an item with no
  entry, so a partial map is a partial scope. The runtime gate that already
  enforces it for real tasks then enforces it here. A sotw may only embed
  `pet_collection`/`skill_target`: there is no item→skill dataset anywhere in
  the codebase, so a drop bonus on a skill race could only mean "from
  anywhere".
- **`milestone` rules** ("every 100 kills = 10 pts") fold off the gained total
  and write no ledger rows at all — nothing to double-count, nothing to
  revoke. `_announce_milestone_crossings` diffs the prev/curr folds to fire
  the award message.
- Bonus rows are ordinary `EventCompletion`s tagged
  `note = "bonus:{type}:{rule_id}"` (+ ` | 0:52.6` kill time in the human
  half) with guid suffix `#b{rule_id}` — auditable, revocable, proof
  attached. **Two ledger dialects**, told apart by the note's type segment:
  for `pet`/`time_under` one row IS one award and `quantity` is the points;
  for `task` one row is one unit of PROGRESS and the points come from the rule
  at fold time (`points` per `need`, capped at `max_awards`). Never read a
  bonus row's quantity as points without checking its type —
  `_apply_competition` reports `curr_bonus_points - prev_bonus_points`, which
  is correct under both.
- `parse_bonus_note` matches the type segment on SHAPE, not against
  `BONUS_RULE_TYPES`: an unparsed row folds into GAINED, so failing closed on
  a type a newer deploy wrote would silently inflate the ranked metric.
  Recognised-but-unknown pays nothing, which is wrong but bounded.
- `_dedupe_clog_echo` covers competition `task` rules too, scoped to the
  candidate's own rule tag — every rule on a competition shares one task id,
  so without the tag filter rule 3's drop would suppress rule 5's clog.
- `fold_rows` splits gained vs bonus BY NOTE and enforces per-player caps
  in the fold itself (defense in depth: revoking an award frees its slot;
  an over-cap row that slipped a gate pays nothing). The record-time gate
  is `_row_advances_progress`.
- `_apply_competition` / `_revoke_competition`: re-fold →
  `EventProgress.progress` = team GAINED total, `EventTeam.score` = the
  ranking-mode total, SSE frame (`kind: "competition"`, rank/leader
  included), bonus rows enqueue `event_competition_bonus`.
  **`_award_contribution_points` is deliberately not called per row** (an
  XP-snapshot stream would rewrite the roster thousands of times a day) —
  `finalize_competition` writes `EventPlayerPoints` once at end.
- **Manual awards** (Review tab → `POST /events/{id}/award`) must name a
  `player_id` on the team's roster: `fold_rows` skips player-less rows, so a
  team-only award counted for no one (the route used to write
  `player_id=NULL` unconditionally — leaders saw "points added" do nothing).
  `credit: "gained"` (default) is an untagged row, optionally under a raced
  boss via `matched_target`; `credit: "bonus"` is tagged
  `bonus:manual:0 | reason` — rule id 0 is never a configured rule, pays its
  quantity uncapped, and is not announced (a correction, not a race moment).
  `complete`/`path` 422 on a race. Any other kind may pass `player_id` too.
- Standings are a ledger aggregation (`GET /events/{id}/competition`),
  never a stored rollup; past events serve the frozen `final_standings`.

## Team races (`format: "teams"`, 2026-09-16)

The same race between the event's ordinary teams — formed with the standard
formation modes (self-join / auto-assign / sign-up pool / admin-built), the
same sign-up flows and Discord sign-up button, team roles and channels. Two
config keys ride in the hidden task (no DDL), locked at activation like the
rest:

```jsonc
{ "format": "individual" | "teams",     // absent = individual (older configs)
  "team_scoring": "total" | "average" }  // teams only; the validator stores
                                        // "total" for an individual race
```

- **Scaffold** (`ensure_competition_scaffold`): a team race builds no roster
  team and never touches `formation_mode`. The individual -> teams switch on a
  draft is the one moment the old "Participants" scaffold is retired (deleted
  while nothing references it, else demoted to a plain team) — a later save
  never touches an organiser's team, whatever it is called. A draft switched
  INTO a competition kind with 2+ teams becomes a team race; a sotw<->botw
  flip keeps the format.
- **Scoring**: a team's `EventProgress.progress` and `EventTeam.score` fold
  ONLY its own rows (a player who changes team leaves history with the old
  one, as on every kind). `EventTeam.score` is written ABSOLUTE
  (`_set_competition_team_score`) — the summed ranked values, or with
  `average` that sum divided by `team_member_count` = current roster ∪
  anyone with rows on the team (a departed member's gains stay in the total,
  so they stay in the divisor). Stored as a 2dp float when fractional.
- **Players** still rank race-wide: `_apply_competition` folds every team's
  rows for the player's rank/leader/bonus message, and the record-time cap
  gate counts the player's rows across the event (caps are per player per
  race, not per team stint).
- **Lead changes**: team races bracket the score write with
  `_leader_snapshot` / `_announce_lead_change` (the loot_sweep rule); the
  revoke path announces too. Individual races never do.
- **Averaging and rosters**: a roster change moves an averaged score with no
  ledger row, so `event_lifecycle.sync_averaged_team_scores` (every sweep
  tick) compares a digest of the event's (team, player) pairs and calls
  `event_engine.recompute_competition_teams` when it moved, publishing a
  `recompute` frame.
- **Read model**: `event_lifecycle.competition_standings()` returns
  `{"players", "teams", "config", "team", "task"}` — players carry
  `team_id`/`team_name` (current roster, else the team they last scored for;
  a WOM-only row maps by WOM team name), teams come from
  `competition.team_standings` (score / total / average / members / active /
  top_player). `GET /events/{id}/competition` adds `teams` (with pre-worded
  `score_text`) on a team race. `finalize_competition` freezes
  `{"format": "teams", "players", "teams"}` (individual races still freeze a
  bare list — `frozen_competition_standings` reads both) and writes
  `EventPlayerPoints` per (team, player).
- **Surfaces**: the Discord board and the ended/lead-change/ending-soon posts
  list TEAMS (`team_score_text`: "2.48M XP" / "41.3K XP per member"); the
  board headline adds the top three players. The bonus message's
  `{competition_position_line}` gains the team's standing (same token, no
  re-seed). Clan points place TEAMS through the ordinary team payout
  (`event_point_awards._is_team_race`); no competition kind prices EHE.
- **Launch checks**: a team race needs ≥2 teams (`competition_needs_teams`);
  an individual race with more than one team is refused
  (`competition_extra_teams`), and `POST /events/{id}/teams` 409s on it.
- **WiseOldMan**. Individual races link/create CLASSIC competitions, team
  races TEAM competitions (`classic_competition` / `team_competition` link
  problems); a competition's type can never change on WOM, so switching the
  format with a competition attached is refused (unlink first).
  - *Linked*: WOM owns the rosters (as it owns the dates).
    `competition_wom.sync_linked_team_rosters_db` (at link time, then every
    poll) creates the WOM teams, places each participant on theirs —
    resolving by WOM id, then OSRS-equivalent name, else minting a
    `wom_temp_` placeholder so their gains land in the ledger and count for
    the team — moves/removes members to match, and drops DT teams WOM lacks
    when nothing references them. Skipped while a digest of both sides is
    unchanged.
  - *Created*: DropTracker owns the rosters. `wom-create` sends
    `teams=[{name, participants}]` with the group link (WOM limits: team
    names 1-30 characters and unique, every team non-empty — an EMPTY teams
    array would silently create a classic whole-group competition, so the
    route refuses it; titles are clipped to 50). Afterwards
    `push_created_team_rosters` (each poll cycle, drafts included) replaces
    WOM's team list whenever the roster digest changed
    (`PUT /competitions/:id`, raw route — WOM keeps each staying player's
    start snapshot), skipping empty teams.
- **Clan-locked**: `mode=clan_vs_clan` is refused for competition kinds on
  create/PATCH and blocks activation (`competition_clan_vs_clan`); a draft
  made before the lock may still switch back to Standard.

## Group content (`party`, 2026-10, suggestions #186 / #187)

Boss races can reward playing together. Config key `party` (boss races only):

```json
"party": {"require": "off" | "any" | "all", "mates": "clan" | "team", "min_mates": 1}
```

- **`require`** — `any` (the default when the block is sent): a kill only
  counts with at least `min_mates` mates in it. `all`: every other player in
  the kill must be a mate; **raids only** (ToB / ToA / CoX), because only a
  raid gives the full party list, and a raid whose game head count
  (`party_size`) is bigger than the names we got is refused (someone we
  can't see). `off`: no gate; the block only says who counts for the
  `party` bonus rule.
- **`mates`** — `clan`: anyone in the hosting clan's DropTracker group OR its
  WiseOldMan group (`utils/clan_roster.py`; the WOM side is the name list the
  hourly membership sync stores in Redis `clanroster:{wom_id}`, so clanmates
  DropTracker has never seen still count). `team`: on the player's own event
  team (team races only).
- **Evidence** — the party list the plugin sends with each drop
  (`players_included`, after the solo-raid evidence gate in
  `data/submissions/drop.py`) and pb (`nearby_players`), forwarded on the
  events envelope as `data.party` / `data.party_size`. Pet, clog and CA
  envelopes carry no list: they ride the verdict of the player's latest
  judged kill in the race (Redis `events:{eid}:partyok:{task}:{pid}`, 15 min),
  and are refused when there is none.
- **A gated race is plugin-only.** WOM can't say who a player killed it with,
  so `wom_kc` envelopes never match, the reconciler plans no hiscores KC for
  the task (`wom_metrics` = `{}`), and linking or creating a WOM competition
  is refused (409 `wom_party_locked`, both ways round). Kills are credited
  one per reported kill (`kc_kill` mode: `_kc_dedupe` on boss + kill count)
  instead of the absolute-KC watermark, which would refill a refused kill
  from the next WOM sync or kill-count gap.
- **A refused kill earns nothing** in the race: the matcher's whole envelope
  is dropped for that task (kill, loot `task` bonuses, kill-time bonuses).

Two bonus rule types pay on a credited kill from a plugin drop (any boss
race, gated or not; one ledger row per kill, the cap counts kills):

| type | row quantity | pays |
|---|---|---|
| `party` | mates in the kill | `scaling: add`: `points` per mate. `multiply`: `bonus_pct`% of the kill's points per mate |
| `learner` | 1 | when anyone in the kill had fewer than `max_kc` (default 100) kills at that boss before it: `points`, or `bonus_pct`% of the kill (400 = the kill is worth 5x) |

A kill is worth `1 / gained_per_point` points in points mode (1 in gained
mode); `multiply` floors on each player's total, so 50% shares add up.
Learner KCs: the receiver's from the drop's own kill count, everyone else's
from `player_npc_kc`; players we can't place are never assumed learners.
These rows are quiet (no Discord or in-game award message: they land on
nearly every kill), and revoking a kill from the Review tab revokes its
party / learner rows too (`kill_bonus_siblings`).

Deploy: webhook-consumer (envelope fields), core (the hourly WOM membership
sync writes the roster cache), events, webapi, web.
Until the roster cache is written, clanmates are matched on the DropTracker
group alone.

## Source modes (`web_event_competitions.source_mode`)

- **hosted** — plugin envelopes + the group WOM reconciler
  (`event_wom_reconciler`, whose `RELEVANT_TASK_TYPES`/`_relevant_metrics`
  know `competition` tasks). Non-WOM-ranked bosses run plugin-only
  (activation warns, never blocks).
- **linked** — mirrors an EXISTING WOM competition:
  `services/competition_wom.py` polls `GET /competitions/:id`
  (`WOM_COMPETITION_POLL_SECONDS`, default 300s; ~1 req/event/cycle — 20
  concurrent comps ≈ 4% of the shared limiter) and emits the per-
  participant window deltas through the reconciler's own `_emit_for_row`
  (same envelopes, seen-gates, clamps, `xp_start`/`kc_start` seeds).
  Unmatched participants land in the `wom_standings` cache (greyed
  display rows; no bonuses — bonuses need plugin data). **WOM owns the
  window**: link copies the comp's dates onto the event, each poll
  re-syncs drift, and the DT-side date PATCH 422s. The competition is
  read as raw JSON (`utils/wiseoldman.get_competition_raw`) so the
  validator sees the `metrics` array and its weights.
  **Multi-boss (since 2026-11-02):** a botw can mirror a multi-metric WOM
  comp when every metric is a boss weighted 1 (`weighted_metrics` refuses
  others: a DT kill is a kill). WOM's `progress` is then the combined
  total, so `parse_competition` keeps per-metric `by_metric` from the
  `deltas` and `_participation_row` emits one entry per boss, never the
  total. The race's WOM-tracked bosses (`wom_boss_plan` slugs) must equal
  the comp's metrics exactly. A sotw still needs a single-metric comp.
  Linked races lock their metric (PATCH 409 `wom_linked_metric_locked`).
- **created** — DropTracker creates the WOM competition
  (`POST /events/{id}/competition/wom-create`, draft-only, idempotent;
  needs `Group.wom_id` + the `wom_verification_code` group config; one
  skill, or every boss WOM tracks as one multi-metric comp). The returned
  competition code is stored and buys write mirroring: DT-side name/date
  edits push out (`edit_wom_competition`), and so does a changed metric
  set (`_competition_metric_guard`; WOM replaces its whole metric list, so
  it is sent only when the slugs changed). Delete/kind-switch/unlink delete the comp,
  a DT-side end closes it (`mirror_competition_end` — web route + sweep),
  and the poller fires competition-scoped `update-all` inside the lead
  window before start/end (`_womcompupdall` flags). Then it behaves like
  linked.
- **Bosses WOM doesn't track** never block a race: link and create answer
  409 `wom_partial_bosses` with the `supported`/`unsupported` names, and
  the wizard offers "run on DropTracker only" or retry with
  `allow_partial` (WOM races the supported bosses, the plugin counts the
  rest, WOM's own standings exclude them). No supported boss at all →
  422/409 `wom_no_supported_bosses`.
- End-of-event: the consumer drains `pending_final_competition_ids` →
  `final_competition_poll` (cache-busting, force) BEFORE the lifecycle
  sweep ends the event, so the frozen result includes WOM's last word.

## Discord

- New notification types: `event_starting_soon` / `event_ending_soon`
  (KIND-AGNOSTIC one-shot reminders, fired by the lifecycle sweep at
  `starts_at`/`ends_at` minus `message_config.reminders.*_lead_minutes`,
  default 60, Redis NX per (event, side)); `event_competition_bonus`
  (default ON — the kind's signature moments); `event_competition_milestone`
  (reserved, default OFF). Layout defaults + TYPE_META/TOKEN_DOCS in
  `services/event_message_layouts.py`; new tokens
  `{competition_metric_line}` (started/ended/reminders),
  `{competition_summary_line}` (live board), bonus award tokens.
- The live leaderboard message (`services/event_board.py`) renders PLAYER
  standings with pre-worded `score_text` ("2.48M XP" / "312 KC" /
  "270 pts" — `standings_lines` prefers `score_text` everywhere), the
  "⚔️ N players · X gained" headline, and refreshes on bonus awards.
- The sender resolves player standings for competition events on
  `event_ended`/`event_lead_change`/`event_ending_soon`, and the pet-award
  thumbnail via the usual `received_item` icon path.
- Board image: `_competition_signature` (ordered per-player gained/bonus)
  drives the screenshot cache; the web page `/board-image/{id}` renders
  `CompetitionStandingsSnapshot` (top 10).

### Race defaults and the simplified step (suggestion #312)

- The Discord step and tab of a race show one short list (start, results, live
  standings, new leader, bonuses, reminders, staff alerts) instead of every
  event toggle (`components/event-discord-race.tsx`). New races start with these
  defaults; events that already exist keep what they had stored.
- The start post lists how to score (`services/competition.py::scoring_lines`)
  and the prize pot.
- `discord_event_policy: "none"` means no Discord server event. Switching to it
  removes one that already exists.
- `on_activate` creates the Discord event `discord_event_lead` minutes (default
  10) before `starts_at`, from the lifecycle sweep
  (`event_scheduled_events.sweep_due_mirrors`): Discord refuses a start in the
  past, so waiting for the activation was too late. A draft that can't start is
  skipped, and one still not live 30 minutes after its start is taken down.
  `just_went_live` is the fallback (hidden events, downtime): start = now + 1 min.
- An individual race that enters the whole clan has no Participants tab; the
  Competition tab links to it for changes by hand.
- A race's lightning round is one multiplier over the race's own rules. The API
  still takes the other effects, and a round that uses them keeps the full form.
- Banner (every event kind): `web_events.banner_url`, cropped to 5:2 by
  `utils/event_banner.py`, also the Discord event's cover.
  It also tops the start post (attached by `services/notification_service.py`).
  `web_event_guilds.cover_url` remembers what was sent, so it is only uploaded
  again when it changes.

### What the boss form offers (suggestion #312)

`GET /events/meta/boss-bonuses?npcs=A|B` answers which bonuses fit the picked
bosses:

- `timed`: bosses with recorded kill times. A time bonus is only offered there.
- `times`: the game's own times, parsed from Combat Achievement descriptions
  (`utils/boss_facts.kill_time`; the whole sentence has to fit, so "4 times in
  10:00" is not one).
- `solo_only`: every boss is in `utils/boss_facts.SOLO_BOSSES`, so clanmate and
  learner bonuses are hidden. Recorded team sizes can't tell (Nex is logged as
  solo), hence a list of certain ones.
- `items` / `pets`: suggested points, the square root of the drop's rarity rounded
  to a familiar step, from the task generator's boss catalog.

"Use suggested bonuses" turns that into ordinary rules (`lib/boss-bonuses.ts`).

Moons of Peril is recorded as "Lunar Chest" (loot and kill count alike); nothing
lands on the three moons. `npc_source_aliases` maps every name to it, and
`services/competition.boss_name` / `bossDisplayName` show it as players say it.

### Ready-made banners (suggestion #312)

`POST /events/{id}/banner/draw` draws the race's banner and sets it: `plain`
picks one of six looks and a side (`utils/race_banner.pick_variant`, never the
look in `last`), `template` puts the boss on the clan's own picture. The template
is one `group_configurations` row (`event_banner_template`: url, side, show_name).
`services/race_banners` works from a stored race config, not a request, so
recurring races can use it as is.

## Buy-ins in the clan bank

`prize_config.count_in_bank` (off by default, any event kind, needs
`bank.manage` to flip) mirrors paid buy-ins and pot donations into
`group_bank_entries` as `event_buyin` rows (`services/event_bank.py`). They count
in the balance but not as donations, and the bank page can't edit them while the
event exists. A coffer deposit by the same player for the same amount is matched
to the buy-in, not added twice. A leader depositing several players' buy-ins under
their own name is NOT matched. After the event, "Record prizes as paid" takes the
prizes out (`POST /events/{id}/payouts/record`, `DELETE` to undo).

## Web

Frontend (web repo): `EVENT_KINDS` + full Zod contract in
`packages/api-types`; `lib/competition.ts` (pure helpers, unit-tested,
mirrors the backend wording); wizard flow for competition kinds is
**Basics → Schedule → Competition → Joining & rules → Discord → Review**
(`components/competition-setup.tsx` — metric picker, WOM link/validate/
create, ranking, bonus builder, participation). The bonus builder EMBEDS the
real task builder for `task` rules (`EventTaskForm`'s `onDraftSubmit` draft
mode, the same hook the bingo cell editor uses), restricted per race kind via
`omitTypes` — so a bonus gets every item picker, source restriction and
collection mode a real task has, with zero duplicated UI; public page renders the
standings table (`competition-standings.tsx`, SSE-refetching, WOM rows
greyed, row-expand award log) + "How the race is scored" card; the manager
gets a Competition tab and hides Tasks/Board. Its Teams tab reads
"Participants" on an individual race (roster, manual add/remove, the Discord
sign-up button — no team create/delete) and is the ordinary Teams tab on a
team race. `/events/{id}/teams` 404s for an individual race and shows the
race's team table for a team race; team pages render
`CompetitionTeamView`. A team race's wizard keeps the Teams step (after
Joining & rules) and the formation-mode choice; the Ownership select is
replaced by a note (clan-locked). The Discord Activity mounts the same
components through `components/activity/competition-board.tsx` (bearer BFF
routes `/api/activity/events/{id}/competition[/players/{pid}]`). Mock mode
ships a full botw fixture (event id 6) and a team race (event id 7).

## Routes (web_api, `/api/v1`)

`GET /events/{id}/competition` (+ render-token bypass) ·
`GET /events/{id}/competition/players/{playerId}` ·
`GET /events/meta/wom-competition?query=` (preview/validate; 5-min-cached
raw fetch) · `GET /events/meta/wom-readiness?group_id=` (boolean-only) ·
`GET /events/meta/ca-monsters` (combat achievement bosses + per-tier counts,
and every achievement by name —
the counts are the point: "Zulrah, Master" must read as two tasks before it is
saved) ·
`POST/DELETE /events/{id}/competition/wom-link` ·
`POST /events/{id}/competition/wom-create` · `competition` block on
POST/PATCH `/events` (draft-only once created) · `/events/meta/npcs` rows
carry `wom_metric` for the picker badge.

## Combat achievements (`ca_target`, a real task type)

A CA envelope (`data/submissions/ca.py`) carries `task_name` and `tier` and no
NPC, so "a Hard CA at Zulrah" is not expressible at match time. It IS
expressible at AUTHORING time: `scripts/ca_tasks.json` — 655 records extracted
from the game cache and already shipped in the `combat_achievement_tasks`
manifest section — carries `monster` and `tier` per task.

`utils.ca_tasks.tasks_for_monsters(session, monsters, tiers)` resolves that to
an explicit allow-list of task NAMES, stored in `config.task_names` exactly
like a customized pet list. Matching then stays pure. An unreadable registry
503s the write rather than storing an empty list: the matcher reads "no list"
as "credit nothing", and a task that silently counts nothing all event is
worse than a save that fails loudly.

`ca_target` is a first-class task type (`EVENT_TASK_TYPES`, `AUTO_TASK_TYPES`,
the task builder's own editor: pick achievements by name (one is stored as
`target`, several as `config.task_names`), or a boss picker with tier chips.
Both are backed by
`GET /events/meta/ca-monsters`), so it works in ordinary events as well as
inside a competition bonus rule.

Repeat completions count: `ca.py` queues every completion, so a player who
already had the achievement can turn on task repeat in game and earn it for
the event. A task naming ONE achievement counts each completion. A LIST task
credits a player once per achievement (`_ca_list_repeat`), so "5 CAs at Zulrah"
can't be met by repeating the easiest one.

## Deploy / ops runbook

1. **Web deploys first** (`scripts/deploy.sh`): the api-types superset must
   land before the registry rows exist or `/admin/event-types` Zod-500s.
2. **Owner applies the DDL** — `alembic/versions/web105a_event_competitions.py`
   (table + the two `web_event_types` INSERTs, shipped `enabled=0,
   admin_only=1`). NB the chain tip is `web100a_player_name_norm_index`
   (nonlinear numbering — web100a postdates web104a).
3. **Deploy disc**: restart `droptracker-webapi`, `droptracker-events`,
   `droptracker-core`. (Producers untouched — webhook-consumer keeps
   running.) Optional env: `WOM_COMPETITION_POLL_SECONDS`.
   NOTE: the starting/ending-soon reminders go live for ALL kinds at this
   moment (defaults ON, 60-min lead).
4. Seed layouts: `venv/bin/python -m scripts.seed_event_message_layouts
   --types event_starting_soon,event_ending_soon,event_competition_bonus,event_competition_milestone`
   then (diff group-1 rows first — `--force` clobbers staff edits)
   `--force --types event_started,event_ended,event_board` for the token
   additions. Restart `droptracker-core`.
5. Flip `enabled=1` (keep `admin_only=1`), add beta clans via
   /admin/event-types, run the beta checklist below, then drop admin_only.

**Beta checklist:** hosted sotw (points mode, pet bonus) — blockers UX; no
retroactive credit on the first snapshot; WOM top-up credits a plugin-less
member; bonus message + revoke self-heals the cap; reminders at T-60;
final standings frozen + EventPlayerPoints written once. Linked botw
against a real comp — preview/link, date drift sync, greyed WOM rows, live
board edits in place, limiter logs clean. Created botw — comp appears on
WOM, PATCH title mirrors, draft-discard deletes it.

## Bonus-task extension (2026-08-30) — what changed

- **No DDL and no alembic revision.** Everything rides in the existing hidden
  task's `config` JSON. No layout re-seed either: the award message's
  "where it counted" wording rides inside the existing `{bonus_reason_line}`
  token rather than a new one, precisely so every group's layout stays valid.
- **Deploy order still matters**: web api-types ship first (the `type` field
  on `CompetitionBonusRuleSchema` is now a bare `z.string()` so an unknown
  rule type degrades instead of 500-ing every viewer's event page), then the
  backend in ONE restart — a config the validator accepts but
  `services/competition.py` rejects gets its rule silently dropped and its
  `max_awards` downgraded to 1.
- **Two live defects fixed on the way**: `+ Pet bonus` on a boss race hard-422'd
  ("Missing pets") because only skill races had a default and the wizard never
  sent an explicit list — botw now auto-fills from the wiki drop tables
  (`db.item_sources.items_dropped_by_npcs`, boss/raid pet categories only). And
  a skill with no skilling pet now says so instead of 422-ing "Missing pets".
- Several pet rules may now coexist as long as their lists are DISJOINT (a pet
  paying twice was the reason for the old one-rule limit).
- The pure progress folds moved to `utils/task_progress.py` (behaviour
  unchanged; `event_engine` keeps its private names as aliases). They had to
  leave `services/` because the pytest conftest MagicMocks that whole package,
  so `services.competition` could not have imported them.
- `competitionBlockToInput` used to hand-copy six named fields, which would
  have ERASED every task rule on a manager load→save round trip. It now drops
  the read-only projection keys instead of naming the ones to keep.

**Traps an adversarial review found in this change** (all fixed; each has a
regression test, and each would have been invisible in normal use):

- **Weighted pools were weighted twice.** `item_match_quantity` already
  returns an item's POINT VALUE as the credit for a `point_collection` config,
  so folding those rows through `points_fold` squared them — one 300-point
  drop against a 500-point goal folded to 90,000 and maxed the rule. The
  `points` progress kind now sums pre-weighted rows flat. (An `any_path`
  POINTS *path* is the opposite case — its rows are NOT pre-weighted — which
  is why `anypath_progress_from_rows` still folds through `points_fold`.)
- **`skill_target` paid on every XP snapshot.** Its match condition is a
  persistent STATE ("level ≥ 70"), not an event, so `max_awards > 1` paid
  again on the next experience envelope. `SINGLE_AWARD_TASK_TYPES` pins it to
  one award, in the SCORER as well as the validator, so configs already stored
  are corrected on read.
- **Either-or METRIC branches were dead.** Metric paths are matched only in
  `match_task_all`'s post-loop block, which the competition branch returns
  before — a "full set OR 5,000 KC" bonus would have shown a reachable second
  branch that could never credit. Refused at write time.
- **A skill race's pet bonus stored as "any pet".** The task-shaped pet goal
  had no drop table to fall back on, so it collapsed to the bare "any non-misc
  pet, from anywhere" form; and an explicit `categories` selection was dropped
  entirely, which WIDENED it. Both fixed.
- **`note LIKE "bonus:task:1%"` also matched rules 10–12.** The clog-echo and
  vestige-chain lookups now compare the tag exactly (a task row has no ` | `
  human half — only `time_under` writes one).
- **The DT2 ring/vestige pity chain double-credited.** `_ring_vestige_for_task`
  rewrites each Gold ring to the vestige name for the synthetic embedded task
  too, so three drops counted as three items. `_dedupe_vestige_chain` covered
  the `task` dialect, rule-scoped like the clog echo. **Superseded
  2026-11-22:** the owner ruled every roll counts (1 ring, 2 rings, vestige),
  so the chain rule is gone everywhere; only the vestige's clog echo is
  deduped. Loot Sweep's own chain gate is separate and unchanged.
- **A milestone named the wrong unit** — the label guessed "XP" vs "kills"
  from the step's magnitude, so a 1,000-kill boss milestone read "Every 1,000
  XP". It now reads the race's metric kind.
- **An admin's rule name was lost on re-save.** The serialized `label` is the
  sentence to SHOW (derived when unnamed); echoing it back would have frozen
  derived text into the config. `custom_label` carries the admin's own wording
  and is the half that round-trips.
- **A blanked `target` serialized as `null` and failed the input schema** on
  the manager's own round trip — every embedded type but `pb_target`,
  `skill_target` and a single-item collection blanks it.

## Deferred (deliberate v1 cuts)

Live (post-activation) bonus edits — the config still locks at activation, so
an admin who wants another bonus mid-race must wait; append-only forward-only
edits are the intended follow-up (editing an existing rule's `points` is NOT
safe: a task rule's points come from the rule at fold time, so it would rewrite
history) · sotw drop bonuses (no item→skill dataset exists) ·
clan_vs_clan races (clan-locked by decision) · auto-splitting a whole clan
into balanced teams · "overall" as a sotw metric
(mixed-baseline double-count trap needs its own design) · multi-skill
sotw (WOM supports it; DT races one skill) · recurring-window competitions (blocked at activation) ·
`/event standings` slash command · overtake/milestone messages
(`event_lead_change` emission from `_apply_competition` has rank/leader
ready; `event_competition_milestone` reserved) ·
create-on-WOM for groups without `wom_id` (explicit-participants mode) ·
event templates for competition kinds (save/instantiate 422 with copy).

Tests: `tests/unit/test_competition.py` (pure), `test_competition_engine.py`
(matcher/gate/apply/revoke), `test_competition_wom.py` (parse/verdicts/
emission vs a recorded fixture), `test_competition_validation.py`
(validator + bounds mirror + managed-task guard); web
`apps/web/test/competition.test.ts` + contract tests.
