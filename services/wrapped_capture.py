"""Turn a Wrapped story into a GIF or an MP4, frame by frame.

STANDALONE ON PURPOSE: this module imports nothing from the app, only the
standard library and ``websockets``. The video renderer runs on a machine that
is not the prod box (the owner's PC, which has the GPU), and
``scripts/wrapped_render_worker.py`` loads this file from beside itself, so
copying the two files is the whole install. Keep it that way: no ``db``, no
``utils``, no ``services`` imports.

How a frame is made
-------------------
The web capture page (web ``app/wrapped-image/[playerId]/[year]``) mounts the
story in capture mode, where nothing moves on its own. Every animation in it is
a pure function of one clock, so ``window.__wrappedSeek(slide, ms)`` puts the
story at an exact instant and a screenshot of it is that frame, however long
the screenshot took. Rendering is therefore deterministic and can run as slowly
as the machine needs: a 90 second story at 30 fps is 2,700 seeks and
screenshots, then one ffmpeg pass.

``window.__wrapped`` tells us the slides (``kinds``) and how long each plays
(``durations``, ms); ``window.__wrappedReady()`` is true once the slide's
images and character models have settled.

Two outputs
-----------
* ``video``: every slide, full length, MP4 (H.264 + AAC), with a soundtrack if
  one is given. Paced exactly like the story on the site.
* ``gif``: a short silent teaser, the headline slides only, each cut to its
  first few seconds (where the animation is), small and low frame rate so it
  fits a Discord message.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.request
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import websockets

# --------------------------------------------------------------------------- #
# What to render
# --------------------------------------------------------------------------- #

# The teaser's slides, in the order of preference; whichever of these a story
# has (up to TEASER_MAX_SLIDES) play in story order.
# Clan stories (services/wrapped_group) share total_loot, persona and summary;
# moments and mvps are theirs, and never appear in a player's story.
TEASER_KINDS = ("total_loot", "biggest_drop", "moments", "luck", "mvps", "persona",
                "spooned", "driest", "biggest_drops", "summary")
TEASER_MAX_SLIDES = 5
# Each teaser slide plays its whole reveal fast-forwarded into TEASER_PLAY_MS,
# then holds the finished frame for TEASER_HOLD_MS so it can be read. Cutting
# a slide short instead loses its payoff line, which lands last.
TEASER_PLAY_MS = 2200
TEASER_HOLD_MS = 1300
# A slide's last moments are its settled state.
SETTLED_BEFORE_END_MS = 300


@dataclass
class Spec:
    kind: str           # "video" | "gif"
    width: int          # CSS px of the 9:16 frame; height follows
    fps: int
    teaser: bool        # headline slides only, each cut short

    @property
    def height(self) -> int:
        # Even, for yuv420p.
        return int(round(self.width * 16 / 9 / 2)) * 2


SPECS = {
    "video": Spec("video", width=720, fps=30, teaser=False),
    "gif": Spec("gif", width=360, fps=12, teaser=True),
}


@dataclass
class Segment:
    slide: int
    start_ms: int       # story clock at the first frame
    end_ms: int         # story clock at the last played frame
    play_ms: int        # how long the played part lasts in the output
    hold_ms: int = 0    # then the end frame stays up this long

    @property
    def out_ms(self) -> int:
        return self.play_ms + self.hold_ms


def plan_segments(kinds: list[str], durations: list[int], teaser: bool) -> list[Segment]:
    """Which part of which slide plays, in order, and how fast."""
    if not teaser:
        return [Segment(i, 0, int(d), int(d)) for i, d in enumerate(durations)]
    wanted = [k for k in TEASER_KINDS if k in kinds][:TEASER_MAX_SLIDES]
    picks = [i for i, k in enumerate(kinds) if k in wanted]
    if not picks:  # a story with none of the headline slides
        picks = list(range(min(len(kinds), TEASER_MAX_SLIDES)))
    out = []
    for i in picks:
        end = max(0, int(durations[i]) - SETTLED_BEFORE_END_MS)
        out.append(Segment(i, 0, end, min(end, TEASER_PLAY_MS), TEASER_HOLD_MS))
    return out


def frame_times(seg: Segment, fps: int) -> list[int]:
    """Story-clock value (ms) of every output frame of a segment."""
    step = 1000.0 / fps
    played = max(1, int(round(seg.play_ms / step)))
    span = seg.end_ms - seg.start_ms
    times = [int(round(seg.start_ms + span * k / played)) for k in range(played)]
    held = int(round(seg.hold_ms / step))
    return times + [seg.end_ms] * held


def total_ms(segments: list[Segment]) -> int:
    return sum(s.out_ms for s in segments)


# --------------------------------------------------------------------------- #
# Browser
# --------------------------------------------------------------------------- #

_CHROME_CANDIDATES = (
    os.environ.get("CHROMIUM_BIN", ""),
    "/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome",
    "/opt/pw-browsers/chromium",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


def find_chrome(explicit: str | None = None) -> str:
    for path in (explicit, *_CHROME_CANDIDATES):
        if path and os.path.exists(path):
            return path
    raise RuntimeError("no Chrome/Chromium found; pass --chrome PATH")


def _launch(chrome: str, profile_dir: str, gpu: bool) -> subprocess.Popen:
    cmd = [chrome, "--headless=new", "--hide-scrollbars", "--no-first-run",
           "--no-default-browser-check", "--disable-extensions",
           "--force-color-profile=srgb", "--mute-audio",
           f"--user-data-dir={profile_dir}", "--remote-debugging-port=0",
           "about:blank"]
    if not gpu:
        # Software WebGL for the character models (see services/page_screenshot).
        cmd[1:1] = ["--disable-gpu", "--enable-unsafe-swiftshader"]
    if os.name != "nt":
        cmd[1:1] = ["--no-sandbox", "--disable-dev-shm-usage"]
    env = {**os.environ}
    if os.name != "nt":
        env["HOME"] = profile_dir
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env=env)


def _ws_url(profile_dir: str, proc: subprocess.Popen, timeout: float = 30) -> str:
    path = os.path.join(profile_dir, "DevToolsActivePort")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"browser exited early (code {proc.returncode})")
        try:
            with open(path, encoding="utf-8") as fh:
                port = int(fh.readline().strip())
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=5) as r:
                return json.load(r)["webSocketDebuggerUrl"]
        except (OSError, ValueError):
            time.sleep(0.1)
    raise RuntimeError("browser DevTools port not ready in time")


class _CDP:
    def __init__(self, ws):
        self.ws = ws
        self._id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._reader = asyncio.create_task(self._read())

    async def _read(self):
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                fut = self._pending.pop(msg.get("id"), None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
        except Exception:
            pass

    async def send(self, method, params=None, sid=None, timeout=30.0):
        self._id += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[self._id] = fut
        cmd = {"id": self._id, "method": method, "params": params or {}}
        if sid:
            cmd["sessionId"] = sid
        await self.ws.send(json.dumps(cmd))
        msg = await asyncio.wait_for(fut, timeout)
        if "error" in msg:
            raise RuntimeError(f"CDP {method}: {msg['error']}")
        return msg.get("result", {})

    async def js(self, expr, sid, await_promise=False, timeout=30.0):
        res = await self.send("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": await_promise,
        }, sid, timeout)
        if res.get("exceptionDetails"):
            raise RuntimeError(f"page error: {res['exceptionDetails'].get('text')}")
        return (res.get("result") or {}).get("value")

    def close(self):
        self._reader.cancel()


# Two animation frames after a seek: React commits, then the browser paints.
_PAINTED = "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))"


@dataclass
class Capture:
    frames_dir: str
    frames: int = 0
    kinds: list = field(default_factory=list)
    durations: list = field(default_factory=list)
    segments: list = field(default_factory=list)
    ext: str = "png"


def split_lanes(counts: list[int], lanes: int) -> list[list[int]]:
    """Segment indexes per browser lane, balanced by frame count (largest
    segment to the least loaded lane), each lane in story order. Every
    segment's frames go to fixed file numbers, so which lane draws a segment
    changes nothing in the output."""
    lanes = max(1, min(lanes, len(counts)))
    load = [0] * lanes
    out: list[list[int]] = [[] for _ in range(lanes)]
    for i in sorted(range(len(counts)), key=lambda i: -counts[i]):
        lane = min(range(lanes), key=lambda k: load[k])
        out[lane].append(i)
        load[lane] += counts[i]
    return [sorted(x) for x in out if x]


@asynccontextmanager
async def _story_page(url: str, spec: Spec, chrome: str, gpu: bool, ready_timeout: float):
    """One headless browser on the capture page, ready to seek:
    ``(cdp, session id, window.__wrapped)``."""
    profile = tempfile.mkdtemp(prefix="wrapped-chrome-")
    proc = _launch(chrome, profile, gpu)
    try:
        ws_url = await asyncio.to_thread(_ws_url, profile, proc)
        async with websockets.connect(ws_url, max_size=None, open_timeout=15) as ws:
            cdp = _CDP(ws)
            try:
                target = await cdp.send("Target.createTarget", {"url": "about:blank"})
                sid = (await cdp.send("Target.attachToTarget",
                                      {"targetId": target["targetId"], "flatten": True}))["sessionId"]
                await cdp.send("Page.enable", sid=sid)
                await cdp.send("Emulation.setDeviceMetricsOverride", {
                    "width": spec.width, "height": spec.height,
                    "deviceScaleFactor": 1, "mobile": False}, sid)
                await cdp.send("Page.navigate", {"url": url}, sid)

                info = None
                deadline = time.monotonic() + ready_timeout
                while time.monotonic() < deadline:
                    raw = await cdp.js("window.__wrapped ? JSON.stringify(window.__wrapped) : null", sid)
                    if raw:
                        info = json.loads(raw)
                        break
                    await asyncio.sleep(0.25)
                if not info:
                    raise RuntimeError("capture page never became ready (bad link, or no story)")
                await cdp.js("document.fonts.ready.then(() => true)", sid, await_promise=True)
                yield cdp, sid, info
            finally:
                cdp.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(profile, ignore_errors=True)


async def _draw_segments(cdp, sid, work: list[tuple[Segment, int]], fps: int, frames_dir: str,
                         ext: str, shot_params: dict, ready_timeout: float, tick) -> None:
    """Seek and screenshot each ``(segment, its first frame number)``."""
    for seg, n in work:
        first = True
        last_t = None
        for t in frame_times(seg, fps):
            path = os.path.join(frames_dir, f"frame_{n:06d}.{ext}")
            if t == last_t:
                # A held frame: the same instant, so the same picture. Never the
                # first frame of a segment, so the source is this lane's own.
                shutil.copyfile(os.path.join(frames_dir, f"frame_{n - 1:06d}.{ext}"), path)
                n += 1
                tick()
                continue
            last_t = t
            await cdp.js(f"window.__wrappedSeek({seg.slide}, {t})", sid)
            await cdp.js(_PAINTED, sid, await_promise=True)
            if first:
                # A new slide mounts its images and models: wait once.
                settle = time.monotonic() + ready_timeout
                while time.monotonic() < settle:
                    if await cdp.js("window.__wrappedReady()", sid):
                        break
                    await asyncio.sleep(0.2)
                await cdp.js(_PAINTED, sid, await_promise=True)
                first = False
            shot = await cdp.send("Page.captureScreenshot", shot_params, sid, 60)
            with open(path, "wb") as fh:
                fh.write(base64.b64decode(shot["data"]))
            n += 1
            tick()


async def capture_frames(url: str, spec: Spec, frames_dir: str, *, chrome: str | None = None,
                         gpu: bool = False, ready_timeout: float = 30.0,
                         progress=None, lanes: int = 1) -> Capture:
    """Screenshot every frame of the story at ``url`` into ``frames_dir``
    (frame_000000.png/jpg ...). ``url`` must not carry ``w``; it is added.

    ``lanes`` browsers draw the story's slides side by side, each into its
    slides' own frame numbers. A frame is a pure function of (slide, instant),
    so the frames are the same however many lanes draw them; only the time
    changes. One lane is the original serial capture."""
    chrome = find_chrome(chrome)
    sep = "&" if "?" in url else "?"
    url = f"{url}{sep}w={spec.width}"
    # JPEG for video frames (x264 re-encodes anyway, and it is ~4x faster to
    # write); PNG for the GIF, whose palette step wants exact colours.
    ext = "jpg" if spec.kind == "video" else "png"
    shot_params = {"format": "jpeg", "quality": 92} if ext == "jpg" else {"format": "png"}

    async with _story_page(url, spec, chrome, gpu, ready_timeout) as (cdp, sid, info):
        kinds, durations = info["kinds"], info["durations"]
        segments = plan_segments(kinds, durations, spec.teaser)
        cap = Capture(frames_dir, kinds=kinds, durations=durations, segments=segments, ext=ext)
        counts = [len(frame_times(s, spec.fps)) for s in segments]
        starts = [sum(counts[:i]) for i in range(len(counts))]
        total = sum(counts)
        groups = [[(segments[i], starts[i]) for i in g] for g in split_lanes(counts, lanes)]
        done = 0

        def tick():
            nonlocal done
            done += 1
            if progress and (done % 50 == 0 or done == total):
                progress(done, total)

        async def lane(work):
            async with _story_page(url, spec, chrome, gpu, ready_timeout) as (c2, s2, info2):
                if info2.get("kinds") != kinds or info2.get("durations") != durations:
                    raise RuntimeError("capture lanes loaded different stories")
                await _draw_segments(c2, s2, work, spec.fps, frames_dir, ext, shot_params,
                                     ready_timeout, tick)

        # A failing lane cancels the others (TaskGroup), so no browser outlives
        # the job; the worker reports the first error, as it did with one lane.
        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(_draw_segments(cdp, sid, groups[0], spec.fps, frames_dir, ext,
                                              shot_params, ready_timeout, tick))
                for work in groups[1:]:
                    tg.create_task(lane(work))
        except ExceptionGroup as eg:
            raise eg.exceptions[0] from None
        cap.frames = total
        return cap


# --------------------------------------------------------------------------- #
# Encoding
# --------------------------------------------------------------------------- #

def ffmpeg_command(cap: Capture, spec: Spec, out_path: str, *, music: str | None = None,
                   encoder: str = "libx264", ffmpeg: str = "ffmpeg") -> list[str]:
    pattern = os.path.join(cap.frames_dir, f"frame_%06d.{cap.ext}")
    seconds = cap.frames / spec.fps
    if spec.kind == "gif":
        return [ffmpeg, "-y", "-loglevel", "error", "-framerate", str(spec.fps), "-i", pattern,
                "-vf", ("split[a][b];[a]palettegen=max_colors=128:stats_mode=diff[p];"
                        "[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle"),
                "-loop", "0", out_path]
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-framerate", str(spec.fps), "-i", pattern]
    if music:
        # Loop a short track at a matched loudness (tracks differ by ~10 dB);
        # fade in, and out over the last two seconds.
        fade_at = max(0.0, seconds - 2.0)
        cmd += ["-stream_loop", "-1", "-i", music,
                "-af", f"loudnorm=I=-18:TP=-1.5:LRA=11,afade=t=in:d=1,afade=t=out:st={fade_at:.2f}:d=2",
                "-ar", "44100",
                "-c:a", "aac", "-b:a", "160k", "-shortest"]
    if encoder == "h264_nvenc":
        cmd += ["-c:v", "h264_nvenc", "-preset", "p6", "-cq", "21"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "21"]
    cmd += ["-pix_fmt", "yuv420p", "-t", f"{seconds:.3f}", "-movflags", "+faststart", out_path]
    return cmd


def encode(cap: Capture, spec: Spec, out_path: str, **kw) -> str:
    subprocess.run(ffmpeg_command(cap, spec, out_path, **kw), check=True)
    return out_path


async def render(url: str, kind: str, out_path: str, *, music: str | None = None,
                 chrome: str | None = None, gpu: bool = False, encoder: str = "libx264",
                 ffmpeg: str = "ffmpeg", width: int | None = None, progress=None,
                 lanes: int = 1) -> dict:
    """Capture and encode one story. Returns what was made. ``lanes``: how
    many browsers capture side by side (see capture_frames)."""
    base = SPECS[kind]
    spec = Spec(base.kind, width or base.width, base.fps, base.teaser)
    frames_dir = tempfile.mkdtemp(prefix=f"wrapped-{kind}-")
    try:
        started = time.monotonic()
        cap = await capture_frames(url, spec, frames_dir, chrome=chrome, gpu=gpu,
                                   progress=progress, lanes=lanes)
        captured = time.monotonic() - started
        await asyncio.to_thread(encode, cap, spec, out_path, music=music if kind == "video" else None,
                                encoder=encoder, ffmpeg=ffmpeg)
        return {
            "path": out_path, "bytes": os.path.getsize(out_path), "frames": cap.frames,
            "seconds": round(cap.frames / spec.fps, 2), "width": spec.width,
            "height": spec.height, "capture_s": round(captured, 1),
            "total_s": round(time.monotonic() - started, 1),
            "slides": [cap.kinds[s.slide] for s in cap.segments],
        }
    finally:
        shutil.rmtree(frames_dir, ignore_errors=True)
