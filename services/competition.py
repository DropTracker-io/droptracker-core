"""Competition scoring (the ``sotw`` / ``botw`` event kinds).

A competition is a time-boxed race of INDIVIDUALS: most XP gained in one
skill (sotw) or most KC gained at one boss / NPC group (botw) between the
event's start and end — the classic WiseOldMan "Skill/Boss of the Week",
except the duration is whatever the admins choose and DropTracker can layer
**bonus points** on top from plugin data WOM never sees:

- ``pet``        — a pet from the event boss (botw) or the skill's skilling
                   pet (sotw): +N points, at most ``max_awards`` per player.
                   A duplicate of a pet the player already owns pays too,
                   unless the rule says ``duplicate_pets: false``.
- ``time_under`` — a kill of the rule's NPC in ``threshold_ms`` or better:
                   +N points, at most ``max_awards`` per player. Multiple
                   tiers may coexist ("under 1:00 = 5, under 0:50 = 15
                   more") — each rule matches independently, so one fast
                   kill can award several rules at once.
- ``task``       — ANY criteria the event task builder can express, embedded
                   verbatim as ``{type, target, target_value, config}`` and
                   evaluated by the engine's own ``match_task`` against a
                   synthetic task dict. "Collect all four Zulrah uniques",
                   "500 points of Vorkath loot", "10 Zulrah collection-log
                   slots", "a sub-2:00 kill OR the pet" — the whole
                   vocabulary, for one new rule type. The write validator
                   INJECTS the raced NPCs into the embedded config's source
                   restriction, so scoping is enforced at match time by the
                   same predicate real tasks use, not by admin convention.
                   Pays ``points`` per ``need`` units of progress, up to
                   ``max_awards`` times.
- ``milestone``  — every ``step`` units of GAINED metric pays ``points``
                   ("every 100 kills = 10 pts"), up to ``max_awards`` times.
                   Folds straight off the gained number and writes NO ledger
                   rows at all, so it cannot double-count and needs no matcher.
- ``party``      — (boss races) a credited kill with clanmates in it pays per
                   mate: ``points`` per mate (``scaling: add``), or
                   ``bonus_pct`` percent of the kill's own points per mate
                   (``scaling: multiply``). Who counts as a mate is the race's
                   ``party`` setting (Group content, below).
- ``learner``    — (boss races) a credited kill where somebody in it had fewer
                   than ``max_kc`` kills at that boss: ``points`` per kill, or
                   ``bonus_pct`` percent of the kill's points (``multiply``:
                   400 makes the kill worth 5x).

Any rule may carry ``unlimited: true`` instead of a finite ``max_awards``; it
then pays every time it is earned (see :data:`UNLIMITED_AWARDS`). Task rules
that can only pay once ignore it.

**Group content (``party``).** A boss race may require clanmates in the kill
(``party.require``: ``any`` = at least ``min_mates`` of them, ``all`` = every
other player in the kill is one; ``off`` = no gate, the block then only says
who counts for ``party`` rules). A mate is anyone in the hosting clan's
WiseOldMan or DropTracker group (``mates: clan``), or on the player's own team
(``mates: team``, team races only). The evidence is the party list the plugin
sends with each kill, so a gated race is **plugin-only**: WOM has no idea who
a player raided with, so its KC never counts, and kills are credited one per
reported kill (deduped on the boss's kill count) instead of through the shared
absolute-KC watermark, which would refill a refused kill from the next WOM
sync or kill-count gap. A refused kill earns nothing in the race: no kill, no
loot or time bonus from it. :func:`party_verdict` is the decision; the engine
gathers the names.

Everything lands on ONE hidden ``competition`` task per event, so per-player
standings fold from a single ledger. Rows tagged ``bonus:{type}:{rule_id}``
(:func:`bonus_note`) belong to a bonus rule; every other row's ``quantity`` is
gained metric units (XP delta / kills). What a tagged row's ``quantity`` MEANS
depends on the rule type, and the note's type segment is what tells them apart
without loading the config:

- ``pet`` / ``time_under`` — one row IS one award; ``quantity`` is the points.
- ``task`` — one row is one unit of PROGRESS (a drop, a kill, GP, a clog slot);
  ``quantity`` is credit units and the points come from the rule at fold time.
  A task rule with a ``drops`` block prices each item on its own instead: one
  row is one drop and pays that item's points (:func:`drop_rule_fold`).
- ``party`` / ``learner`` — one row per credited kill (the per-player cap
  counts kills); ``quantity`` is the mates in the kill (``party``) or 1
  (``learner``), and the points come from the rule at fold time
  (:func:`kill_rule_points`).
- ``manual`` (rule id :data:`MANUAL_RULE_ID`, never a configured rule) — an
  organiser's manual bonus from the Review tab; ``quantity`` is the points,
  uncapped. A manual GAINED correction is an ordinary untagged row.

The task never "completes".

Ranking is per event (``ranking.mode``):

- ``gained`` (default) — the leaderboard is raw gained, exactly what WOM
  would show; bonus points ride along as a secondary column/mini-board.
- ``points`` — gained converts at ``floor(gained / gained_per_point)`` and
  bonus points stack on top: one combined number.

Scoring is a **pure function of the applied ledger** (recomputed from every
surviving row), so apply/revoke are simple deltas, per-player caps self-heal
when an award is revoked, and nothing here can drift. No I/O — the module
stays unit-testable (the pytest conftest stubs ``db``/``services``).

Wiring: matcher/apply/revoke in :mod:`services.event_engine`; write-time
config validation in :mod:`web_api.routes.event_task_validation`; the event
scaffold (hidden task + roster team) in :mod:`services.competition_setup`;
WOM linkage/polling in :mod:`services.competition_wom`.
"""
from __future__ import annotations

import json
from typing import Iterable, Optional

# The only project imports this module makes, both stdlib-only leaves shared
# with services.event_engine: the duplicate-pet rule, and the pure "how far
# along is this?" folds. They live under utils/ so this module can reach them (the
# pytest conftest MagicMocks the whole ``services`` package, so a service that
# imported a sibling service would silently score against a mock).
from utils import duplicate_pets as _dp
from utils.task_progress import PROGRESS_KINDS, norm as _item_norm, progress_from_rows

# The event kinds this module implements (db.models.COMPETITION_EVENT_KINDS
# mirrors this — kept literal here so the module stays import-free/pure).
COMPETITION_KINDS = ("sotw", "botw")
COMPETITION_TASK_TYPE = "competition"

METRIC_KINDS = ("skill", "boss")
RANKING_MODES = ("gained", "points")
BONUS_RULE_TYPES = ("pet", "time_under", "task", "milestone", "party", "learner")

# Rules that pay on a CREDITED KILL from the plugin's own drop (boss races):
# the engine records one row per kill beside the gained row, carrying the
# number of mates (``party``) or 1 (``learner``). Too frequent to announce:
# the kill itself isn't announced either.
KILL_RULE_TYPES = ("party", "learner")
# How a kill rule pays: flat ``points`` per unit, or ``bonus_pct`` percent of
# the kill's own points per unit.
KILL_RULE_SCALINGS = ("add", "multiply")
DEFAULT_KILL_RULE_SCALING = "add"
MIN_BONUS_PCT = 1
MAX_BONUS_PCT = 10_000              # +100x the kill per unit
DEFAULT_BONUS_PCT = 100
# learner: "fewer than N kills at this boss". 100 is the classic raid cut-off.
MIN_LEARNER_KC = 1
MAX_LEARNER_KC = 100_000
DEFAULT_LEARNER_KC = 100

# Group-content gate (config ``party``, boss races only). ``off`` keeps the
# block purely as the "who counts as a mate" setting for ``party`` rules.
PARTY_REQUIRE_MODES = ("off", "any", "all")
PARTY_MATE_SCOPES = ("clan", "team")
DEFAULT_PARTY_MATES = "clan"
MIN_PARTY_MATES = 1
# Chambers of Xeric takes 100 players, the largest group content in the game.
MAX_PARTY_MATES = 99

