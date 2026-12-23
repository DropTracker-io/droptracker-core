"""Wrapped media: the render queue, the signed capture link, the capture plan
and the DM card.

The queue is what stands between a person pressing "make my video" and a
render on another machine, so the rules worth pinning are: asking twice is a
no-op, a person's request beats the batch, a renderer that dies gives its job
back, and a job that keeps failing stops being retried.
"""
import importlib.util
import os
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


wm = _load("_wrapped_media_under_test", "services/wrapped_media.py")
wc = _load("_wrapped_capture_under_test", "services/wrapped_capture.py")
worker = _load("_wrapped_worker_under_test", "scripts/wrapped_render_worker.py")


class FakeRedis:
    """The handful of commands the queue uses, with redis-py's semantics."""

    def __init__(self):
        self.h, self.l, self.z, self.kv = {}, {}, {}, {}

    def hgetall(self, k):
        return dict(self.h.get(k, {}))

    def hset(self, k, mapping):
        self.h.setdefault(k, {}).update({a: str(b) for a, b in mapping.items()})

    def delete(self, k):
        self.h.pop(k, None)
        self.kv.pop(k, None)

    def expire(self, k, s):
        return True

    def lpush(self, k, v):
        self.l.setdefault(k, []).insert(0, v)

    def rpush(self, k, v):
        self.l.setdefault(k, []).append(v)

    def rpop(self, k):
        lst = self.l.get(k) or []
        return lst.pop() if lst else None

    def lrem(self, k, n, v):
        self.l[k] = [x for x in self.l.get(k, []) if x != v]

    def llen(self, k):
        return len(self.l.get(k, []))

    def zadd(self, k, mapping):
        self.z.setdefault(k, {}).update(mapping)

    def zrem(self, k, m):
        return 1 if self.z.get(k, {}).pop(m, None) is not None else 0

    def zrangebyscore(self, k, lo, hi):
        return [m for m, sc in sorted(self.z.get(k, {}).items(), key=lambda x: x[1]) if sc <= hi]


@pytest.fixture
def r():
    return FakeRedis()


# --------------------------------------------------------------------------- #
# Queue
# --------------------------------------------------------------------------- #

def test_asking_twice_is_a_noop(r):
    assert wm.enqueue(r, 2026, 1, "video") == "queued"
    assert wm.enqueue(r, 2026, 1, "video") == "queued"
    assert r.llen(wm.queue_key("video", "lo")) == 1


def test_a_request_beats_the_batch(r):
    wm.enqueue(r, 2026, 1, "video", priority="lo")
    wm.enqueue(r, 2026, 2, "video", priority="hi")
    assert wm.claim(r, ["video"], "pc", now=0)["player_id"] == 2
    assert wm.claim(r, ["video"], "pc", now=0)["player_id"] == 1
    assert wm.claim(r, ["video"], "pc", now=0) is None


def test_asking_promotes_a_queued_batch_job(r):
    wm.enqueue(r, 2026, 1, "video", priority="lo")
    wm.enqueue(r, 2026, 2, "video", priority="lo")
    assert wm.enqueue(r, 2026, 2, "video", priority="hi", requested_by=0) == "promoted"
    assert r.llen(wm.queue_key("video", "lo")) == 1
    job = wm.claim(r, ["video"], "pc", now=0)
    assert job["player_id"] == 2
    # requested_by 0 is a real user id and must be kept.
    assert r.hgetall(wm.job_key(job["job_id"]))["requested_by"] == "0"


def test_kinds_are_claimed_in_the_order_given(r):
    wm.enqueue(r, 2026, 1, "gif")
    wm.enqueue(r, 2026, 1, "video")
    assert wm.claim(r, ["video", "gif"], "pc", now=0)["kind"] == "video"
    assert wm.claim(r, ["gif"], "box", now=0)["kind"] == "gif"


