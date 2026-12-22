"""Client for GuildTracker's private HTTP interface (dev-tracker #47, t501).

DropTracker talks to GuildTracker (guildtracker.app) exactly as any outside
service would: HTTPS with a key, no shared database. This module is the only
place that knows the wire format. Everything above it (link sync, the event
reader, name pushes, voice awards) works in plain dicts and typed errors.

**Private.** Users never see the words API, app, key or webhook. Nothing in
here is user-facing; keep it that way when you surface an error.

Config (``.env``):

* ``GUILDTRACKER_API_URL``  default ``https://guildtracker.app/api/v1``
* ``GUILDTRACKER_API_KEY``  ``gt_sk_...``. Issued by the owner (t512). Never
  logged, never in an exception message, never in ``repr``.

Behaviour:

* Timeouts 5 s connect / 15 s read.
* Retries with exponential backoff + jitter on 429, 5xx and network errors
  (honouring ``Retry-After`` when sent), then gives up with a typed error.
* A small local token bucket keeps this process under GuildTracker's budget
  (20 req/s, burst 60; we stay well inside it).
* A circuit breaker: after ``BREAKER_FAILURES`` consecutive failed calls the
  client refuses instantly for ``BREAKER_SECONDS``, so a GuildTracker outage
  costs callers nothing (they are all background loops, but they share a
  process with other loops).
* ``{"error": {"code", "message"}}`` bodies become :class:`GuildTrackerError`
  with ``.status`` and ``.code``; a 404 on a guild path is :class:`NotConnected`
  (GuildTracker answers 404 for a server that has not connected us, or has
  disconnected, the same as for an unknown server).
* Every id is a string on the wire; this module accepts ints or strings and
  always sends and returns strings.

Sync only: the callers run in worker threads (``asyncio.to_thread``). The
bots never call GuildTracker directly.
"""
from __future__ import annotations

import os
import random
import threading
import time
from typing import Any, Iterable, Iterator, Optional

import httpx

DEFAULT_BASE_URL = "https://guildtracker.app/api/v1"
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 15.0
MAX_ATTEMPTS = 4
BACKOFF_BASE = 0.5
BACKOFF_MAX = 20.0
#: Local budget: GuildTracker allows 20/s with a burst of 60. Stay under it.
RATE_PER_SECOND = 15.0
RATE_BURST = 30
BREAKER_FAILURES = 5
BREAKER_SECONDS = 60.0
USER_AGENT = "DropTracker/1 (+https://www.droptracker.io)"

#: Event types the DropTracker reader asks for.
EVENT_TYPES = ("ign.updated", "ign.cleared", "ign.nickname_failed", "voice.session")


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class GuildTrackerError(Exception):
    """A call failed. ``status`` is the HTTP status (0 = no response),
    ``code`` GuildTracker's error code when it sent one."""

    def __init__(self, message: str, *, status: int = 0, code: Optional[str] = None):
        super().__init__(message)
        self.status = int(status or 0)
        self.code = code
        self.message = message

    @property
    def retryable(self) -> bool:
        return self.status == 0 or self.status == 429 or self.status >= 500


class NotConnected(GuildTrackerError):
    """The server has not connected DropTracker (or disconnected it)."""


class MissingScope(GuildTrackerError):
    """The server connected us but did not allow this (names or voice)."""


class NotConfigured(GuildTrackerError):
    """No key in the environment. Everything that needs GuildTracker idles."""


class BreakerOpen(GuildTrackerError):
    """Recent calls kept failing; not trying again yet."""


def _error_from_response(resp: httpx.Response, path: str) -> GuildTrackerError:
    code, message = None, f"HTTP {resp.status_code}"
    try:
        body = resp.json()
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict):
            code = err.get("code") or None
            message = str(err.get("message") or message)
    except Exception:
        pass
    if resp.status_code == 404 and path.startswith("/guilds/"):
        return NotConnected(message, status=404, code=code)
    if resp.status_code == 403 and code == "missing_scope":
        return MissingScope(message, status=403, code=code)
    return GuildTrackerError(message, status=resp.status_code, code=code)


# --------------------------------------------------------------------------- #
# Local limiter + breaker (per process, thread-safe)
# --------------------------------------------------------------------------- #
class TokenBucket:
    def __init__(self, rate: float, burst: int, clock=time.monotonic, sleep=time.sleep):
        self.rate, self.burst = float(rate), float(burst)
        self.tokens = float(burst)
        self.clock, self.sleep = clock, sleep
        self.at = clock()
        self.lock = threading.Lock()

    def take(self) -> None:
        while True:
            with self.lock:
                now = self.clock()
                self.tokens = min(self.burst, self.tokens + (now - self.at) * self.rate)
                self.at = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                wait = (1 - self.tokens) / self.rate
            self.sleep(wait)