# Race formats (config ``format``). ``individual`` is the one-roster scaffold:
# every entrant sits on a single "Participants" team and the leaderboard is
# per player. ``teams`` races the event's ordinary teams (formed with the
# standard formation modes) — each team scores the sum of its members'
# ranked values, and the per-player leaderboard stays alongside.
COMPETITION_FORMATS = ("individual", "teams")
DEFAULT_FORMAT = "individual"
# How a team race ranks its teams (config ``team_scoring``): the members'
# summed ranked values, or that sum per team member (fairer when team sizes
# differ). The divisor is everyone who is or was on the team — see
# :func:`team_member_count`.
TEAM_SCORING_MODES = ("total", "average")
DEFAULT_TEAM_SCORING = "total"
# A team race needs somebody to race against.
MIN_RACE_TEAMS = 2

# Rule types whose ledger rows are AWARDS (one row = one payout, quantity =
# points) rather than units of progress. The note's type segment is the only
# thing a reader needs to tell the two ledger dialects apart.
DISCRETE_RULE_TYPES = ("pet", "time_under")
# Manual bonus points an organiser awards a player from the Review tab
# (POST /events/{id}/award, credit="bonus"). Not a configurable rule type:
# configured rule ids start at 1, so id 0 can never collide with one.
MANUAL_RULE_TYPE = "manual"
MANUAL_RULE_ID = 0

# Task types the ``task`` rule may embed. ``kc_target``/``xp_target`` are
# deliberately absent: the race ALREADY scores those kills and that XP, and
# their matcher modes feed the shared KC-watermark / XP-baseline folds, which
# would corrupt ``gained`` itself. A "every N kills" bonus is a ``milestone``.
BONUS_TASK_TYPES = ("item_collection", "loot_value", "pb_target",
                    "pet_collection", "skill_target", "ca_target")

# Progress kinds that can pay MORE THAN ONCE. The others fold a set (distinct
# items, grouped requirements, a percent-scaled either-or) that saturates by
# construction, so a second award could never be earned — pinning max_awards
# to 1 there keeps "Award 1 of 3" from being a lie in the UI.
REPEATABLE_PROGRESS_KINDS = ("count", "points")

# Embedded task types whose match condition is a PERSISTENT STATE rather than
# an event: ``skill_target`` matches on every experience envelope once the
# level is reached, so with ``max_awards`` above 1 the next XP drop would pay
# again, and again, until the cap. Pinned in the scorer (not only the
# validator) so an already-stored config is corrected on read too.
SINGLE_AWARD_TASK_TYPES = ("skill_target",)

# How a drop bonus with points per item scores (rule-level ``drops`` block,
# ``{"mode": ..., "set_bonus": int?}``). ``every``: each drop pays its item's
# points. ``distinct``: each listed item pays once per player. ``set_bonus``
# (distinct only) pays on top once the player has every listed item. A rule
# with no block keeps the task-builder scoring: ``points`` per ``need`` units.
# With the block, ``max_awards`` counts DROPS and ``points`` is unused.
DROP_SCORING_MODES = ("every", "distinct")

DEFAULT_RANKING_MODE = "gained"
# Points-mode conversion defaults, per metric kind: 10k XP or 1 kill = 1 pt.
DEFAULT_GAINED_PER_POINT_SKILL = 10_000
DEFAULT_GAINED_PER_POINT_BOSS = 1

# Bounds the write validator enforces (kept here so scoring and validation
# agree on what a legal config looks like).
MAX_NPCS = 10                       # matches kc_target's multi-NPC cap
# Raised from 6 (one pet rule + five time tiers) now that a rule can be any
# task. NOT raised further: ``record_match`` builds ``f"{guid[:60]}#b{id}"``
# into a String(64) column, so a three-digit rule id shears and ``#b100``
# would collide with ``#b10``.
MAX_BONUS_RULES = 12
MAX_RULE_NEED = 1_000_000_000       # progress units one award may demand
MIN_MILESTONE_STEP = 1
MAX_MILESTONE_STEP = 1_000_000_000
MIN_BONUS_POINTS = 1
MAX_BONUS_POINTS = 10_000_000
MIN_AWARDS_PER_PLAYER = 1
MAX_AWARDS_PER_PLAYER = 100
# A rule stored with ``unlimited: true`` has no per-player cap. It is scored as
# this effective cap rather than special-cased in every fold: nobody earns a
# billion awards in one race, so every ``min(..., max_awards)``, ``cap_units``
# and the record-time gate stay correct unchanged.
UNLIMITED_AWARDS = 1_000_000_000
MIN_GAINED_PER_POINT = 1
MAX_GAINED_PER_POINT = 1_000_000_000
MIN_TIME_THRESHOLD_MS = 600         # one game tick
MAX_TIME_THRESHOLD_MS = 6 * 60 * 60 * 1000  # sanity: no 6h+ "fast" kills

# Ledger-note tag binding a bonus award to its rule: ``bonus:{type}:{id}``.
# Same shape family as the engine's ``path:N`` tag — an admin note may ride
# after `` | `` and both parsers tolerate it.
BONUS_NOTE_PREFIX = "bonus:"

# Ledger statuses that count toward standings — must stay in lockstep with
# the engine's APPLIED_BONUS_STATUSES / rollup status set.
APPLIED_STATUSES = ("auto", "confirmed", "manual")


def _norm(value) -> str:
    """Case-insensitive name key — identical to ``event_engine._norm`` so a
    ledger row's ``matched_target`` / an envelope's names line up with config
    NPC / pet / skill names."""
    if value is None:
        return ""
    return " ".join(str(value).strip().lower().split())


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clamp(value, default: int, lo: int, hi: int) -> int:
    n = _int(value, default)
    if value is None:
        n = default
    return min(max(n, lo), hi)


# --------------------------------------------------------------------------- #
# Bonus-note tags
# --------------------------------------------------------------------------- #
def bonus_note(rule_type: str, rule_id: int) -> str:
    """The engine-written ledger tag for one bonus award."""
    return f"{BONUS_NOTE_PREFIX}{rule_type}:{int(rule_id)}"


def parse_bonus_note(note) -> Optional[tuple]:
    """``(rule_type, rule_id)`` for a bonus-tagged ledger note, else None.
    Tolerates an admin note after `` | `` (manual awards).

    The type segment is matched on SHAPE, not against
    :data:`BONUS_RULE_TYPES` — a row written by a newer deploy must still be
    recognised as a bonus row by an older one. Failing to recognise it is the
    dangerous direction: every consumer downstream (:func:`fold_rows`, the
    record-time gate, the award log) treats an unparsed row as GAINED, so an
    unknown rule type would silently add its points to the ranked metric.
    Recognising it and finding no matching rule pays nothing, which is wrong
    but bounded. The rule id is the load-bearing half."""
    if not note:
        return None
    tag = str(note).split("|", 1)[0].strip()
    if not tag.startswith(BONUS_NOTE_PREFIX):
        return None
    parts = tag[len(BONUS_NOTE_PREFIX):].split(":")
    if len(parts) < 2:
        return None
    rule_type = parts[0]
    if not rule_type or len(rule_type) > 32 or not rule_type.replace("_", "").isalnum():
        return None
    try:
        return rule_type, int(parts[1])
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Group content (party gate + kill rules)
# --------------------------------------------------------------------------- #
def normalize_party(raw, metric_kind=None, race_format=None) -> Optional[dict]:
    """The race's ``party`` block, normalized, or None when it has none.

    Boss races only (a skill race has no kills to be in). ``mates: team``
    needs teams to belong to, so an individual race reads it as ``clan``."""
    if not isinstance(raw, dict) or metric_kind != "boss":
        return None
    require = (raw.get("require") if raw.get("require") in PARTY_REQUIRE_MODES
               else "any")
    mates = (raw.get("mates") if raw.get("mates") in PARTY_MATE_SCOPES
             else DEFAULT_PARTY_MATES)
    if mates == "team" and race_format != "teams":
        mates = "clan"
    return {
        "require": require,
        "mates": mates,
        "min_mates": _clamp(raw.get("min_mates"), MIN_PARTY_MATES,
                            MIN_PARTY_MATES, MAX_PARTY_MATES),
    }


def party_name_key(name) -> str:
    """Comparison key for a player name from any source (the plugin's party
    list, WOM, the players table): case, ``_``/``-`` and the game's
    non-breaking spaces all fold to one plain space."""
    if name is None:
        return ""
    text = (str(name).replace(" ", " ").replace("_", " ")
            .replace("-", " "))
    return " ".join(text.split()).lower()


def party_others(names, receiver_name=None) -> list:
    """The OTHER players in a kill: name keys, deduped, receiver dropped."""
    me = party_name_key(receiver_name)
    out: list = []
    for name in names or ():
        key = party_name_key(name)
        if key and key != me and key not in out:
            out.append(key)
    return out