def test_dead_renderer_gives_the_job_back(r):
    wm.enqueue(r, 2026, 1, "video")
    job = wm.claim(r, ["video"], "pc", now=0)
    assert wm.claim(r, ["video"], "other", now=10) is None  # lease still held
    later = wm.LEASE_SECONDS["video"] + 1
    again = wm.claim(r, ["video"], "other", now=later)
    assert again["job_id"] == job["job_id"] and again["attempt"] == 2
    # The first renderer can no longer report on it.
    assert not wm.holds_lease(r, job["job_id"], "pc")
    assert wm.holds_lease(r, job["job_id"], "other")


def test_failures_retry_then_stop(r):
    wm.enqueue(r, 2026, 1, "gif")
    for attempt in range(1, wm.MAX_ATTEMPTS + 1):
        job = wm.claim(r, ["gif"], "pc", now=0)
        assert job["attempt"] == attempt
        out = wm.mark_failed(r, job["job_id"], "boom")
    assert out == "failed"
    assert wm.claim(r, ["gif"], "pc", now=0) is None
    assert wm.enqueue(r, 2026, 1, "gif") == "failed"
    assert wm.enqueue(r, 2026, 1, "gif", force=True) == "queued"


def test_done_is_reported_and_not_rerendered(r):
    wm.enqueue(r, 2026, 1, "video")
    job = wm.claim(r, ["video"], "pc", now=0)
    wm.mark_done(r, job["job_id"], "https://cdn/x.mp4", "wrapped/2026/1/video-a.mp4")
    assert wm.status(r, 2026, 1) == {"video": {"status": "done", "url": "https://cdn/x.mp4"}}
    assert wm.enqueue(r, 2026, 1, "video") == "done"
    assert r.z.get(wm.LEASES_KEY) == {}


def test_forced_rerender_leaves_no_stale_queue_entry(r):
    wm.enqueue(r, 2026, 1, "gif")
    wm.enqueue(r, 2026, 1, "gif", force=True)  # two list entries, one job
    assert wm.claim(r, ["gif"], "pc", now=0) is not None
    assert wm.claim(r, ["gif"], "pc", now=0) is None


def test_bad_inputs(r):
    with pytest.raises(ValueError):
        wm.enqueue(r, 2026, 1, "mov")
    with pytest.raises(ValueError):
        wm.parse_job_id("2026:1:mov")


# --------------------------------------------------------------------------- #
# Capture link and storage keys
# --------------------------------------------------------------------------- #

# Same vector as web test/wrapped.test.ts: minted here, checked there.
VECTOR = "1c8b546784062dcdcfc4fcf97ee76f58b83f275f94553f8496bcda20f6ebba27"


def test_capture_signature_matches_the_web_checker():
    assert wm.capture_signature("tok", 6959, 2026, 2_000_000_000) == VECTOR


def test_capture_url_expires_and_carries_no_token():
    url = wm.capture_url("https://www.droptracker.io/", "tok", 6959, 2026,
                         now=2_000_000_000 - wm.CAPTURE_LINK_SECONDS)
    assert url == ("https://www.droptracker.io/wrapped-image/6959/2026"
                   f"?exp=2000000000&sig={VECTOR}")
    assert "tok" not in url.split("?")[1].replace(VECTOR, "")


def test_object_keys_belong_to_their_job():
    key = wm.object_key(2026, 6959, "video")
    assert key.startswith("dt_img/wrapped/2026/6959/video-") and key.endswith(".mp4")
    assert wm.owns_object_key(key, 2026, 6959, "video")
    assert not wm.owns_object_key(key, 2026, 6960, "video")
    assert not wm.owns_object_key(key, 2026, 6959, "gif")
    assert not wm.owns_object_key("dt_img/wrapped/2026/6959/video-../../x.mp4", 2026, 6959, "video")
    assert wm.object_key(2026, 6959, "video") != key  # unguessable


def test_every_persona_has_a_track():
    keys = {"raider", "slayer", "pet_magnet", "spoon", "dry", "boss_hunter", "grinder",
            "night_owl", "weekend", "pker", "delver", "collector", "adventurer"}
    assert keys <= set(wm.PERSONA_TRACKS)
    assert wm.pick_track(None) == wm.DEFAULT_TRACK
    assert wm.pick_track("nope") == wm.DEFAULT_TRACK


