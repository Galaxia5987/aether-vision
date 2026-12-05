"""Record training images from the RealSense, with a live preview in the browser.

    uv run --extra realsense training/capture.py --session lab_day1
    uv run --extra realsense training/capture.py --session lab_day1 --manual   # snap only
    uv run training/capture.py --session test --mock          # no camera

Open http://<host>:5804 for the preview. Ctrl+C stops. It runs headless, so it also works
over SSH on the robot's coprocessor.

Two ways to save frames, usable together:

- Snap: the Capture button, Space in the browser, or Space / Enter in the terminal saves
  the current frame, whatever the filters say (a blurry snap is flagged, not dropped).
- Auto: while recording, a frame is saved at most every ``--every`` seconds, and only if it
  is sharp (variance of the Laplacian >= ``--min-sharpness``) and differs from the last
  saved frame (mean absolute difference of an 80x60 gray thumbnail >= ``--min-change``).
  ``--manual`` starts with auto recording off.

Keys (browser): Space snap, R auto on/off, Z undo the last save, F fullscreen, M sound.
Keys (terminal): Space / Enter snap, r auto on/off, u undo, q quit.

Use the exposure the robot uses (``--exposure-us``): a model trained on auto-exposed
frames can struggle with a short fixed exposure. Move the camera and the objects:
distances, angles, lighting, partly hidden objects, motion blur. Also record frames
with no object in them (field, bumpers, people); they teach the model what to ignore.
One session per place / lighting / day keeps the train/val split honest.
"""

from __future__ import annotations

import argparse
import contextlib
import re
import select
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path

import cv2
import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse

from aether_vision.camera import Mock, RealSense, Source
from aether_vision.config import CameraConfig

DEFAULT_OUT = Path(__file__).resolve().parent / "data" / "images"
RECENT = 12  # thumbnails shown, and saves that can be undone