def party_verdict(party: Optional[dict], others: list, mate_keys,
                  party_size=None) -> tuple:
    """``(counts, mates)`` for one kill under the race's group-content gate.

    ``others`` are the other players in the kill (:func:`party_others`);
    ``mate_keys`` the subset that count as mates; ``party_size`` the game's
    own head count when the plugin sent one (raids), receiver included.

    - no gate (``party`` None or ``require: off``): always counts;
    - ``any``: at least ``min_mates`` mates;
    - ``all``: that, and every other player is a mate. A raid whose head
      count is larger than the names we were given had someone we can't
      see, so it can't be shown to be all-clan and does not count.
    """
    mates = sum(1 for key in others if key in mate_keys)
    if not party or party.get("require") not in ("any", "all"):
        return True, mates
    if mates < max(_int(party.get("min_mates"), 1), 1):
        return False, mates
    if party["require"] == "all":
        if mates < len(others):
            return False, mates
        size = _int(party_size, 0)
        if size and size > len(others) + 1:
            return False, mates
    return True, mates


def has_learner(kcs: Iterable, max_kc: int) -> bool:
    """Whether any known kill count (before this kill) is under ``max_kc``.
    Unknown counts are left out by the caller: a player we can't see is not
    assumed to be a learner."""
    limit = max(_int(max_kc, DEFAULT_LEARNER_KC), 1)
    for kc in kcs or ():
        if kc is not None and 0 <= _int(kc, -1) < limit:
            return True
    return False


def kill_rule_units(rule_type: str, mates: int, learner: bool) -> int:
    """Ledger quantity for one credited kill under a kill rule (0 = no row)."""
    if rule_type == "party":
        return max(_int(mates), 0)
    if rule_type == "learner":
        return 1 if learner else 0
    return 0


def kill_rule_points(rule, units: int, config) -> int:
    """Points a kill rule pays for ``units`` (summed over the player's capped
    rows). ``multiply`` pays ``bonus_pct`` percent of a kill's points per
    unit, where a kill is worth ``1 / gained_per_point`` in points mode and 1
    otherwise; it floors on the TOTAL so fractional shares add up."""
    units = max(_int(units), 0)
    if rule.scaling == "multiply":
        per_point = (max(config.gained_per_point, 1)
                     if config.ranking_mode == "points" else 1)
        return (units * rule.bonus_pct) // (100 * per_point)
    return units * rule.points


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
class CompetitionBonusRule:
    """One normalized bonus rule (see the module docstring for semantics)."""

    __slots__ = ("id", "type", "points", "max_awards", "award_limit",
                 "unlimited", "pets", "duplicate_pets", "npc", "threshold_ms",
                 "label", "task",
                 "progress_kind", "need", "kinds", "scope", "step", "unscoped",
                 "metric_kind", "scaling", "bonus_pct", "max_kc", "mates",
                 "drop_mode", "set_bonus", "item_points")

    def __init__(self, raw: dict, idx: int, metric_kind=None):
        raw = raw if isinstance(raw, dict) else {}
        self.type = raw.get("type") if raw.get("type") in BONUS_RULE_TYPES else None
        # Server-assigned, stable across edits; 1-based position fallback for
        # hand-built configs so ledger tags always have a real id.
        self.id = _int(raw.get("id"), idx + 1) or (idx + 1)
        self.points = _clamp(raw.get("points"), MIN_BONUS_POINTS,
                             MIN_BONUS_POINTS, MAX_BONUS_POINTS)
        # ``award_limit`` is the number the admin set. It survives while
        # ``unlimited`` is on, so switching the toggle back off restores it.
        # ``max_awards`` is the EFFECTIVE cap, the one every fold and gate
        # reads. Only a real boolean counts: a stray "false" string must not
        # lift the cap.
        self.award_limit = _clamp(raw.get("max_awards"), 1,
                                  MIN_AWARDS_PER_PLAYER, MAX_AWARDS_PER_PLAYER)
        self.unlimited = raw.get("unlimited") is True
        self.max_awards = UNLIMITED_AWARDS if self.unlimited else self.award_limit
        # pet: the explicit allow-list (resolved at authoring — the validator
        # stores real pet names; no runtime taxonomy lookups here).
        self.pets = tuple(n for n in (_norm(p) for p in (raw.get("pets") or ()))
                          if n)
        # pet: whether a duplicate of a pet the player already owns pays too.
        # On unless a real ``false`` is stored (utils.duplicate_pets).
        self.duplicate_pets = self.type == "pet" and _dp.rule_counts(raw)
        # time_under: one NPC + a tick-precision threshold.
        self.npc = _norm(raw.get("npc")) or None
        self.threshold_ms = _clamp(raw.get("threshold_ms"), 0,
                                   0, MAX_TIME_THRESHOLD_MS)
        self.label = (str(raw.get("label")).strip()[:120]
                      if raw.get("label") else None)

        # task: the embedded task-builder criteria, plus the shape the
        # validator DERIVED from them once at write time. Deriving them here
        # instead would mean this module had to know the task-type vocabulary,
        # and a config whose shape drifted could silently change how history
        # was counted.
        task = raw.get("task")
        self.task = task if isinstance(task, dict) else None
        self.progress_kind = (raw.get("progress_kind")
                              if raw.get("progress_kind") in PROGRESS_KINDS
                              else "count")
        self.need = _clamp(raw.get("need"), 1, 1, MAX_RULE_NEED)
        # Envelope kinds that can possibly credit this rule — a cheap
        # pre-filter so the hot path skips match_task for the other 90%.
        # Empty means "no filter" (correct, just slower).
        self.kinds = tuple(str(k) for k in (raw.get("kinds") or ()) if k)
        # Display only: the NPCs the criteria were scoped to. Enforcement
        # lives in the embedded config's source restriction, not here.
        self.scope = tuple(_norm(n) for n in (raw.get("scope") or ()) if _norm(n))
        # sotw item rules cannot be skill-scoped (there is no item->skill
        # dataset), so they count from anywhere and say so on every surface.
        self.unscoped = bool(raw.get("unscoped"))

        # Drops priced one by one. Only an item list carries points per item,
        # so the block means nothing on any other shape.
        self.drop_mode = None
        self.set_bonus = 0
        self.item_points: dict = {}
        drops = raw.get("drops")
        if (self.type == "task" and isinstance(drops, dict)
                and drops.get("mode") in DROP_SCORING_MODES
                and (self.task or {}).get("type") == "item_collection"):
            self.item_points = _priced_items((self.task or {}).get("config"))
            if self.item_points:
                self.drop_mode = drops["mode"]
                if self.drop_mode == "distinct":
                    self.set_bonus = _clamp(drops.get("set_bonus"), 0, 0,
                                            MAX_BONUS_POINTS)

        # milestone: gained units per payout. ``metric_kind`` rides along from
        # the config purely so the label can name the unit ("kills" vs "XP")
        # instead of guessing it from the step's magnitude.
        self.step = _clamp(raw.get("step"), MIN_MILESTONE_STEP,
                           MIN_MILESTONE_STEP, MAX_MILESTONE_STEP)
        self.metric_kind = metric_kind

        # party / learner: flat points per unit, or a percentage of the kill's
        # own points per unit. ``max_kc`` is the learner cut-off ("fewer than
        # N kills at this boss").
        self.scaling = (raw.get("scaling")
                        if raw.get("scaling") in KILL_RULE_SCALINGS
                        else DEFAULT_KILL_RULE_SCALING)
        self.bonus_pct = _clamp(raw.get("bonus_pct"), DEFAULT_BONUS_PCT,
                                MIN_BONUS_PCT, MAX_BONUS_PCT)
        self.max_kc = _clamp(raw.get("max_kc"), DEFAULT_LEARNER_KC,
                             MIN_LEARNER_KC, MAX_LEARNER_KC)
        # Who a ``party`` rule counts: copied from the race's party setting by
        # CompetitionConfig so the rule's own label can say it.
        self.mates = DEFAULT_PARTY_MATES

        if self.type == "task" and (
                self.progress_kind not in REPEATABLE_PROGRESS_KINDS
                or (self.task or {}).get("type") in SINGLE_AWARD_TASK_TYPES):
            # A set/percent fold saturates, so a second award is unreachable —
            # and a state-condition type would pay on EVERY later envelope.
            self.max_awards = self.award_limit = 1
            self.unlimited = False

    @property
    def valid(self) -> bool:
        if self.type == "pet":
            return bool(self.pets)
        if self.type == "time_under":
            return bool(self.npc) and self.threshold_ms >= MIN_TIME_THRESHOLD_MS
        if self.type == "task":
            return bool(self.task) and bool(self.task.get("type")) and self.need >= 1
        if self.type == "milestone":
            return self.step >= MIN_MILESTONE_STEP
        if self.type in KILL_RULE_TYPES:
            # Kills only exist on a boss race.
            return self.metric_kind == "boss"
        return False

    @property
    def cap_units(self) -> int:
        """Progress units past which nothing more can ever be earned — the
        ceiling every fold and record-time gate clamps to."""
        return self.need * max(self.max_awards, 1)