def _plug(monkeypatch, name):
    """Load the real services/<name>.py over the unit suite's ``services`` stub."""
    path = os.path.join(_ROOT, "services", f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"services.{name}", path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, f"services.{name}", mod)
    monkeypatch.setattr(sys.modules["services"], name, mod, raising=False)
    spec.loader.exec_module(mod)
    return mod


def test_every_persona_track_is_hosted(monkeypatch):
    """A player job carries the track's download URL; a name outside the
    hosted catalog would render to the default track instead."""
    music = _plug(monkeypatch, "wrapped_music")
    for persona, name in wm.PERSONA_TRACKS.items():
        assert music.slug_for_name(name), f"{persona}: {name} is not hosted"
    assert music.slug_for_name("sea shanty 2") == "sea_shanty_2"
    assert music.slug_for_name("Undercurrent") is None


def test_player_job_gets_a_track_url(monkeypatch):
    """A None track_url means silence to the worker, so a player job must
    never send one (bug: every player video rendered silent)."""
    music = _plug(monkeypatch, "wrapped_music")
    _plug(monkeypatch, "wrapped_media")
    _plug(monkeypatch, "wrapped_design")
    wr = _load("_wrapped_render_route_under_test", "api/routes/wrapped_render.py")
    monkeypatch.setattr(music, "track_url", lambda slug: f"https://cdn/{slug}.m4a")
    monkeypatch.setattr(wr, "_story_persona", lambda subject, year: "raider")
    assert wr._story_track(6959, 2026) == ("Armadyl Alliance", "https://cdn/armadyl_alliance.m4a")
    monkeypatch.setattr(wr, "_story_persona", lambda subject, year: None)
    assert wr._story_track(6959, 2026) == ("Scape Main", "https://cdn/scape_main.m4a")


# --------------------------------------------------------------------------- #
# Capture plan
# --------------------------------------------------------------------------- #

KINDS = ["intro", "total_loot", "monthly", "biggest_drop", "luck", "driest",
         "spooned", "habits", "persona", "summary"]
DURS = [4500, 6000, 6500, 7000, 7000, 7500, 7500, 7000, 7500, 9000]


def test_video_plays_every_slide_in_real_time():
    segs = wc.plan_segments(KINDS, DURS, teaser=False)
    assert [s.slide for s in segs] == list(range(len(KINDS)))
    assert wc.total_ms(segs) == sum(DURS)
    assert len(wc.frame_times(segs[0], 30)) == 135  # 4.5 s at 30 fps


def test_teaser_picks_headline_slides_in_story_order():
    segs = wc.plan_segments(KINDS, DURS, teaser=True)
    assert [KINDS[s.slide] for s in segs] == [
        "total_loot", "biggest_drop", "luck", "spooned", "persona"]
    assert len(segs) == wc.TEASER_MAX_SLIDES


def test_teaser_fast_forwards_to_the_settled_frame_then_holds():
    seg = wc.plan_segments(KINDS, DURS, teaser=True)[0]  # total_loot, 6000 ms
    times = wc.frame_times(seg, 12)
    played = round(wc.TEASER_PLAY_MS / (1000 / 12))
    assert times[0] == 0
    assert times[played - 1] < seg.end_ms == 6000 - wc.SETTLED_BEFORE_END_MS
    assert times[played:] == [seg.end_ms] * round(wc.TEASER_HOLD_MS / (1000 / 12))
    assert times == sorted(times)


def test_teaser_without_headline_slides_still_plays_something():
    segs = wc.plan_segments(["intro", "habits"], [4500, 7000], teaser=True)
    assert [s.slide for s in segs] == [0, 1]


def test_specs_are_even_sized_9_16():
    for spec in wc.SPECS.values():
        assert spec.height % 2 == 0
        assert abs(spec.height / spec.width - 16 / 9) < 0.01