PAGE = """<!doctype html>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Capture</title>
<style>
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; }
  body { font-family: system-ui, sans-serif; background: #0d0d0d; color: #eee;
         display: flex; flex-direction: column; overflow: hidden; }
  header { display: flex; align-items: center; gap: 10px; padding: 8px 12px;
           background: #181818; border-bottom: 1px solid #2a2a2a; flex-wrap: wrap; }
  button { font-size: 15px; padding: 8px 14px; border: 1px solid #444; border-radius: 6px;
           background: #262626; color: #eee; cursor: pointer; }
  button:hover { background: #333; }
  button kbd { opacity: .6; font-size: 12px; margin-left: 4px; }
  #snap { background: #1d6ef0; border-color: #1d6ef0; font-weight: 600; font-size: 17px;
          padding: 8px 22px; }
  #snap:hover { background: #3a82f5; }
  #auto.on { background: #b3261e; border-color: #b3261e; }
  #badge { font-weight: 700; padding: 4px 10px; border-radius: 4px; background: #333; }
  #badge.rec { background: #b3261e; animation: blink 1.2s infinite; }
  @keyframes blink { 50% { opacity: .55; } }
  .spacer { flex: 1; }
  #counts { display: flex; gap: 18px; align-items: baseline; }
  .count { text-align: right; line-height: 1.05; }
  .count b { font-size: 30px; font-variant-numeric: tabular-nums; display: block; }
  .count span { font-size: 11px; color: #999; text-transform: uppercase; letter-spacing: .05em; }
  #run b.bump { color: #6f6; transition: none; }
  #run b { transition: color .6s; }
  main { flex: 1; min-height: 0; position: relative; display: flex;
         align-items: center; justify-content: center; background: #000; }
  main img { max-width: 100%; max-height: 100%; width: 100%; height: 100%; object-fit: contain; }
  #flash { position: absolute; inset: 0; background: #fff; opacity: 0; pointer-events: none; }
  #flash.on { opacity: .45; transition: none; }
  #flash { transition: opacity .35s; }
  #toast { position: absolute; top: 12px; left: 50%; transform: translateX(-50%);
           background: #000c; padding: 6px 14px; border-radius: 6px; font-family: monospace;
           opacity: 0; transition: opacity .4s; pointer-events: none; }
  #toast.on { opacity: 1; transition: none; }
  #progress { height: 4px; background: #222; }
  #progress div { height: 100%; width: 0; background: #1d6ef0; transition: width .3s; }
  footer { display: flex; gap: 16px; align-items: center; padding: 6px 12px;
           background: #181818; border-top: 1px solid #2a2a2a; font-size: 13px; }
  .meter { width: 150px; }
  .meter .bar { height: 6px; background: #2a2a2a; border-radius: 3px; position: relative;
                margin-top: 3px; overflow: hidden; }
  .meter .bar div { height: 100%; background: #5c5; }
  .meter .bar div.low { background: #d84; }
  .meter .bar i { position: absolute; top: 0; bottom: 0; width: 2px; background: #fff8; }
  #reason { font-family: monospace; color: #fb0; min-width: 90px; }
  #info { font-family: monospace; color: #999; }
  #recent { display: flex; gap: 4px; margin-left: auto; overflow: hidden; }
  #recent img { height: 48px; border: 1px solid #333; border-radius: 3px; }
  #recent img:first-child { border-color: #6f6; }
  .help { color: #777; font-size: 12px; }
</style>
<header>
  <span id="badge">…</span>
  <button id="snap" onclick="snap()">Capture<kbd>Space</kbd></button>
  <button id="auto" onclick="post('/toggle')">Auto<kbd>R</kbd></button>
  <button onclick="undo()">Undo last<kbd>Z</kbd></button>
  <button onclick="fullscreen()">Fullscreen<kbd>F</kbd></button>
  <button id="sound" onclick="toggleSound()">Sound off<kbd>M</kbd></button>
  <span class="spacer"></span>
  <div id="counts">
    <div class="count" id="run"><b>0</b><span>this run</span></div>
    <div class="count" id="sess"><b>0</b><span id="sessname">session</span></div>
    <div class="count" id="all"><b>0</b><span>all sessions</span></div>
  </div>
</header>
<div id="progress"><div></div></div>
<main>
  <img src="/stream" alt="preview">
  <div id="flash"></div>
  <div id="toast"></div>
</main>
<footer>
  <div class="meter">sharpness <span id="sharpv"></span>
    <div class="bar"><div id="sharpb"></div><i id="sharpt"></i></div></div>
  <div class="meter">change <span id="changev"></span>
    <div class="bar"><div id="changeb"></div><i id="changet"></i></div></div>
  <span id="reason"></span>
  <span id="info"></span>
  <div id="recent"></div>
</footer>
<script>
const $ = (id) => document.getElementById(id);
let lastSaved = null, sound = false, audio = null, toastTimer = 0, recentKey = '';

async function post(url) {
  try { return await (await fetch(url, { method: 'POST' })).json(); } catch (e) { return {}; }
}
async function snap() { flash(); await post('/snap'); poll(); }
async function undo() {
  const r = await post('/undo');
  toast(r.removed ? 'removed ' + r.removed : 'nothing to undo'); poll();
}
function fullscreen() {
  if (document.fullscreenElement) document.exitFullscreen();
  else document.documentElement.requestFullscreen();
}
function toggleSound() {
  sound = !sound;
  $('sound').firstChild.textContent = sound ? 'Sound on' : 'Sound off';
}
function click() {
  if (!sound) return;
  audio = audio || new AudioContext();
  const o = audio.createOscillator(), g = audio.createGain();
  o.frequency.value = 1400; g.gain.setValueAtTime(0.2, audio.currentTime);
  g.gain.exponentialRampToValueAtTime(0.001, audio.currentTime + 0.08);
  o.connect(g).connect(audio.destination); o.start(); o.stop(audio.currentTime + 0.08);
}
function flash() {
  const f = $('flash'); f.classList.add('on'); requestAnimationFrame(() =>
    requestAnimationFrame(() => f.classList.remove('on')));
}
function toast(text) {
  const t = $('toast'); t.textContent = text; t.classList.add('on');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove('on'), 1200);
}
function meter(name, value, threshold, scale) {
  $(name + 'v').textContent = value >= 999 ? '—' : value.toFixed(name === 'sharp' ? 0 : 1);
  const bar = $(name + 'b');
  bar.style.width = Math.min(100, (value / scale) * 100) + '%';
  bar.className = value < threshold ? 'low' : '';
  $(name + 't').style.left = Math.min(100, (threshold / scale) * 100) + '%';
}

async function poll() {
  let s;
  try { s = await (await fetch('/status')).json(); }
  catch (e) { $('badge').textContent = 'offline'; return; }
  $('badge').textContent = s.recording ? '● AUTO REC' : 'manual';
  $('badge').className = s.recording ? 'rec' : '';
  $('auto').className = s.recording ? 'on' : '';
  $('auto').firstChild.textContent = s.recording ? 'Auto: on' : 'Auto: off';
  if (lastSaved !== null && s.saved > lastSaved) {
    if (!document.querySelector('#flash.on')) flash();
    click();
    const b = $('run').querySelector('b'); b.classList.add('bump');
    setTimeout(() => b.classList.remove('bump'), 50);
    toast('saved ' + (s.recent[0] || '') + (s.last_flag ? '  (' + s.last_flag + ')' : ''));
  }
  lastSaved = s.saved;
  $('run').querySelector('b').textContent = s.saved + (s.target ? ' / ' + s.target : '');
  $('sess').querySelector('b').textContent = s.session_total;
  $('sessname').textContent = s.session;
  $('all').querySelector('b').textContent = s.all_total;
  const pct = s.target ? Math.min(100, (100 * s.saved) / s.target) : 0;
  $('progress').firstElementChild.style.width = pct + '%';
  meter('sharp', s.sharpness, s.min_sharpness, s.min_sharpness * 4);
  meter('change', s.change, s.min_change, s.min_change * 4);
  $('reason').textContent = s.reason;
  const t = s.last_save_ago;
  const ago = t == null ? '—' : t < 60 ? t.toFixed(0) + 's' : (t / 60).toFixed(0) + 'm';
  $('info').textContent = `${s.fps.toFixed(0)} fps  ${s.width}x${s.height}  last save ${ago} ago`;
  const key = s.recent.join(',');
  if (key !== recentKey) {
    recentKey = key;
    $('recent').innerHTML = s.recent.map((n) =>
      `<img src="/image/${encodeURIComponent(n)}" title="${n}" loading="lazy">`).join('');
  }
  document.title = `${s.recording ? '● ' : ''}${s.saved} · Capture`;
}
document.onkeydown = (e) => {
  if (e.repeat && e.code !== 'Space') return;
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const k = e.key.toLowerCase();
  if (e.code === 'Space' || k === 'enter') { e.preventDefault(); snap(); }
  else if (k === 'r') post('/toggle').then(poll);
  else if (k === 'z' || k === 'backspace') { e.preventDefault(); undo(); }
  else if (k === 'f') fullscreen();
  else if (k === 'm') toggleSound();
};
setInterval(poll, 250); poll();
</script>
"""