def _priced_items(config) -> dict:
    """``{normalized item name: (display name, points)}`` of a
    ``point_collection`` list, in list order. The rounding matches what the
    matcher writes on a ledger row for one of the item."""
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except (TypeError, ValueError):
            config = None
    if not isinstance(config, dict) or config.get("kind") != "point_collection":
        return {}
    out: dict = {}
    for entry in config.get("items") or ():
        if not isinstance(entry, dict):
            entry = {"item_name": entry}
        name = str(entry.get("item_name") or entry.get("name") or "").strip()
        key = _item_norm(name)
        if not key or key in out:
            continue
        try:
            points = float(entry.get("points") or 1)
        except (TypeError, ValueError):
            points = 1.0
        out[key] = (name, max(int(round(points)), 1))
    return out


class CompetitionConfig:
    """Normalized competition task config (accepts a dict or a raw JSON
    string — task configs reach some callers unparsed)."""

    __slots__ = ("metric_kind", "skill", "npcs", "ranking_mode",
                 "gained_per_point", "bonus_rules", "rules_by_id",
                 "format", "team_scoring", "party")

    def __init__(self, raw):
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                raw = {}
        raw = raw if isinstance(raw, dict) else {}
        self.metric_kind = (raw.get("metric_kind")
                            if raw.get("metric_kind") in METRIC_KINDS else None)
        # Configs written before team races carry neither key: they are
        # individual races, scored exactly as before.
        self.format = (raw.get("format") if raw.get("format") in COMPETITION_FORMATS
                       else DEFAULT_FORMAT)
        self.team_scoring = (raw.get("team_scoring")
                             if raw.get("team_scoring") in TEAM_SCORING_MODES
                             else DEFAULT_TEAM_SCORING)
        self.skill = _norm(raw.get("skill")) or None
        npcs: list = []
        for name in (raw.get("npcs") or ())[:MAX_NPCS]:
            norm = _norm(name)
            if norm and norm not in npcs:
                npcs.append(norm)
        self.npcs = tuple(npcs)

        ranking = raw.get("ranking") if isinstance(raw.get("ranking"), dict) else {}
        self.ranking_mode = (ranking.get("mode")
                             if ranking.get("mode") in RANKING_MODES
                             else DEFAULT_RANKING_MODE)
        default_rate = (DEFAULT_GAINED_PER_POINT_BOSS
                        if self.metric_kind == "boss"
                        else DEFAULT_GAINED_PER_POINT_SKILL)
        self.gained_per_point = _clamp(ranking.get("gained_per_point"),
                                       default_rate,
                                       MIN_GAINED_PER_POINT, MAX_GAINED_PER_POINT)

        rules = []
        for idx, raw_rule in enumerate((raw.get("bonus_rules") or ())[:MAX_BONUS_RULES]):
            rule = CompetitionBonusRule(raw_rule, idx, self.metric_kind)
            if rule.valid:
                rules.append(rule)
        self.bonus_rules = tuple(rules)
        self.rules_by_id = {r.id: r for r in self.bonus_rules}
        self.party = normalize_party(raw.get("party"), self.metric_kind,
                                     self.format)
        if self.party:
            for rule in self.bonus_rules:
                rule.mates = self.party["mates"]

    @property
    def party_gated(self) -> bool:
        """Whether a kill only counts with mates in it (plugin-only race)."""
        return bool(self.party) and self.party["require"] != "off"

    @property
    def kill_rules(self) -> tuple:
        return tuple(r for r in self.bonus_rules if r.type in KILL_RULE_TYPES)

    @property
    def valid(self) -> bool:
        """A scoreable config: a skill race with a skill, or a boss race with
        at least one NPC."""
        if self.metric_kind == "skill":
            return bool(self.skill)
        if self.metric_kind == "boss":
            return bool(self.npcs)
        return False

    @property
    def is_team_race(self) -> bool:
        return self.format == "teams"

    @property
    def averages_teams(self) -> bool:
        """Whether a team's ranked score is per member rather than summed."""
        return self.is_team_race and self.team_scoring == "average"

    # ---- matcher precompute -------------------------------------------------
    def matcher_index(self) -> dict:
        """Plain-data snapshot for the state-load task dict — the engine's
        matcher works off this without importing the module (mirrors
        ``loot_sweep_index``)."""
        return {
            "metric_kind": self.metric_kind,
            "skill": self.skill,
            "npcs": list(self.npcs),
            "pet_rules": {
                pet: {"id": r.id, "points": r.points,
                      "duplicate_pets": r.duplicate_pets}
                for r in self.bonus_rules if r.type == "pet"
                for pet in r.pets
            },
            "time_rules": [
                {"id": r.id, "npc": r.npc, "threshold_ms": r.threshold_ms,
                 "points": r.points}
                for r in self.bonus_rules if r.type == "time_under"
            ],
            # Embedded task criteria, verbatim. The engine turns each ``task``
            # blob into a synthetic task dict at state load and runs the SAME
            # ``match_task`` over it that a real task gets — that is the whole
            # trick, and why one rule type buys the entire builder vocabulary.
            "task_rules": [
                {"id": r.id, "kinds": list(r.kinds), "task": dict(r.task or {})}
                for r in self.bonus_rules if r.type == "task"
            ],
            # Group content: the gate (None = no party setting at all) and the
            # rules that pay per credited kill.
            "party": dict(self.party) if self.party else None,
            "kill_rules": [
                {"id": r.id, "type": r.type, "max_kc": r.max_kc}
                for r in self.kill_rules
            ],
        }

    @property
    def has_milestones(self) -> bool:
        return any(r.type == "milestone" for r in self.bonus_rules)


# --------------------------------------------------------------------------- #
# Ledger folds
# --------------------------------------------------------------------------- #
def _row_sort_key(row):
    """Deterministic award order — "the first ``max_awards`` qualifying kills
    count" must not depend on query order. created_at may be None on unsaved
    rows folded via ``include``; those sort last (they are the newest)."""
    created = getattr(row, "created_at", None)
    return (created is None, created, getattr(row, "id", None) or 0)