def test_ffmpeg_commands():
    cap = wc.Capture("/f", frames=300, ext="jpg")
    video = wc.ffmpeg_command(cap, wc.SPECS["video"], "/o.mp4", music="/m.ogg")
    assert video[video.index("-stream_loop") + 1] == "-1"
    af = video[video.index("-af") + 1]
    assert af.startswith("loudnorm=")                          # tracks play at one level
    assert af.endswith("afade=t=in:d=1,afade=t=out:st=8.00:d=2")  # 10 s, fade the last 2
    assert video[video.index("-t") + 1] == "10.000"
    assert "libx264" in video and "+faststart" in video
    silent = wc.ffmpeg_command(cap, wc.SPECS["video"], "/o.mp4", encoder="h264_nvenc")
    assert "-stream_loop" not in silent and "h264_nvenc" in silent
    gif = wc.ffmpeg_command(wc.Capture("/f", frames=10, ext="png"), wc.SPECS["gif"], "/o.gif")
    assert any("palettegen" in a for a in gif) and "-loop" in gif


# --------------------------------------------------------------------------- #
# Worker
# --------------------------------------------------------------------------- #

def test_worker_track_lookup(tmp_path):
    for name in ("Adventure.ogg", "scape main.mp3", "notes.txt"):
        (tmp_path / name).write_bytes(b"x")
    d = str(tmp_path)
    assert worker.find_track(d, "Adventure").endswith("Adventure.ogg")
    assert worker.find_track(d, "Wilderness").endswith("scape main.mp3")
    (tmp_path / "scape main.mp3").unlink()
    assert worker.find_track(d, "Wilderness").endswith("Adventure.ogg")
    assert worker.find_track(None, "Adventure") is None
    assert worker.find_track(str(tmp_path / "missing"), "Adventure") is None


# --------------------------------------------------------------------------- #
# DM card
# --------------------------------------------------------------------------- #

def test_dm_card():
    deliver = _load("_deliver_wrapped_under_test", "scripts/deliver_wrapped.py")
    payload = {
        "year": 2026, "subject": {"id": 6959, "name": "Some Name"},
        "facts": {"loot": {"total": 182_910_000, "drops": 20040},
                  "rank": {"top_percent": 26.3},
                  "persona": {"title": "The Boss Hunter"}},
        "media": {"gif": {"url": "https://cdn/x.gif"}, "video": {"url": "https://cdn/x.mp4"}},
    }
    msg = deliver.build_message(payload, "https://www.droptracker.io")
    e = msg["embed"]
    assert e["title"] == "Some Name, your 2026 DropTracker Wrapped"
    assert "182.91M GP" in e["description"] and "Top 26.3%" in e["description"]
    assert e["image"] == {"url": "https://cdn/x.gif"}
    # Built from the id: a name with a space must not break the link.
    assert e["url"] == "https://www.droptracker.io/wrapped/2026/6959"
    assert [c["label"] for c in msg["components"]] == ["Open your Wrapped", "Watch the video"]

    bare = deliver.build_message({"year": 2026, "subject": {"id": 1}, "facts": {}}, "https://x")
    assert "image" not in bare["embed"] and len(bare["components"]) == 1


CLAN_PAYLOAD = {
    "year": 2026, "subject": {"id": 7, "name": "Realists"},
    "facts": {"loot": {"total": 113_117_993_396, "drops": 3_932_189},
              "clan": {"members_active": 184, "icon_url": "https://cdn/r.gif"},
              "rank": {"position": 8, "of": 191, "top_percent": 4.2},
              "persona": {"title": "The Event Clan"}},
    "media": {"video": {"url": "https://cdn/g7.mp4"}},
}