def next_index(folder: Path, session: str) -> int:
    pattern = re.compile(rf"^{re.escape(session)}_(\d+)\.jpg$")
    numbers = [int(m.group(1)) for p in folder.glob("*.jpg") if (m := pattern.match(p.name))]
    return max(numbers, default=-1) + 1


class Recorder:
    def __init__(self, source: Source, args: argparse.Namespace) -> None:
        self._source = source
        self._args = args
        self.root = Path(args.out)
        self.out = self.root / args.session
        self.out.mkdir(parents=True, exist_ok=True)
        self._index = next_index(self.out, args.session)
        self.session_total = len(list(self.out.glob("*.jpg")))
        self.all_total = sum(1 for _ in self.root.rglob("*.jpg"))
        self.recording = not args.paused
        self.saved = 0  # this run, net of undos
        self.snapped = 0
        self.auto = 0
        self.undone = 0
        self.sharpness = 0.0
        self.change = 0.0
        self.reason = ""
        self.last_flag = ""
        self.fps = 0.0
        self.size = (args.width, args.height)
        self.last_save_at: float | None = None
        self.recent: deque[Path] = deque(maxlen=RECENT)
        self.done = threading.Event()
        self._lock = threading.Lock()
        self._snaps = 0
        self._last_thumb: np.ndarray | None = None
        self._preview: bytes = b""
        self._preview_id = 0
        self._new_preview = threading.Condition()

    # --- controls, called from the web server and the terminal --------------------------------

    def snap(self) -> None:
        with self._lock:
            self._snaps += 1

    def toggle(self) -> bool:
        self.recording = not self.recording
        return self.recording

    def undo(self) -> str | None:
        with self._lock:
            if not self.recent:
                return None
            path = self.recent.popleft()
            path.unlink(missing_ok=True)
            self.saved -= 1
            self.undone += 1
            self.session_total -= 1
            self.all_total -= 1
            if path.name == f"{self._args.session}_{self._index - 1:05d}.jpg":
                self._index -= 1
            self._last_thumb = None  # the next auto save need not differ from a deleted frame
            return path.name

    # --- capture loop ------------------------------------------------------------------------

    def _save(self, color: np.ndarray, thumb: np.ndarray, flag: str) -> None:
        with self._lock:
            name = self.out / f"{self._args.session}_{self._index:05d}.jpg"
            cv2.imwrite(str(name), color, [cv2.IMWRITE_JPEG_QUALITY, 95])
            self._index += 1
            self.saved += 1
            self.session_total += 1
            self.all_total += 1
            self.recent.appendleft(name)
            self._last_thumb = thumb
            self.last_save_at = time.monotonic()
            self.last_flag = flag

    def run(self, stop: threading.Event) -> None:
        next_save = 0.0
        frames = 0
        tick, tick_frames = time.monotonic(), 0
        try:
            while not stop.is_set():
                color = self._source.read().color
                frames += 1
                tick_frames += 1
                now = time.monotonic()
                if now - tick >= 1.0:
                    self.fps, tick, tick_frames = tick_frames / (now - tick), now, 0
                self.size = (color.shape[1], color.shape[0])
                gray = cv2.cvtColor(color, cv2.COLOR_BGR2GRAY)
                self.sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
                thumb = cv2.resize(gray, (80, 60), interpolation=cv2.INTER_AREA).astype(np.float32)
                last = self._last_thumb
                self.change = float("inf") if last is None else float(np.abs(thumb - last).mean())
                if self.sharpness < self._args.min_sharpness:
                    self.reason = "blurry"
                elif self.change < self._args.min_change:
                    self.reason = "no change"
                else:
                    self.reason = ""

                with self._lock:
                    snapping = self._snaps > 0
                    self._snaps = max(0, self._snaps - 1)
                if snapping:
                    self._save(color, thumb, "blurry" if self.reason == "blurry" else "")
                    self.snapped += 1
                    self.reason = "snapped"
                elif self.recording and not self.reason and now >= next_save:
                    self._save(color, thumb, "")
                    self.auto += 1
                    next_save = now + self._args.every
                    self.reason = "saved"
                if self._args.max_images and self.saved >= self._args.max_images:
                    print(f"\nreached --max-images {self._args.max_images}")
                    break

                if frames % 2 == 0:
                    self._publish(color)
                if frames % 3 == 0:
                    self._print_status()
        finally:
            self.done.set()

    def _print_status(self) -> None:
        mode = "REC " if self.recording else "snap"
        print(
            f"\r[{mode}] saved {self.saved:4d} (session {self.session_total:5d})  "
            f"sharp {self.sharpness:6.0f}  change {min(self.change, 999):5.1f}  "
            f"{self.fps:4.1f} fps  {self.reason:10s}",
            end="",
            flush=True,
        )

    def _publish(self, color: np.ndarray) -> None:
        jpeg = cv2.imencode(".jpg", color, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes()
        with self._new_preview:
            self._preview, self._preview_id = jpeg, self._preview_id + 1
            self._new_preview.notify_all()

    def stream(self) -> Iterator[bytes]:
        seen = -1
        while not self.done.is_set():
            with self._new_preview:
                if self._preview_id == seen:
                    self._new_preview.wait(timeout=1.0)
                if self._preview_id == seen:
                    continue
                jpeg, seen = self._preview, self._preview_id
            yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"

    def status(self) -> dict[str, object]:
        ago = None if self.last_save_at is None else time.monotonic() - self.last_save_at
        return {
            "session": self.out.name,
            "recording": self.recording,
            "saved": self.saved,
            "snapped": self.snapped,
            "auto": self.auto,
            "session_total": self.session_total,
            "all_total": self.all_total,
            "target": self._args.max_images,
            "sharpness": self.sharpness,
            "change": min(self.change, 999.0),
            "min_sharpness": self._args.min_sharpness,
            "min_change": self._args.min_change,
            "reason": self.reason,
            "last_flag": self.last_flag,
            "last_save_ago": ago,
            "fps": self.fps,
            "width": self.size[0],
            "height": self.size[1],
            "recent": [p.name for p in self.recent],
        }


def make_app(recorder: Recorder) -> FastAPI:
    app = FastAPI()

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return PAGE

    @app.get("/stream")
    def stream() -> StreamingResponse:
        return StreamingResponse(
            recorder.stream(), media_type="multipart/x-mixed-replace; boundary=frame"
        )

    @app.get("/status")
    def status() -> dict[str, object]:
        return recorder.status()

    @app.get("/image/{name}")
    def image(name: str) -> FileResponse:
        path = (recorder.out / name).resolve()
        if path.parent != recorder.out.resolve() or not path.is_file():
            raise HTTPException(404, "no such image")
        return FileResponse(path)

    @app.post("/snap")
    def snap() -> dict[str, bool]:
        recorder.snap()
        return {"ok": True}

    @app.post("/toggle")
    def toggle() -> dict[str, bool]:
        return {"recording": recorder.toggle()}

    @app.post("/undo")
    def undo() -> dict[str, str | None]:
        return {"removed": recorder.undo()}

    return app


@contextlib.contextmanager
def cbreak() -> Iterator[bool]:
    """Deliver terminal keys one by one (Ctrl+C still interrupts); restore on exit."""
    if not sys.stdin.isatty():
        yield False
        return
    try:
        import termios
        import tty
    except ImportError:  # Windows
        yield False
        return
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    try:
        yield True
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def watch_keys(recorder: Recorder, stop: threading.Event, quit_: Callable[[], None]) -> None:
    """Terminal controls: Space/Enter snap, r auto on/off, u undo, q quit."""
    while not stop.is_set() and not recorder.done.is_set():
        if not select.select([sys.stdin], [], [], 0.2)[0]:
            continue
        key = sys.stdin.read(1).lower()
        if key in (" ", "\n", "\r"):
            recorder.snap()
        elif key == "r":
            recorder.toggle()
        elif key == "u":
            removed = recorder.undo()
            print(f"\nundo: {removed or 'nothing to undo'}")
        elif key == "q":
            quit_()
            return


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--session", default=time.strftime("s%Y%m%d_%H%M%S"))
    parser.add_argument(
        "--out", default=str(DEFAULT_OUT), help="images root (default: %(default)s)"
    )
    parser.add_argument("--every", type=float, default=0.4, help="min seconds between auto saves")
    parser.add_argument("--min-sharpness", type=float, default=60.0)
    parser.add_argument("--min-change", type=float, default=6.0)
    parser.add_argument(
        "--max-images", type=int, default=0, help="stop after this many; 0 = no limit"
    )
    parser.add_argument(
        "--manual",
        "--paused",
        dest="paused",
        action="store_true",
        help="start with auto recording off; save frames with Capture / Space",
    )
    camera = parser.add_argument_group("camera")
    camera.add_argument("--mock", action="store_true", help="simulated camera, for testing")
    camera.add_argument("--serial", default="")
    camera.add_argument("--width", type=int, default=640)
    camera.add_argument("--height", type=int, default=480)
    camera.add_argument("--fps", type=int, default=30)
    camera.add_argument("--exposure-us", type=float, default=None, help="default: auto exposure")
    web = parser.add_argument_group("preview")
    web.add_argument("--host", default="0.0.0.0")
    web.add_argument("--port", type=int, default=5804)
    web.add_argument("--no-preview", action="store_true", help="no web server; terminal only")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    config = CameraConfig(
        kind="mock" if args.mock else "realsense",
        serial=args.serial,
        width=args.width,
        height=args.height,
        fps=args.fps,
        exposure_us=args.exposure_us,
    )
    source: Source = Mock(config) if args.mock else RealSense(config)
    recorder = Recorder(source, args)
    stop = threading.Event()
    server: uvicorn.Server | None = None

    def quit_() -> None:
        stop.set()
        if server is not None:
            server.should_exit = True

    def start_keys(terminal: bool) -> threading.Thread | None:
        if not terminal:
            return None
        print("keys: Space/Enter snap, r auto on/off, u undo, q quit")
        thread = threading.Thread(
            target=watch_keys, args=(recorder, stop, quit_), name="keys", daemon=True
        )
        thread.start()
        return thread

    print(f"saving to {recorder.out} ({recorder.session_total} images already there)")
    try:
        with cbreak() as terminal:
            if args.no_preview:
                keys = start_keys(terminal)
                recorder.run(stop)
            else:
                server = uvicorn.Server(
                    uvicorn.Config(
                        make_app(recorder),
                        host=args.host,
                        port=args.port,
                        log_level="warning",
                        timeout_graceful_shutdown=1,
                    )
                )

                def record() -> None:
                    recorder.run(stop)
                    quit_()

                thread = threading.Thread(target=record, name="capture", daemon=True)
                thread.start()
                print(f"preview: http://localhost:{args.port}  (Ctrl+C to stop)")
                keys = start_keys(terminal)
                server.run()
                stop.set()
                thread.join(5.0)
            stop.set()
            if keys is not None:
                keys.join(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        source.close()
        print(
            f"\nsaved {recorder.saved} images ({recorder.snapped} snapped, {recorder.auto} auto"
            f"{f', {recorder.undone} undone' if recorder.undone else ''}) to {recorder.out}; "
            f"{recorder.session_total} in the session"
        )


if __name__ == "__main__":
    main()