def fold_rows(rows: Iterable, config: CompetitionConfig) -> dict:
    """Per-player standings input from applied ledger rows.

    Returns ``{player_id: {"gained": int, "bonus_points": int,
    "bonus": {rule_id: {"type", "count", "awarded", "points",
    "progress", "need"}}, "by_npc": {npc: int}}}``.

    ``by_npc`` splits a boss race's gained kills by the normalized boss name
    in each row's ``matched_target``. Rows with no (or an unraced) boss land
    under ``""`` so the parts always sum to ``gained``. Empty on skill races.

    Three dialects share the ledger, told apart by the note's type segment
    (see the module docstring) and folded in three passes:

    1. **Untagged** rows are gained metric units. **Discrete** rules
       (``pet`` / ``time_under``) count one award per row, ``quantity`` being
       the points; ``awarded`` / ``points`` stop at the rule's per-player cap
       (rows beyond it contribute 0). **Task** rows are only bucketed here.
    2. **Task** rules fold their bucketed rows through the shared progress
       cores — the same functions the real task would use — then pay
       ``points`` per ``need`` units, capped at ``max_awards``. The points
       come from the RULE, not the row, so a partly-collected set pays
       nothing and a 3× stack of one listed item is worth one item.
    3. **Kill** rules (``party`` / ``learner``) count one award per row up to
       the cap, sum the rows' units into ``progress`` and price it once
       (:func:`kill_rule_points`), so a percentage never rounds per kill.
    4. **Milestone** rules read the gained total computed in pass 1 and write
       no ledger rows at all.

    The cap is enforced HERE, not only at record time, so a revoked award
    frees its slot and an over-cap row that slipped a gate can never pay out.
    """
    per: dict = {}
    task_rows: dict = {}
    kill_slots: set = set()
    split_npcs = config.metric_kind == "boss"
    raced = set(config.npcs)
    for row in sorted(rows, key=_row_sort_key):
        player_id = getattr(row, "player_id", None)
        if player_id is None:
            continue
        entry = per.setdefault(player_id,
                               {"gained": 0, "bonus_points": 0, "bonus": {},
                                "by_npc": {}})
        quantity = max(_int(getattr(row, "quantity", 1), 1), 1)
        parsed = parse_bonus_note(getattr(row, "note", None))
        if parsed is None:
            entry["gained"] += quantity
            if split_npcs:
                npc = _norm(getattr(row, "matched_target", None))
                npc = npc if npc in raced else ""
                entry["by_npc"][npc] = entry["by_npc"].get(npc, 0) + quantity
            continue
        rule_type, rule_id = parsed
        rule = config.rules_by_id.get(rule_id)
        # Trust the CONFIG's type over the note's when the rule still exists:
        # a draft-time edit may have changed the dialect under rows already
        # written, and the fold must read them the way the live rule means.
        effective_type = rule.type if rule is not None else rule_type
        slot = entry["bonus"].setdefault(
            rule_id, {"type": effective_type, "count": 0,
                      "awarded": 0, "points": 0})
        slot["count"] += 1
        if effective_type == MANUAL_RULE_TYPE and rule is None:
            # One row = one organiser award; quantity is the points, no cap.
            slot["awarded"] += 1
            slot["points"] += quantity
            entry["bonus_points"] += quantity
            continue
        if effective_type == "task":
            task_rows.setdefault((player_id, rule_id), []).append(row)
            continue
        if effective_type in KILL_RULE_TYPES:
            # One row per kill: the cap counts kills, the units (mates in the
            # kill, or 1) sum toward points priced after this pass.
            if rule is None or slot["awarded"] >= rule.max_awards:
                continue
            slot["awarded"] += 1
            slot["progress"] = slot.get("progress", 0) + quantity
            kill_slots.add((player_id, rule_id))
            continue
        if effective_type not in DISCRETE_RULE_TYPES:
            # ``milestone`` (writes no rows), or a dialect this deploy has
            # never heard of. Recognised as a bonus row — which is what keeps
            # it out of ``gained`` — but it pays nothing, because reading a
            # row's quantity as points is only safe for the discrete types.
            continue
        cap = rule.max_awards if rule is not None else 1
        if slot["awarded"] >= cap:
            continue  # over the per-player cap — dead weight, pays nothing
        # A discrete row's quantity IS the points at award time; a rule edit
        # while drafting doesn't rewrite history (configs lock at activation).
        slot["awarded"] += 1
        slot["points"] += quantity
        entry["bonus_points"] += quantity

    for (player_id, rule_id), rule_rows in task_rows.items():
        rule = config.rules_by_id.get(rule_id)
        slot = per[player_id]["bonus"][rule_id]
        if rule is None:
            continue  # rule deleted while drafting — its rows pay nothing
        if rule.drop_mode:
            fold = drop_rule_fold(rule_rows, rule)
            slot["awarded"] = fold["drops"]
            slot["points"] = fold["points"]
            if rule.set_bonus:
                slot["progress"] = fold["found"]
                slot["need"] = len(rule.item_points)
            per[player_id]["bonus_points"] += slot["points"]
            continue
        progress = progress_from_rows(
            rule_rows, rule.progress_kind,
            (rule.task or {}).get("config") or {}, rule.cap_units)
        awarded = min(progress // rule.need, rule.max_awards)
        slot["progress"] = progress
        slot["need"] = rule.need
        slot["awarded"] = awarded
        slot["points"] = awarded * rule.points
        per[player_id]["bonus_points"] += slot["points"]

    for player_id, rule_id in kill_slots:
        slot = per[player_id]["bonus"][rule_id]
        slot["points"] = kill_rule_points(config.rules_by_id[rule_id],
                                          slot.get("progress", 0), config)
        per[player_id]["bonus_points"] += slot["points"]

    for rule in config.bonus_rules:
        if rule.type != "milestone":
            continue
        for entry in per.values():
            awarded = min(_int(entry.get("gained")) // rule.step, rule.max_awards)
            if awarded <= 0:
                continue
            points = awarded * rule.points
            entry["bonus"][rule.id] = {
                "type": "milestone", "count": awarded, "awarded": awarded,
                "points": points, "progress": _int(entry.get("gained")),
                "need": rule.step}
            entry["bonus_points"] += points
    return per


def drop_rule_fold(rows: Iterable, rule: CompetitionBonusRule) -> dict:
    """One player's score on a drop rule that prices items one by one:
    ``{"drops": scoring drops, "points": total, "found": different listed
    items}``.

    One row is one drop. Drops count in the order they landed until the
    player reaches ``max_awards`` of them. ``every`` pays the row's quantity,
    which the matcher already weighted (item points x stack size).
    ``distinct`` pays an item's points the first time only; a row naming no
    listed item (an organiser's hand-made credit) pays its quantity."""
    drops = points = 0
    seen: set = set()
    for row in sorted(rows, key=_row_sort_key):
        if drops >= rule.max_awards:
            break
        key = _item_norm(getattr(row, "matched_target", None))
        quantity = max(_int(getattr(row, "quantity", 1), 1), 1)
        if rule.drop_mode == "distinct" and key in rule.item_points:
            if key in seen:
                continue
            quantity = rule.item_points[key][1]
        if key in rule.item_points:
            seen.add(key)
        drops += 1
        points += quantity
    if rule.set_bonus and len(seen) >= len(rule.item_points):
        points += rule.set_bonus
    return {"drops": drops, "points": points, "found": len(seen)}


def bonus_award_count(rows: Iterable, player_id, rule_id: int) -> int:
    """Surviving award rows one player holds for one rule — the record-time
    cap gate's input (``_row_advances_progress``). Counts every applied row,
    capped or not, because a row past the cap should not even be recorded."""
    n = 0
    for row in rows:
        if getattr(row, "player_id", None) != player_id:
            continue
        parsed = parse_bonus_note(getattr(row, "note", None))
        if parsed is not None and parsed[1] == int(rule_id):
            n += 1
    return n


def rule_rows(rows: Iterable, player_id, rule_id: int) -> list:
    """One player's surviving ledger rows for one rule — the input both the
    task fold and the record-time gate work from."""
    out = []
    for row in rows:
        if getattr(row, "player_id", None) != player_id:
            continue
        parsed = parse_bonus_note(getattr(row, "note", None))
        if parsed is not None and parsed[1] == int(rule_id):
            out.append(row)
    return out


def task_rule_progress(rows: Iterable, rule: CompetitionBonusRule) -> int:
    """Progress units the given rows represent toward one ``task`` rule,
    clamped at the point past which nothing more can be earned.

    The record-time gate (``_row_advances_progress``) calls this twice — with
    and without the candidate row — and records only if the number moved. That
    is deliberately PROGRESS, not awards: the third item of a five-item set
    earns nothing yet but must still be recorded, or the set can never
    complete."""
    if rule.drop_mode:
        # Every scoring drop moves the points; a repeat of an item that only
        # counts once, or a drop past the limit, does not.
        return drop_rule_fold(rows, rule)["points"]
    return progress_from_rows(rows, rule.progress_kind,
                              (rule.task or {}).get("config") or {},
                              rule.cap_units)


def points_for_gained(gained: int, config: CompetitionConfig) -> int:
    """Points-mode conversion of gained metric units (floor)."""
    rate = max(config.gained_per_point, 1)
    return max(_int(gained), 0) // rate


def player_points(entry: dict, config: CompetitionConfig) -> int:
    """One player's combined points (points mode): converted gained + bonus."""
    return points_for_gained(entry.get("gained", 0), config) + _int(entry.get("bonus_points"))


def rank_value(entry: dict, config: CompetitionConfig) -> int:
    """The number a player is RANKED by under the event's ranking mode."""
    if config.ranking_mode == "points":
        return player_points(entry, config)
    return _int(entry.get("gained"))


def team_totals(per_player: dict, config: CompetitionConfig) -> tuple:
    """``(gained_total, score_total)`` across every player of ONE team's fold
    — that team's ``EventProgress.progress`` and summed ranked value. (On an
    individual race the one roster team holds everybody.)"""
    gained_total = sum(_int(e.get("gained")) for e in per_player.values())
    score_total = sum(rank_value(e, config) for e in per_player.values())
    return gained_total, score_total


def team_member_count(per_player: dict, roster_ids: Iterable = ()) -> int:
    """How many players an averaged team score is divided by: everyone on the
    roster now, plus anyone who left but still has rows on the team. A
    departed member's gains stay in the team total (history stands), so they
    must stay in the divisor too, or the average would inflate."""
    return len({pid for pid in roster_ids if pid is not None}
               | {pid for pid in per_player if pid is not None})


def team_score(per_player: dict, config: CompetitionConfig,
               roster_ids: Iterable = ()) -> float:
    """The number a team is RANKED by — what ``EventTeam.score`` holds.

    The summed ranked value of the team's fold, or (``team_scoring:
    average`` on a team race) that sum per team member, rounded to 2dp.
    Individual races always sum: their one roster team is scaffolding."""
    _gained, total = team_totals(per_player, config)
    if not config.averages_teams:
        return total
    members = team_member_count(per_player, roster_ids)
    return round(total / members, 2) if members else 0


def _sum_maps(maps: Iterable) -> dict:
    """Key-wise integer sum of several ``{key: int}`` maps (zeros dropped)."""
    out: dict = {}
    for m in maps:
        for key, value in (m or {}).items():
            n = _int(value)
            if n:
                out[key] = out.get(key, 0) + n
    return out


def team_standings(teams: Iterable, folds: dict, config: CompetitionConfig,
                   names: dict) -> list:
    """Ranked team rows for a team race.

    ``teams`` is ``[{"team_id", "name", "color", "roster_ids"}]``; ``folds``
    maps team id -> that team's :func:`fold_rows` output; ``names`` maps
    player id -> display name (for each team's top player). ``score`` is the
    ranked number (:func:`team_score`); ``total`` and ``average`` are both
    always present so a surface can show the other one alongside.
    ``by_npc`` (kills per boss) and ``bonus_by_rule`` (points per rule id)
    sum the team's own fold, so a player who changed team counts on each
    team for what they scored there."""
    rows = []
    for team in teams:
        team_id = team.get("team_id")
        per = folds.get(team_id) or {}
        roster_ids = list(team.get("roster_ids") or ())
        gained, total = team_totals(per, config)
        members = team_member_count(per, roster_ids)
        top = None
        for pid, entry in per.items():
            value = rank_value(entry, config)
            if value <= 0:
                continue
            name = names.get(pid) or f"Player {pid}"
            if (top is None or value > top["value"]
                    or (value == top["value"] and _norm(name) < _norm(top["player_name"]))):
                top = {"player_id": pid, "player_name": name, "value": value}
        rows.append({
            "team_id": team_id,
            "name": team.get("name") or f"Team {team_id}",
            "color": team.get("color"),
            "members": members,
            "active": sum(1 for e in per.values()
                          if _int(e.get("gained")) > 0 or _int(e.get("bonus_points")) > 0),
            "gained": gained,
            "bonus_points": sum(_int(e.get("bonus_points")) for e in per.values()),
            "points": sum(player_points(e, config) for e in per.values()),
            "total": total,
            "average": round(total / members, 2) if members else 0,
            "score": team_score(per, config, roster_ids),
            "top_player": top,
            "by_npc": _sum_maps(e.get("by_npc") for e in per.values()),
            "bonus_by_rule": _sum_maps(
                {rid: slot.get("points") for rid, slot in (e.get("bonus") or {}).items()}
                for e in per.values()),
        })
    rows.sort(key=lambda r: (-r["score"], -r["total"], -r["gained"],
                             _norm(r["name"]), r["team_id"] or 0))
    for i, row in enumerate(rows):
        row["rank"] = i + 1
    return rows


# --------------------------------------------------------------------------- #
# Standings
# --------------------------------------------------------------------------- #
def standings(per_player: dict, config: CompetitionConfig, names: dict,
              wom_rows: Optional[list] = None, player_teams: Optional[dict] = None,
              team_names: Optional[dict] = None) -> list:
    """Merged, ranked standings rows.

    ``per_player`` is :func:`fold_rows` output (DT-tracked players);
    ``names`` maps player_id -> display name. ``wom_rows`` (linked/created
    events) is the cached WOM participation list — dicts with
    ``wom_player_id`` / ``display_name`` / ``gained`` and optionally the
    resolved ``player_id`` and the WOM ``team_name``. WOM rows whose player is
    already in ``per_player`` are dropped (the ledger row is richer — it
    carries plugin top-ups and bonuses); the rest render as unregistered
    display-only rows (no bonus points — bonuses need plugin data, which
    needs an account).

    ``player_teams`` (player_id -> team_id) and ``team_names`` (team_id ->
    name) attach each row's team on a team race; a WOM-only row falls back to
    its WOM team name. Rows carry ``team_id``/``team_name`` as None otherwise.
    """
    player_teams = player_teams or {}
    team_names = team_names or {}
    team_by_norm = {_norm(n): tid for tid, n in team_names.items() if n}

    def _team_of(player_id, wom_team=None):
        tid = player_teams.get(player_id) if player_id is not None else None
        if tid is None and wom_team:
            tid = team_by_norm.get(_norm(wom_team))
        if tid is not None:
            return tid, team_names.get(tid)
        return None, (str(wom_team).strip() or None) if wom_team else None

    rows: list = []
    seen_norm_names = set()
    for player_id, entry in per_player.items():
        name = names.get(player_id) or f"Player {player_id}"
        seen_norm_names.add(_norm(name))
        team_id, team_name = _team_of(player_id)
        rows.append({
            "player_id": player_id,
            "wom_player_id": None,
            "player_name": name,
            "registered": True,
            "gained": _int(entry.get("gained")),
            "bonus_points": _int(entry.get("bonus_points")),
            "points": player_points(entry, config),
            "bonus": entry.get("bonus") or {},
            "by_npc": entry.get("by_npc") or {},
            "team_id": team_id,
            "team_name": team_name,
        })
    known_ids = set(per_player)
    for raw in wom_rows or ():
        if not isinstance(raw, dict):
            continue
        resolved = raw.get("player_id")
        if resolved is not None and resolved in known_ids:
            continue
        name = str(raw.get("display_name") or raw.get("player_name") or "").strip()
        if name and _norm(name) in seen_norm_names:
            # Same account under a not-yet-healed wom_id mismatch — the DT row
            # already shows it; a duplicate greyed row would double-display.
            continue
        gained = max(_int(raw.get("gained")), 0)
        entry = {"gained": gained, "bonus_points": 0}
        team_id, team_name = _team_of(resolved, raw.get("team_name"))
        rows.append({
            "player_id": resolved,
            "wom_player_id": raw.get("wom_player_id"),
            "player_name": name or "Unknown",
            "registered": False,
            "gained": gained,
            "bonus_points": 0,
            "points": player_points(entry, config),
            "bonus": {},
            "by_npc": {},
            "team_id": team_id,
            "team_name": team_name,
        })
    key = ("points" if config.ranking_mode == "points" else "gained")
    rows.sort(key=lambda r: (-r[key], -r["bonus_points"], -r["gained"],
                             _norm(r["player_name"])))
    for i, row in enumerate(rows):
        row["rank"] = i + 1
    return rows


# --------------------------------------------------------------------------- #
# Display helpers (shared by web + Discord so the wording never diverges)
# --------------------------------------------------------------------------- #
def format_gained(value: int, metric_kind: Optional[str]) -> str:
    """``2_481_034`` -> ``2.48M XP`` / ``312`` -> ``312 KC`` — the OSRS-style
    abbreviation every leaderboard surface shows for gained values."""
    value = max(_int(value), 0)
    if value >= 1_000_000_000:
        num = f"{value / 1_000_000_000:.2f}".rstrip("0").rstrip(".") + "B"
    elif value >= 1_000_000:
        num = f"{value / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"
    elif value >= 100_000:
        num = f"{value / 1_000:.1f}".rstrip("0").rstrip(".") + "K"
    else:
        num = f"{value:,}"
    unit = "XP" if metric_kind == "skill" else "KC"
    return f"{num} {unit}"


def score_text(entry_value: int, config: CompetitionConfig) -> str:
    """The ranked number, worded for its ranking mode — ``"2.48M XP"`` /
    ``"312 KC"`` in gained mode, ``"270 pts"`` in points mode."""
    if config.ranking_mode == "points":
        return f"{max(_int(entry_value), 0):,} pts"
    return format_gained(entry_value, config.metric_kind)


def standings_table(row: dict, config: CompetitionConfig, *, team: bool = False) -> dict:
    """One standings row's columns for the Discord table: ``{"headers",
    "cells"}`` without the rank and name, which the renderer adds. Bonus and
    points only exist on a race ranked by points."""
    unit = "XP" if config.metric_kind == "skill" else "KC"
    headers = [unit]
    cells = [format_gained(row.get("gained"), config.metric_kind).rsplit(" ", 1)[0]]
    if config.ranking_mode == "points":
        if not team:
            headers.append("Bonus")
            cells.append(f"{_int(row.get('bonus_points')):,}")
        headers.append("Pts")
        cells.append(_format_fraction(row.get("score")) if team
                     else f"{_int(row.get('points')):,}")
    elif team and config.averages_teams:
        headers.append("Avg")
        cells.append(_format_fraction(row.get("score")))
    return {"headers": headers, "cells": cells}


#: Rules the start announcement spells out before pointing at the event page.
MAX_ANNOUNCED_RULES = 8


def scoring_lines(config: CompetitionConfig) -> list:
    """How the race is scored, one plain line per way to earn points — the
    start announcement's "How to score" list."""
    skill = config.metric_kind == "skill"
    if config.ranking_mode != "points":
        return []
    per = config.gained_per_point
    if skill:
        lines = [f"1 point for every {per:,} XP" if per > 1 else "1 point per XP"]
    else:
        lines = ["1 point per kill" if per == 1 else f"1 point for every {per:,} kills"]
    rules = config.bonus_rules
    for rule in rules[:MAX_ANNOUNCED_RULES]:
        lines.append(_scoring_line(rule))
    if len(rules) > MAX_ANNOUNCED_RULES:
        lines.append(f"and {len(rules) - MAX_ANNOUNCED_RULES} more on the event page")
    return lines


def _scoring_line(rule: CompetitionBonusRule) -> str:
    label = rule_label(rule)
    if rule.type == "pet" and not rule.label:
        # The cap at the end already says whether duplicates pay.
        pets = [str(p).title() for p in rule.pets]
        label = pets[0] if len(pets) == 1 else "Any pet from this race"
    prices = sorted({pts for _name, pts in (rule.item_points or {}).values()})
    if rule.drop_mode and prices:
        span = (f"{prices[0]:,}" if len(prices) == 1
                else f"{prices[0]:,} to {prices[-1]:,}")
        line = f"{label}: +{span} points"
        if rule.set_bonus:
            line += f", +{rule.set_bonus:,} for the full set"
    elif rule.type in KILL_RULE_TYPES and getattr(rule, "scaling", None) == "multiply":
        line = label
    else:
        line = f"{label}: +{rule.points:,} " + ("point" if rule.points == 1 else "points")
    if not rule.unlimited:
        if rule.drop_mode and rule.max_awards > 1:
            line += f" (up to {rule.max_awards} drops)"
        elif not rule.drop_mode and rule.max_awards > 1:
            line += f" (up to {rule.max_awards} times)"
        elif not rule.drop_mode or not rule.item_points or len(rule.item_points) > 1:
            line += " (once)" if rule.max_awards == 1 else ""
    return line


def _format_fraction(value: float) -> str:
    """An averaged amount: the gained-style abbreviation for big numbers,
    one decimal for small ones (``12.5`` KC per member is a real answer)."""
    value = max(float(value or 0), 0.0)
    if value >= 100_000:
        return format_gained(int(round(value)), None).rsplit(" ", 1)[0]
    if value >= 100 or value == int(value):
        return f"{int(round(value)):,}"
    return f"{value:.1f}".rstrip("0").rstrip(".")


def team_score_text(value, config: CompetitionConfig) -> str:
    """A team's ranked number, worded — ``"2.48M XP"`` / ``"270 pts"`` for a
    summed team, ``"41.3K XP per member"`` / ``"12.5 pts per member"`` when
    the race averages."""
    if not config.averages_teams:
        return score_text(_int(round(float(value or 0))), config)
    unit = ("pts" if config.ranking_mode == "points"
            else ("XP" if config.metric_kind == "skill" else "KC"))
    return f"{_format_fraction(value)} {unit} per member"


def format_time_ms(ms: int) -> str:
    """``91_800`` -> ``1:31.8`` — OSRS kill-time style (tick precision keeps
    at most one decimal place; whole seconds drop it)."""
    ms = max(_int(ms), 0)
    total_seconds, rem_ms = divmod(ms, 1000)
    minutes, seconds = divmod(total_seconds, 60)
    if rem_ms:
        return f"{minutes}:{seconds:02d}.{rem_ms // 100}"
    return f"{minutes}:{seconds:02d}"


class CapEditRefused(ValueError):
    """A live per-player-cap edit that would rewrite history (ticket #581)."""


def raise_rule_cap(raw_config, rule_id: int, *, max_awards=None,
                   unlimited=None) -> tuple:
    """The one bonus-rule edit allowed while a race runs: RAISE a rule's
    per-player cap, or switch it to "No limit" (ticket #581).

    Only raising is safe. Every fold reads the cap at fold time, so lowering
    it would quietly take back points players already hold; points, criteria
    and rule types stay locked for the same reason. Raising never rewrites
    history, but it does not reach back either: the record-time gate stopped
    recording a player's progress once they hit the old cap, so only what is
    earned from the edit on counts — earlier ones need a manual award.

    Returns ``(new_config_dict, before, after)`` where before/after are
    ``{"max_awards", "unlimited"}`` for the audit row. Raises
    :class:`CapEditRefused` (with a reader-facing sentence) otherwise. Pure.
    """
    if isinstance(raw_config, str):
        try:
            raw_config = json.loads(raw_config)
        except (ValueError, TypeError):
            raw_config = None
    if not isinstance(raw_config, dict):
        raise CapEditRefused("This race has no saved settings to edit.")
    config = json.loads(json.dumps(raw_config))  # deep copy, JSON-safe
    rules = config.get("bonus_rules") or []
    metric_kind = config.get("metric_kind")
    for idx, raw in enumerate(rules):
        current = CompetitionBonusRule(raw, idx, metric_kind)
        if current.id != int(rule_id):
            continue
        before = {"max_awards": current.award_limit, "unlimited": current.unlimited}
        # Same pin as CompetitionBonusRule: a saturating set or a
        # state-condition task can only ever pay once.
        if current.type == "task" and (
                current.progress_kind not in REPEATABLE_PROGRESS_KINDS
                or (current.task or {}).get("type") in SINGLE_AWARD_TASK_TYPES):
            raise CapEditRefused("This bonus can only be earned once per player.")
        want_unlimited = current.unlimited if unlimited is None else unlimited is True
        if max_awards is None:
            want_limit = current.award_limit
        else:
            try:
                want_limit = int(max_awards)
            except (TypeError, ValueError):
                raise CapEditRefused("The limit must be a whole number.") from None
            if isinstance(max_awards, bool) or not (
                    MIN_AWARDS_PER_PLAYER <= want_limit <= MAX_AWARDS_PER_PLAYER):
                raise CapEditRefused(
                    f"The limit must be between {MIN_AWARDS_PER_PLAYER} and "
                    f"{MAX_AWARDS_PER_PLAYER}.")
        if current.unlimited:
            if not want_unlimited:
                raise CapEditRefused(
                    "This bonus already has no limit. Turning a limit back on "
                    "while the race runs would take away points players "
                    "already earned.")
            # The dormant number only matters if the toggle comes off, which
            # it can't while the race runs: nothing to change.
            return config, before, dict(before)
        if not want_unlimited and want_limit < current.award_limit:
            raise CapEditRefused(
                f"The limit can only go up while the race runs (it is "
                f"{current.award_limit} now). Lowering it would take away "
                f"points players already earned.")
        new_raw = dict(raw)
        new_raw["max_awards"] = want_limit
        if want_unlimited:
            new_raw["unlimited"] = True
        else:
            new_raw.pop("unlimited", None)
        rules[idx] = new_raw
        config["bonus_rules"] = rules
        after = {"max_awards": want_limit, "unlimited": want_unlimited}
        return config, before, after
    raise CapEditRefused("That bonus rule isn't part of this race.")


def metric_line(config: CompetitionConfig) -> Optional[str]:
    """One-line race description for announcements — ``**Skill** Mining —
    most XP gained wins`` / ``**Boss** Zulrah — most kills gained wins``;
    a team race says the TEAM wins (and "per member" when it averages)."""
    if config.is_team_race:
        who = "the team with the most"
        tail = " per member wins" if config.averages_teams else " wins"
    else:
        who, tail = "most", " wins"
    if config.ranking_mode == "points":
        # Bonus rules can outscore raw gains, so "most kills gained" would
        # name the wrong winner on a points race (ticket #581).
        if config.metric_kind == "skill" and config.skill:
            return f"**Skill** {config.skill.title()} — {who} points{tail}"
        if config.metric_kind == "boss" and config.npcs:
            return f"**Boss** {_race_names(config.npcs)} — {who} points{tail}"
        return None
    if config.metric_kind == "skill" and config.skill:
        return f"**Skill** {config.skill.title()} — {who} XP gained{tail}"
    if config.metric_kind == "boss" and config.npcs:
        return f"**Boss** {_race_names(config.npcs)} — {who} kills gained{tail}"
    return None


#: Bosses recorded under a name players don't use for them.
_BOSS_NAMES = {"lunar chest": "Moons of Peril"}


def boss_name(name) -> str:
    """A raced boss as players say it: "lunar chest" -> "Moons of Peril"."""
    text = str(name or "")
    return _BOSS_NAMES.get(" ".join(text.lower().split())) or text.title()


def _race_names(npcs) -> str:
    names = ", ".join(boss_name(n) for n in npcs[:3])
    if len(npcs) > 3:
        names += f" (+{len(npcs) - 3} more)"
    return names


def rule_label(rule: CompetitionBonusRule) -> str:
    """Human sentence for one rule — the wizard preview, the "how points
    work" card and the Discord award line all render exactly this."""
    if rule.label:
        return rule.label
    if rule.type == "pet":
        # "New" only while duplicates don't pay: with them on, any drop does.
        head = "Pet" if rule.duplicate_pets else "New pet"
        if len(rule.pets) == 1:
            return f"{head}: {rule.pets[0].title()}"
        return head
    if rule.type == "time_under":
        npc = boss_name(rule.npc)
        return f"{npc} kill under {format_time_ms(rule.threshold_ms)}"
    if rule.type == "milestone":
        # The unit is a property of the RACE, not of the step's size — a boss
        # race with a 1,000-kill milestone was reading "Every 1,000 XP".
        unit = "XP" if rule.metric_kind == "skill" else "kills"
        return f"Every {rule.step:,} {unit}"
    if rule.type == "task":
        return task_rule_label(rule)
    if rule.type == "party":
        who = "teammate" if rule.mates == "team" else "clanmate"
        return f"Each {who} in the kill"
    if rule.type == "learner":
        return f"Kill with a learner (under {rule.max_kc:,} KC)"
    return "Bonus"


def task_rule_label(rule: CompetitionBonusRule) -> str:
    """Fallback sentence for a ``task`` rule the admin didn't name. The
    validator normally writes a ``label``, so this is the safety net — it
    describes the SHAPE, since the criteria themselves can be a 40-item list."""
    task = rule.task or {}
    ttype = task.get("type")
    need = rule.need
    if rule.drop_mode:
        only = (next(iter(rule.item_points.values()))[0]
                if len(rule.item_points) == 1 else None)
        if rule.drop_mode == "every":
            return f"Every {only}" if only else "Every listed drop"
        if only:
            return f"First {only}"
        return ("Each listed drop once, plus the full set" if rule.set_bonus
                else "Each listed drop once")
    if ttype == "loot_value":
        return f"{format_gained(need, None).replace(' KC', '')} GP of loot"
    if ttype == "pb_target":
        return "Fast kill" if need <= 1 else f"{need:,} fast kills"
    if ttype == "ca_target":
        return "A combat achievement" if need <= 1 else f"{need:,} combat achievements"
    if ttype == "pet_collection":
        return "A pet"
    if ttype == "skill_target":
        return f"Reach level {need}"
    if rule.progress_kind == "distinct":
        return f"Collect all {need:,} listed drops"
    if rule.progress_kind == "groups":
        return "Complete the listed sets"
    if rule.progress_kind == "any_path":
        return "Complete any one of the listed goals"
    if rule.progress_kind == "points":
        return f"{need:,} points of listed loot"
    return "A listed drop" if need <= 1 else f"{need:,} listed drops"


def rule_scope_line(rule: CompetitionBonusRule) -> Optional[str]:
    """Where a rule's criteria count — the honesty line every surface shows.

    ``None`` for rules that are inherently scoped (a kill time names its
    boss). A sotw item rule returns the "counts anywhere" wording: there is no
    item-to-skill dataset, so it genuinely cannot be scoped to the raced
    skill, and participants must not be left to assume otherwise."""
    if rule.unscoped:
        return "counts anywhere"
    if rule.scope:
        names = ", ".join(boss_name(n) for n in rule.scope[:3])
        if len(rule.scope) > 3:
            names += f" (+{len(rule.scope) - 3} more)"
        return f"at {names}"
    return None


def bonus_detail(rule_id: int, config: CompetitionConfig,
                 awarded_n: int, matched_target=None,
                 time_text: Optional[str] = None,
                 points: Optional[int] = None) -> dict:
    """Notification payload for one bonus award (``event_competition_bonus``):
    everything the message layout needs, pre-worded. ``time_text`` is the
    kill time recovered from the ledger note's human half (``bonus:… | 0:52.6``)
    — the row is the only durable carrier of it. ``points`` overrides the
    rule's per-award value with what this award actually moved the total by
    (task rules pay ``points`` per completed ``need``, which is not the same as
    one row's quantity)."""
    rule = config.rules_by_id.get(int(rule_id))
    if rule is None and int(rule_id) == MANUAL_RULE_ID:
        # ``time_text`` is the note's human half — for a manual award, the
        # organiser's reason.
        reason = f"Manual award: {time_text}" if time_text else "Manual award"
        return {"rule_id": MANUAL_RULE_ID, "type": MANUAL_RULE_TYPE,
                "points": _int(points), "label": "Manual award",
                "reason": reason, "scope_line": None,
                "cap_line": f"{_ordinal(awarded_n)} award",
                "max_awards": UNLIMITED_AWARDS, "unlimited": True,
                "awarded_n": awarded_n}
    if rule is None:
        return {"rule_id": int(rule_id), "label": "Bonus",
                "points": _int(points), "cap_line": None, "type": None,
                "reason": "Bonus", "scope_line": None}
    if rule.type == "time_under" and time_text:
        reason = (f"{boss_name(rule.npc)} in {time_text} "
                  f"(under {format_time_ms(rule.threshold_ms)})")
    elif rule.type == "pet" and matched_target:
        head = "Pet" if rule.duplicate_pets else "New pet"
        reason = f"{head}: {str(matched_target).strip()}"
    elif rule.drop_mode and matched_target:
        # The item is the news; "Every listed drop: Jar of swamp" isn't.
        item = str(matched_target).strip()
        reason = f"{rule.label}: {item}" if rule.label else item
    elif rule.type == "task" and matched_target and rule.need <= 1:
        # A one-shot task rule is fully described by what triggered it.
        reason = f"{rule_label(rule)}: {str(matched_target).strip()}"
    else:
        reason = rule_label(rule)
    if rule.unlimited:
        cap_line = f"{_ordinal(awarded_n)} award"
    elif rule.max_awards > 1 and rule.drop_mode:
        cap_line = f"Drop {min(awarded_n, rule.max_awards)} of {rule.max_awards}"
    elif rule.max_awards > 1:
        cap_line = f"Award {min(awarded_n, rule.max_awards)} of {rule.max_awards}"
    else:
        cap_line = None
    return {
        "rule_id": rule.id,
        "type": rule.type,
        "points": _int(points) if points is not None else rule.points,
        "label": rule_label(rule),
        "reason": reason,
        "scope_line": rule_scope_line(rule),
        "cap_line": cap_line,
        "max_awards": rule.max_awards,
        "unlimited": rule.unlimited,
        "awarded_n": min(awarded_n, rule.max_awards),
    }


def _ordinal(n: int) -> str:
    """1st, 2nd, 3rd, 4th ... 11th, 12th, 13th ... 21st."""
    n = _int(n)
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n:,}{suffix}"