def test_clan_card_for_owner_and_channel():
    deliver = _load("_deliver_wrapped_under_test", "scripts/deliver_wrapped.py")
    owner = deliver.build_clan_message(CLAN_PAYLOAD, "https://www.droptracker.io", to_owner=True)
    post = deliver.build_clan_message(CLAN_PAYLOAD, "https://www.droptracker.io", to_owner=False)
    e = owner["embed"]
    assert e["title"] == "Realists: 2026 DropTracker Wrapped"
    assert "113.12B GP" in e["description"] and "by 184 members" in e["description"]
    assert "#8 of 191 clans" in e["description"] and "The Event Clan" in e["description"]
    assert e["url"] == "https://www.droptracker.io/wrapped/2026/groups/7"
    # The video URL is the message text, so Discord plays it inline.
    assert owner["content"] == post["content"] == "https://cdn/g7.mp4"
    assert [c["label"] for c in owner["components"]] == ["Open the Wrapped", "Edit the design"]
    assert owner["components"][1]["url"] == "https://www.droptracker.io/groups/7/wrapped"
    assert [c["label"] for c in post["components"]] == ["Open the Wrapped"]
    for m in (owner, post):
        assert "\u2014" not in m["embed"]["description"]   # site copy: no em dashes

    bare = deliver.build_clan_message({"year": 2026, "subject": {"id": 9}, "facts": {}},
                                      "https://x", to_owner=False)
    assert bare["content"] is None and "thumbnail" not in bare["embed"]


def test_media_pending_waits_only_for_unfinished_renders():
    deliver = _load("_deliver_wrapped_under_test", "scripts/deliver_wrapped.py")
    assert deliver.media_pending({"video": {"status": "queued"}})
    assert deliver.media_pending({"gif": {"status": "done"}, "video": {"status": "rendering"}})
    assert not deliver.media_pending({"gif": {"status": "done"}, "video": {"status": "failed"}})
    assert not deliver.media_pending({})                 # nothing was ever asked for


def test_send_subject_is_the_media_subject():
    deliver = _load("_deliver_wrapped_under_test", "scripts/deliver_wrapped.py")
    mk = lambda ref_type, ref_id: deliver.Send("dm", "1", "x", "k", {}, ref_type, ref_id)  # noqa: E731
    assert mk("wrapped", 6959).subject == 6959
    assert mk("wrapped_group", 7).subject == "g7"


def _real_recap_delivery(monkeypatch):
    """The real account-choice and config rules, over the unit suite's stubs."""
    return _plug(monkeypatch, "recap_delivery")


def test_players_follow_their_monthly_recap_settings(monkeypatch):
    _real_recap_delivery(monkeypatch)
    deliver = _load("_deliver_wrapped_under_test", "scripts/deliver_wrapped.py")
    users = {
        1: {"discord_id": "111", "accounts": {10: 500, 11: 900}},   # opted in, default: best
        2: {"discord_id": "222", "accounts": {20: 100, 21: 50}},    # opted in, all accounts
        3: {"discord_id": "333", "accounts": {30: 10**9}},          # monthly DMs off
        4: {"discord_id": "444", "accounts": {40: 1, 41: 2}},       # named one account
        5: {"discord_id": "555", "accounts": {50: 1}},              # no settings at all
    }
    prefs = {1: (True, None, ""), 2: (True, None, "all"), 3: (False, None, "all"),
             4: (True, None, "40")}
    got = deliver.choose_player_accounts(users, prefs)
    assert got == [(1, 11, "111"), (2, 20, "222"), (2, 21, "222"), (4, 40, "444")]


def test_clan_channel_is_the_monthly_recap_channel(monkeypatch):
    _real_recap_delivery(monkeypatch)
    deliver = _load("_deliver_wrapped_under_test", "scripts/deliver_wrapped.py")
    import types
    stub = types.SimpleNamespace(is_truthy=lambda v: str(v).strip().lower() in ("true", "1"))
    monkeypatch.setitem(sys.modules, "utils.group_config", stub)
    monkeypatch.setattr(sys.modules["utils"], "group_config", stub, raising=False)

    def cfg(d):
        return lambda key: d.get(key)

    on = {"recaps_enabled": "true"}
    assert deliver.clan_channel(cfg({**on, "channel_id_to_post_recaps": "123"})) == "123"
    assert deliver.clan_channel(cfg({**on, "lootboard_channel_id": "456"})) == "456"
    assert deliver.clan_channel(cfg({**on, "channel_id_to_post_recaps": "0",
                                     "lootboard_channel_id": "456"})) == "456"
    assert deliver.clan_channel(cfg({"recaps_enabled": "false",
                                     "channel_id_to_post_recaps": "123"})) is None
    assert deliver.clan_channel(cfg({**on})) is None