class Breaker:
    def __init__(self, failures: int = BREAKER_FAILURES, seconds: float = BREAKER_SECONDS,
                 clock=time.monotonic):
        self.failures, self.seconds, self.clock = failures, seconds, clock
        self.count = 0
        self.open_until = 0.0
        self.trips = 0
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            return self.clock() >= self.open_until

    def ok(self) -> None:
        with self.lock:
            self.count = 0

    def fail(self) -> None:
        with self.lock:
            self.count += 1
            if self.count >= self.failures:
                self.open_until = self.clock() + self.seconds
                self.count = 0
                self.trips += 1


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
def sid(value) -> str:
    """Ids travel as strings. ``0`` is a valid id; ``None`` is not."""
    if value is None:
        raise ValueError("id is required")
    return str(int(value)) if isinstance(value, int) else str(value).strip()


class GuildTrackerClient:
    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None, *,
                 transport: Optional[httpx.BaseTransport] = None,
                 sleep=time.sleep, clock=time.monotonic,
                 bucket: Optional[TokenBucket] = None, breaker: Optional[Breaker] = None,
                 max_attempts: int = MAX_ATTEMPTS):
        self._key = (api_key if api_key is not None else os.getenv("GUILDTRACKER_API_KEY", "")).strip()
        self.base_url = (base_url or os.getenv("GUILDTRACKER_API_URL") or DEFAULT_BASE_URL).rstrip("/")
        self._sleep = sleep
        self.bucket = bucket or TokenBucket(RATE_PER_SECOND, RATE_BURST, clock=clock, sleep=sleep)
        self.breaker = breaker or Breaker(clock=clock)
        self.max_attempts = max(1, int(max_attempts))
        self.stats = {"calls": 0, "ok": 0, "errors": 0, "rate_limited": 0, "retries": 0, "breaker_refused": 0}
        self._http = httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )

    def __repr__(self) -> str:  # never show the key
        return f"<GuildTrackerClient {self.base_url} key={'set' if self._key else 'unset'}>"

    @property
    def configured(self) -> bool:
        return bool(self._key)

    def close(self) -> None:
        self._http.close()

    # -- core ------------------------------------------------------------ #
    def _backoff(self, attempt: int, retry_after: Optional[str]) -> float:
        if retry_after:
            try:
                return min(BACKOFF_MAX, max(0.0, float(retry_after)))
            except ValueError:
                pass
        base = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** attempt))
        return base / 2 + random.uniform(0, base / 2)

    def request(self, method: str, path: str, *, params: Optional[dict] = None,
                json: Any = None) -> Any:
        if not self._key:
            raise NotConfigured("GuildTracker is not configured on this server.")
        if not self.breaker.allow():
            self.stats["breaker_refused"] += 1
            raise BreakerOpen("GuildTracker calls are paused after repeated failures.")
        url = f"{self.base_url}{path}"
        headers = {"Authorization": f"Bearer {self._key}"}
        last: Optional[GuildTrackerError] = None
        for attempt in range(self.max_attempts):
            self.bucket.take()
            self.stats["calls"] += 1
            retry_after = None
            try:
                resp = self._http.request(method, url, params=params, json=json, headers=headers)
            except httpx.HTTPError as exc:
                # Message without the URL's query or any header: the key is in
                # a header, but be strict anyway.
                last = GuildTrackerError(f"network error: {type(exc).__name__}", status=0)
            else:
                if resp.status_code < 400:
                    self.breaker.ok()
                    self.stats["ok"] += 1
                    if resp.status_code == 204 or not resp.content:
                        return {}
                    return resp.json()
                last = _error_from_response(resp, path)
                if resp.status_code == 429:
                    self.stats["rate_limited"] += 1
                retry_after = resp.headers.get("Retry-After")
                if not last.retryable:
                    # An answer (400/401/403/404/409/422): the service is up.
                    self.breaker.ok()
                    self.stats["errors"] += 1
                    raise last
            if attempt + 1 < self.max_attempts:
                self.stats["retries"] += 1
                self._sleep(self._backoff(attempt, retry_after))
        self.stats["errors"] += 1
        self.breaker.fail()
        assert last is not None
        raise last

    def _pages(self, path: str, params: Optional[dict] = None) -> Iterator[dict]:
        params = dict(params or {})
        while True:
            body = self.request("GET", path, params=params)
            for row in body.get("data") or []:
                yield row
            nxt = body.get("next")
            if not nxt:
                return
            params["after"] = str(nxt)

    # -- endpoints --------------------------------------------------------- #
    def server_settings(self, guild_id, acting_user) -> dict:
        """The server's features and their settings, as ``acting_user`` (a
        Discord id) may see them. GuildTracker checks with Discord that they
        have Manage Server right now (403 ``not_manager`` if not)."""
        return self.request("GET", f"/guilds/{sid(guild_id)}/settings",
                            params={"acting_user": sid(acting_user)})

    def save_server_settings(self, guild_id, module: str, acting_user, *, data: Optional[dict] = None,
                             enabled: Optional[bool] = None, version: Optional[int] = None) -> dict:
        payload: dict = {"acting_user": sid(acting_user)}
        for key, value in (("data", data), ("enabled", enabled), ("version", version)):
            if value is not None:
                payload[key] = value
        return self.request("PATCH", f"/guilds/{sid(guild_id)}/settings/{module}", json=payload)

    # Ticket panels: same permission check as the settings, on every call.
    def ticket_panels(self, guild_id, acting_user) -> dict:
        return self.request("GET", f"/guilds/{sid(guild_id)}/ticket-panels",
                            params={"acting_user": sid(acting_user)})

    def save_ticket_panel(self, guild_id, acting_user, panel: dict, panel_id=None) -> dict:
        """Create a panel, or with ``panel_id`` replace it. ``types`` is the whole list."""
        path = f"/guilds/{sid(guild_id)}/ticket-panels"
        return self.request("POST" if panel_id is None else "PUT",
                            path if panel_id is None else f"{path}/{sid(panel_id)}",
                            json={"acting_user": sid(acting_user), "panel": panel})

    def ticket_panel_action(self, guild_id, acting_user, panel_id, action: str) -> dict:
        """``publish`` (post or update its message) or ``delete``."""
        return self.request("POST", f"/guilds/{sid(guild_id)}/ticket-panels/{sid(panel_id)}/{action}",
                            json={"acting_user": sid(acting_user)})

    def set_tickets_enabled(self, guild_id, acting_user, enabled: bool) -> dict:
        return self.request("PUT", f"/guilds/{sid(guild_id)}/ticket-panels/enabled",
                            json={"acting_user": sid(acting_user), "enabled": bool(enabled)})

    def whoami(self) -> dict:
        return self.request("GET", "/app")

    def guilds(self) -> list[dict]:
        """Every server that has connected DropTracker (all pages)."""
        return list(self._pages("/guilds", {"limit": 200}))

    def guild(self, guild_id) -> dict:
        return self.request("GET", f"/guilds/{sid(guild_id)}")

    def events(self, after, *, types: Iterable[str] = EVENT_TYPES, limit: int = 500) -> dict:
        """One page of the event log: ``{"data", "next", "has_more"}``.
        ``after`` is the saved cursor (``"0"`` to start)."""
        params = {"after": str(after if after is not None else "0"),
                  "limit": max(1, min(500, int(limit)))}
        if types:
            params["types"] = ",".join(types)
        body = self.request("GET", "/events", params=params)
        return {"data": list(body.get("data") or []),
                "next": str(body.get("next") if body.get("next") is not None else params["after"]),
                "has_more": bool(body.get("has_more"))}

    def igns(self, guild_id) -> list[dict]:
        return list(self._pages(f"/guilds/{sid(guild_id)}/igns", {"limit": 1000}))

    def lookup_igns(self, guild_id, names: list[str]) -> dict:
        names = [str(n) for n in names][:500]
        body = self.request("POST", f"/guilds/{sid(guild_id)}/igns/lookup", json={"names": names})
        return {k: str(v) for k, v in (body.get("matches") or {}).items()}

    def put_ign(self, guild_id, user_id, ign: str, alts: Optional[list[str]] = None,
                retry: bool = False) -> dict:
        """``retry``: try the nickname again even if the name is unchanged."""
        payload: dict = {"ign": ign}
        if retry:
            payload["retry"] = True
        if alts is not None:
            payload["alts"] = list(alts)
        return self.request("PUT", f"/guilds/{sid(guild_id)}/igns/{sid(user_id)}", json=payload)

    def delete_ign(self, guild_id, user_id) -> dict:
        return self.request("DELETE", f"/guilds/{sid(guild_id)}/igns/{sid(user_id)}")

    def voice_sessions(self, guild_id, *, since: Optional[str] = None, until: Optional[str] = None,
                       user_id=None) -> list[dict]:
        params: dict = {}
        if since:
            params["since"] = since
        if until:
            params["until"] = until
        if user_id is not None:
            params["user_id"] = sid(user_id)
        return list(self._pages(f"/guilds/{sid(guild_id)}/voice/sessions", params))

    def voice_totals(self, guild_id, *, start: Optional[str] = None, end: Optional[str] = None,
                     exclude: Iterable[str] = ()) -> list[dict]:
        params: dict = {}
        if start:
            params["from"] = start
        if end:
            params["to"] = end
        if exclude:
            params["exclude"] = ",".join(exclude)
        body = self.request("GET", f"/guilds/{sid(guild_id)}/voice/totals", params=params)
        return list(body.get("data") or [])


_shared: Optional[GuildTrackerClient] = None
_shared_lock = threading.Lock()


def client() -> GuildTrackerClient:
    """The process-wide client (one limiter and breaker per process)."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = GuildTrackerClient()
        return _shared


_interactive: Optional[GuildTrackerClient] = None


def interactive_client() -> GuildTrackerClient:
    """For calls a person is waiting on: one attempt, so a page never hangs
    through the background client's retries, and a save is never sent twice.
    Its own limiter and breaker, so it can't be starved by the workers' loop."""
    global _interactive
    with _shared_lock:
        if _interactive is None:
            _interactive = GuildTrackerClient(max_attempts=1)
        return _interactive


async def acall(fn, *args, **kwargs):
    """Run a client call from async code without blocking the loop."""
    import asyncio

    return await asyncio.to_thread(fn, *args, **kwargs)