def test_clan_teaser_leads_with_its_moments_and_leaders():
    kinds = ["intro", "total_loot", "monthly", "mvps", "biggest_drops", "moments",
             "events", "event", "persona", "summary"]
    segs = wc.plan_segments(kinds, [6000] * len(kinds), teaser=True)
    assert [kinds[s.slide] for s in segs] == [
        "total_loot", "mvps", "biggest_drops", "moments", "persona"]


# --------------------------------------------------------------------------- #
# Clan stories: subject "g{group_id}"
# --------------------------------------------------------------------------- #
CLAN_VECTOR = "d21487f963fa3127c6391b8b64dd37fee0e4348021d75cac9b32e9c2037b11cd"   # web captureSignature("tok", "g7", 2026, 2e9)


def test_clan_signature_matches_the_web_and_differs_from_the_player():
    assert wm.capture_signature("tok", "g7", 2026, 2_000_000_000) == CLAN_VECTOR
    assert wm.capture_signature("tok", 7, 2026, 2_000_000_000) != CLAN_VECTOR


def test_clan_job_ids_round_trip_and_players_are_unchanged():
    assert wm.job_id(2026, "g7", "gif") == "2026:g7:gif"
    assert wm.parse_job_id("2026:g7:gif") == (2026, "g7", "gif")
    assert wm.parse_job_id("2026:6959:video") == (2026, 6959, "video")
    with pytest.raises(ValueError):
        wm.parse_job_id("2026:gx:gif")


def test_clan_capture_url_and_object_key():
    url = wm.capture_url("https://x.io", "tok", "g7", 2026, now=1_000)
    assert url.startswith("https://x.io/wrapped-image/groups/7/2026?exp=")
    key = wm.object_key(2026, "g7", "video")
    assert key.startswith("dt_img/wrapped/2026/g7/video-")
    assert wm.owns_object_key(key, 2026, "g7", "video")
    assert not wm.owns_object_key(key, 2026, 7, "video")


def test_clan_jobs_queue_and_claim(r):
    assert wm.enqueue(r, 2026, "g7", "gif", priority="hi") == "queued"
    job = wm.claim(r, ["gif"], "w1")
    assert job["subject"] == "g7" and job["player_id"] == "g7"
    assert wm.status(r, 2026, "g7")["gif"]["status"] == "rendering"


def test_worker_clan_track_is_downloaded_once_and_none_is_silence(tmp_path, monkeypatch):
    calls = []

    class Resp:
        def __init__(self): self._done = False
        def read(self, n=-1):
            if self._done:
                return b""
            self._done = True
            return b"audio"
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(worker.urllib.request, "urlopen", lambda req, timeout=0: calls.append(req) or Resp())
    job = {"track": "Harmony", "track_url": "https://cdn/dt_img/wrapped/music/harmony.m4a"}
    p1 = worker.fetch_track(job, str(tmp_path))
    p2 = worker.fetch_track(job, str(tmp_path))
    assert p1 == p2 and p1.endswith("harmony.m4a") and len(calls) == 1
    assert worker.fetch_track({"track": None, "track_url": None}, str(tmp_path)) is None


def test_lanes_cover_every_segment_once_and_balance_frames():
    counts = [135, 300, 90, 450, 210, 120, 260, 180]
    lanes = wc.split_lanes(counts, 4)
    assert sorted(i for lane in lanes for i in lane) == list(range(len(counts)))
    loads = [sum(counts[i] for i in lane) for lane in lanes]
    assert max(loads) - min(loads) <= max(counts)
    assert all(lane == sorted(lane) for lane in lanes)


def test_lanes_never_outnumber_segments_and_one_lane_is_serial():
    assert wc.split_lanes([10, 20], 8) == [[0], [1]] or wc.split_lanes([10, 20], 8) == [[1], [0]]
    assert wc.split_lanes([10, 20, 30], 1) == [[0, 1, 2]]
    assert wc.split_lanes([10], 0) == [[0]]
