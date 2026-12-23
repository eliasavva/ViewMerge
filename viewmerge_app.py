#!/usr/bin/env python3
"""
viewmerge_app.py - ViewMerge as a native Windows desktop app.

A real window (customtkinter), not a browser tab. It:
  - runs the shot receiver in the background, so the Pi can still upload to
    it (set "pc_url" in the Pi's config.json to http://<this-pc-ip>:<port>);
  - shows every run as a card with the animated flip-book GIF plus the 4
    source photos, and saves everything at FULL resolution (raw bytes, no
    re-encoding - verified byte-identical);
  - keeps ONE library folder with every run (received OR synced) as its own
    subfolder of photos + <run>_flipbook.gif - default Pictures/ViewMerge,
    changeable with the "Folder" button; deleting a run from that folder
    (Finder/Explorer) removes it from the app for good;
  - can fetch the Pi's whole library on demand ("Sync from Pi").

Run it:            python viewmerge_app.py
Package (Windows): py -m PyInstaller --onefile --noconsole --name ViewMerge ^
                      --collect-all customtkinter --icon viewmerge.ico viewmerge_app.py
Package (macOS):   bash build_mac.sh    (must be run on a Mac)
Package (Linux):   bash build_linux.sh  (must be run on a Linux machine)
"""

# Lazy annotations: the "X | None" syntax used below needs Python 3.10+
# when evaluated eagerly; this keeps the app runnable on Python 3.9
# (the macOS build script may pick a 3.9 interpreter).
from __future__ import annotations

import argparse
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

def _ensure_deps() -> None:
    """Make *source* runs self-sufficient: if pillow/customtkinter are
    missing, create a private 'venv' next to this file, install them into
    it, and use it from then on. Packaged builds (.exe/.app) bundle
    everything and skip this entirely."""
    if getattr(sys, "frozen", False):
        return
    try:
        import PIL                 # noqa: F401
        import customtkinter       # noqa: F401
        return                     # everything is here - nothing to do
    except ImportError:
        pass

    import glob
    import venv as venvmod

    venv = Path(__file__).resolve().parent / "venv"
    # numpy: view alignment; imageio-ffmpeg: the MP4 next to every GIF
    deps = ["pillow", "customtkinter", "numpy", "imageio-ffmpeg"]
    print("First run: installing " + " + ".join(deps) + " into a local "
          "'venv' folder (one time only)...")
    py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not py.exists():
        try:
            venvmod.create(venv)
        except Exception as exc:
            sys.exit(f"Could not create a Python environment ({exc}). "
                     f"Manual fix:  pip install {' '.join(deps)}")
        if subprocess.call([str(py), "-m", "pip", "install", "--quiet",
                            *deps]) != 0:
            sys.exit(f"Dependency install failed (see above). Manual fix:  "
                     f"pip install {' '.join(deps)}")

    cands = ([venv / "Lib" / "site-packages"] if os.name == "nt" else
             [Path(p) for p in
              glob.glob(str(venv / "lib" / "python*" / "site-packages"))])
    site = next((c for c in cands if c.is_dir()), None)
    if site is None:
        sys.exit("Dependency setup failed: the venv has no site-packages.")
    sys.path.insert(0, str(site))

    try:
        import PIL                 # noqa: F401
        import customtkinter       # noqa: F401
    except ImportError:
        sys.exit("Dependencies were installed but still cannot be loaded. "
                 "On macOS this usually means your Python lacks Tk support - "
                 "install the full Python from python.org/downloads/macos "
                 "and try again.")


_ensure_deps()          # source runs only: auto-installs missing dependencies

try:
    import customtkinter as ctk
except ImportError as _exc:
    sys.exit("customtkinter could not be loaded: " + repr(_exc) +
             "\nIf that mentions 'tkinter' or '_tkinter', your Python lacks "
             "Tk support - on macOS: brew install python-tk (or reinstall "
             "Python from python.org/downloads/macos), then rebuild.")

from tkinter import filedialog, messagebox
from PIL import Image

import discovery   # LAN auto-pairing (announcements + subnet-scan fallback)

# The PC can build the flipbook itself ("pc_builds_media" on the Pi): same
# code the Pi runs, so the GIF/MP4 come out byte-for-byte identical.
import config as vmconfig
from viewmerge import build_gif

ALLOWED = {".jpg", ".jpeg", ".png", ".gif", ".mp4"}
PREVIEW_W = 280          # width of the animated GIF preview (display only)
THUMB = 82               # size of a source-photo thumbnail
POLL_MS = 2500           # how often the gallery checks for new/changed runs
AUTOSYNC_MS = 10000      # how often to check the Pi for new runs (with --pi)


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def app_dir() -> Path:
    """Folder that belongs to this program.

    Windows/Linux: next to the executable. macOS: a packaged .app is a
    bundle that must not be written into, so when running from inside one
    we keep settings + received runs in ~/Library/Application Support
    instead (the standard macOS place for app data).
    """
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if sys.platform == "darwin" and any(p.endswith(".app")
                                            for p in exe_dir.parts):
            support = (Path.home() / "Library" / "Application Support"
                       / "ViewMerge")
            support.mkdir(parents=True, exist_ok=True)
            return support
        return exe_dir
    return Path(__file__).resolve().parent


def setup_logging() -> None:
    """Windowed builds have no console (stdout=None); log to a file instead."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log = open(app_dir() / "viewmerge.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
    except OSError:
        pass


_IP_CACHE: str | None = None


def local_ip() -> str:
    global _IP_CACHE
    if _IP_CACHE is None:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            _IP_CACHE = s.getsockname()[0]
            s.close()
        except OSError:
            _IP_CACHE = "127.0.0.1"
    return _IP_CACHE


def open_full(path: Path) -> None:
    """Open a file in the OS default viewer at full resolution."""
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])        # macOS
        return
    try:
        os.startfile(str(path))                      # Windows
    except (OSError, AttributeError):
        webbrowser.open(Path(path).resolve().as_uri())


# --------------------------------------------------------------------------
# settings (remembered between launches) + the library folder
# --------------------------------------------------------------------------
def default_library_dir() -> Path:
    """Where runs land if the user has never picked a folder."""
    return Path.home() / "Pictures" / "ViewMerge"


def load_settings() -> dict:
    try:
        with open(app_dir() / "viewmerge_app.json", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data: dict) -> None:
    try:
        with open(app_dir() / "viewmerge_app.json", "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
    except OSError as exc:
        print(f"WARNING: could not save settings: {exc}")





# --------------------------------------------------------------------------
# background receiver (the Pi uploads here) - stores raw bytes, full res
# --------------------------------------------------------------------------
class Receiver(BaseHTTPRequestHandler):
    inbox: Path = Path("received")
    # set by the App to a callable(run_name): fired after "_meta.json" -
    # the Pi sends it LAST, so its arrival means the run is complete and
    # the flipbook can be built (see MediaBuilder).
    on_complete = None

    def _safe(self, run: str, name: str):
        if not run or not name or ".." in (run, name) or "/" in run or "\\" in run or "/" in name or "\\" in name:
            return None
        p = self.inbox / run / name
        try:
            p.resolve().relative_to(self.inbox.resolve())
        except ValueError:
            return None
        return p

    def _send(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/files/"):
            run, _, name = self.path[len("/files/"):].partition("/")
            p = self._safe(run, name)
            if p is not None and p.is_file():
                import mimetypes
                ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
                self._send(200, p.read_bytes(), ctype)
            else:
                self._send(404, b"not found")
        else:
            self._send(404, b"not found")

    def do_POST(self):
        if not self.path.startswith("/files/"):
            self._send(404, b"not found")
            return
        run, _, name = self.path[len("/files/"):].partition("/")
        p = self._safe(run, name)
        # "_meta.json" (the run's GIF settings, sent last by the Pi) is the
        # one accepted name outside ALLOWED - it is small JSON, not media.
        if p is None or (Path(name).suffix.lower() not in ALLOWED
                         and name != "_meta.json"):
            self._send(400, b"bad name")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        p.parent.mkdir(parents=True, exist_ok=True)
        remaining = length
        with open(p, "wb") as fh:                 # raw bytes -> full resolution
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                fh.write(chunk)
                remaining -= len(chunk)
        self._send(201, b"ok")
        if name == "_meta.json" and Receiver.on_complete is not None:
            try:
                Receiver.on_complete(run)         # run complete: build it
            except Exception:
                pass                              # never break the upload

    def log_message(self, fmt, *args):
        pass


def start_server(inbox: Path, port: int):
    Receiver.inbox = inbox
    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), Receiver)
    except OSError as exc:
        print(f"WARNING: receiver not started on port {port}: {exc}")
        return None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def fetch_pi_runs(pi_url: str) -> set | bool:
    """Which runs exist on the Pi right now. False if unreachable."""
    try:
        with urllib.request.urlopen(pi_url.rstrip("/") + "/api/runs", timeout=8) as r:
            import json
            data = json.loads(r.read())
        return {item["run"] for item in data
                if isinstance(item, dict) and "run" in item}
    except Exception:
        return False


def fetch_pi_config(pi_url: str):
    """The Pi's current settings. dict on success, error string on failure."""
    try:
        with urllib.request.urlopen(pi_url.rstrip("/") + "/api/config", timeout=8) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return f"the Pi refused: HTTP {exc.code} {exc.reason}"
    except Exception as exc:
        return f"could not reach the Pi: {exc}"


def post_pi_config(pi_url: str, updates: dict):
    """Send changed settings to the Pi's config.json. Returns the Pi's JSON
    reply (ok / changed / restart_required / config), or an error string."""
    req = urllib.request.Request(
        pi_url.rstrip("/") + "/api/config",
        data=json.dumps(updates).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read())
            if isinstance(body, dict) and body.get("error"):
                return f"the Pi refused: {body['error']}"
        except Exception:
            pass
        return f"the Pi refused: HTTP {exc.code} {exc.reason}"
    except Exception as exc:
        return f"could not reach the Pi: {exc}"


def sync_from_pi(pi_url: str, inbox: Path, skip=frozenset()) -> int:
    """Download every run the Pi has that this PC is missing. Returns count.
    Runs in `skip` (deleted from the PC on purpose) are never fetched.
    Runs are fetched a few at a time (the Pi's server handles that fine) -
    a first sync of a whole library would otherwise crawl file by file.
    Workers are daemon threads: quitting the app never waits for them."""
    with urllib.request.urlopen(pi_url.rstrip("/") + "/api/runs", timeout=10) as r:
        import json
        manifest = json.loads(r.read())
    todo = [run for run in manifest if run["run"] not in skip]

    total = 0
    total_lock = threading.Lock()
    errors: list = []

    def fetch_run(run) -> None:
        nonlocal total
        try:
            for fname in run.get("files", []):
                # re-check per file: the run may be tombstoned (deleted from
                # the PC) while this sync is already in progress
                if run["run"] in skip:
                    break
                dest = inbox / run["run"] / fname
                if dest.exists():
                    continue
                with urllib.request.urlopen(
                        f"{pi_url.rstrip('/')}/files/{run['run']}/{fname}", timeout=60) as r:
                    data = r.read()
                if run["run"] in skip:
                    break               # tombstoned while this file was downloading
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                with total_lock:
                    total += 1
        except Exception as exc:
            errors.append(exc)

    if todo:
        q: "queue.Queue" = queue.Queue()
        for run in todo:
            q.put(run)

        def worker():
            while True:
                try:
                    run = q.get_nowait()
                except queue.Empty:
                    return
                fetch_run(run)

        threads = [threading.Thread(target=worker, daemon=True)
                   for _ in range(min(4, len(todo)))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    if errors:
        raise errors[0]
    return total


# --------------------------------------------------------------------------
# flipbook building (when the PC, not the Pi, does the encoding)
# --------------------------------------------------------------------------
class MediaBuilder:
    """Builds <run>_flipbook.gif + .mp4 for runs that arrived photo-only.

    With the Pi's "pc_builds_media" on, the Pi sends the photos plus
    "_meta.json" (the GIF settings at capture time, sent last - its arrival
    is the run-complete signal). This turns those photos into a flipbook
    with the SAME build_gif() code the Pi runs - alignment, ping-pong
    order, MP4, all identical - on a background thread, so the UI never
    blocks and the Pi stays fast.

    Builds are staged in a "_building/" subfolder and moved into the run
    folder with os.replace, so the gallery only ever sees complete files.
    Failed builds are silent (logged to viewmerge.log); the run stays
    photo-only and the next scan() retries it."""

    PHOTO_SUFFIXES = {".jpg", ".jpeg", ".png"}   # flipbook input images

    def __init__(self, inbox: Path, get_pi_url):
        self.inbox = Path(inbox)
        self._get_pi_url = get_pi_url     # callable -> current Pi URL or None
        self.on_done = None               # optional callable(run_name)
        self._lock = threading.Lock()
        self._pending: set[str] = set()
        self._building: set[str] = set()
        self._wakeup = threading.Event()
        threading.Thread(target=self._loop, name="mediabuilder",
                         daemon=True).start()

    # -- enqueue ------------------------------------------------------------
    def notify(self, run_name: str) -> None:
        """A run's _meta.json just arrived: every file is here, build it."""
        with self._lock:
            self._pending.add(run_name)
        self._wakeup.set()

    def scan(self) -> None:
        """Enqueue every library run that has photos but no flipbook yet:
        covers Pi-synced photo-only runs, manual delivery.py resends and
        runs that arrived while the app was closed."""
        try:
            entries = sorted(self.inbox.iterdir())
        except OSError:
            return
        for d in entries:
            try:
                if not d.is_dir() or d.name in self._building:
                    continue
                if len(self._photos(d)) < 2 or self._gif_of(d) is not None:
                    continue
                with self._lock:
                    self._pending.add(d.name)
            except OSError:
                continue
        self._wakeup.set()

    # -- file helpers ---------------------------------------------------------
    def _gif_of(self, run_dir: Path) -> Path | None:
        return next((p for p in (run_dir / f"{run_dir.name}_flipbook.gif",
                                 run_dir / "flipbook.gif") if p.exists()), None)

    def _photos(self, run_dir: Path) -> list[Path]:
        try:
            files = sorted(f for f in run_dir.iterdir()
                           if f.is_file() and f.suffix.lower() in self.PHOTO_SUFFIXES)
        except OSError:
            return []
        return files

    # -- worker ---------------------------------------------------------------
    def _loop(self) -> None:
        while True:
            self._wakeup.wait()
            self._wakeup.clear()
            with self._lock:
                due, self._pending = self._pending, set()
            for run in sorted(due):
                self._build(run)

    def _settings(self, run_dir: Path) -> dict:
        """GIF settings for this run: the Pi's _meta.json when present (the
        settings in effect AT CAPTURE TIME), else the Pi's live config,
        else the app's defaults - always filtered to known keys."""
        cfg = dict(vmconfig.DEFAULTS)
        meta = None
        try:
            meta = json.loads((run_dir / "_meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
        if not isinstance(meta, dict):
            url = self._get_pi_url()
            live = fetch_pi_config(url) if url else None
            if isinstance(live, dict):
                meta = live               # older Pi without _meta.json
        if isinstance(meta, dict):
            cfg.update({k: v for k, v in meta.items() if k in vmconfig.DEFAULTS})
        return cfg

    def _build(self, run_name: str) -> None:
        """Build one run's flipbook. Every error is swallowed on purpose:
        the thread must never die, and a failed run simply stays photo-only
        until a later scan() retries it."""
        import traceback
        run_dir = self.inbox / run_name
        with self._lock:
            self._building.add(run_name)
        try:
            if not run_dir.is_dir() or self._gif_of(run_dir) is not None:
                return                    # deleted meanwhile, or already built
            photos = self._photos(run_dir)
            if len(photos) < 2:
                return
            cfg = self._settings(run_dir)
            staging = run_dir / "_building"
            staging.mkdir(exist_ok=True)
            gif = staging / f"{run_name}_flipbook.gif"
            build_gif(photos, gif, cfg)   # writes the .mp4 next to the .gif
            mp4 = gif.with_suffix(".mp4")
            os.replace(gif, run_dir / f"{run_name}_flipbook.gif")
            if mp4.exists():
                os.replace(mp4, run_dir / f"{run_name}_flipbook.mp4")
            if self.on_done is not None:
                try:
                    self.on_done(run_name)
                except Exception:
                    pass
        except Exception:
            print(f"WARNING: flipbook build failed for {run_name}:\n"
                  f"{traceback.format_exc()}", file=sys.stderr)
        finally:
            shutil.rmtree(run_dir / "_building", ignore_errors=True)
            with self._lock:
                self._building.discard(run_name)


# --------------------------------------------------------------------------
# widgets
# --------------------------------------------------------------------------
# decoded preview frames, keyed by (path, width): (mtime, frames, durations).
# 4K GIFs are decoded once and reused - never on the UI thread.
_FRAME_CACHE: dict = {}
_FRAME_CACHE_MAX = 64

# Every image decode (GIF frames + photo thumbs) goes through a small pool
# of shared daemon workers instead of one thread per widget - with a full
# library that was hundreds of threads fighting over the GIL at startup.
# Daemons never hold up app exit, and the queue bounds the thread count.
_DECODE_QUEUE: "queue.Queue | None" = None
_DECODE_LOCK = threading.Lock()
_DECODE_WORKERS = 4


def decode_submit(fn, *args) -> None:
    """Run fn(*args) on a shared decode worker (queued if all are busy)."""
    global _DECODE_QUEUE
    with _DECODE_LOCK:
        if _DECODE_QUEUE is None:
            _DECODE_QUEUE = queue.Queue()
            for i in range(_DECODE_WORKERS):
                threading.Thread(target=_decode_worker, daemon=True,
                                 name=f"vm-decode-{i}").start()
    _DECODE_QUEUE.put((fn, args))


def _decode_worker() -> None:
    while True:
        fn, args = _DECODE_QUEUE.get()
        try:
            fn(*args)
        except Exception:
            pass  # a failed decode just leaves the placeholder


class GifPreview(ctk.CTkLabel):
    """A CTkLabel that plays an animated GIF, resized for the card.

    Frames are decoded in a background thread (4K GIFs are expensive) and
    cached per file, so the UI never blocks and nothing is decoded twice."""

    def __init__(self, master, path: Path, width: int = PREVIEW_W):
        super().__init__(master, text="", width=width, height=120)
        self.path = path
        self._width = width
        self._frames: list = []
        self._durations: list[int] = []
        self._photo: list | None = None
        self._idx = 0
        self._after = None
        self._stopped = False
        # The scrollable viewport this card lives in. Only cards actually on
        # screen animate - with a full library, dozens of off-screen GIFs
        # redrawing every frame drown the UI thread and starve everything
        # else (decodes, sync, scrolling). Off-screen cards keep a light
        # heartbeat and start animating the moment they scroll into view.
        self._viewport = None
        w = self
        while w is not None:
            if isinstance(w, ctk.CTkScrollableFrame):
                self._viewport = getattr(w, "_parent_canvas", None)
                break
            w = getattr(w, "master", None)

        key = (str(path), width)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = None
        cached = _FRAME_CACHE.get(key)
        if cached and cached[0] == mtime:
            self._frames, self._durations = cached[1], cached[2]
            self._tick()
        else:
            self.configure(text="(loading...)")
            decode_submit(self._load, key, mtime)

    def _load(self, key, mtime):
        frames: list = []
        durations: list[int] = []
        im = None
        try:
            im = Image.open(self.path)
            while True:
                frame = im.convert("RGBA")
                if frame.width > self._width:
                    h = max(1, round(frame.height * self._width / frame.width))
                    frame = frame.resize((self._width, h), Image.BILINEAR)
                frames.append(frame)
                durations.append(int(im.info.get("duration", 120)))
                im.seek(im.tell() + 1)
        except EOFError:
            pass  # normal end of an animated GIF - keep the frames we loaded
        except (OSError, ValueError):
            frames = []  # genuinely unreadable file
        finally:
            if im is not None:
                im.close()  # release the file handle (Windows locks open files)
        if frames:
            _FRAME_CACHE[key] = (mtime, frames, durations)
            while len(_FRAME_CACHE) > _FRAME_CACHE_MAX:
                _FRAME_CACHE.pop(next(iter(_FRAME_CACHE)))
        try:
            self.after(0, lambda: self._apply(frames, durations))
        except Exception:
            pass  # widget already destroyed

    def _apply(self, frames, durations):
        if self._stopped:
            return
        self._frames = frames
        self._durations = durations
        self._tick()

    def _visible(self) -> bool:
        """Is this widget actually on screen (mapped AND inside the viewport)?"""
        if self._viewport is None:
            return True
        try:
            if not self.winfo_ismapped():
                return False
            top = self.winfo_rooty()
            ctop = self._viewport.winfo_rooty()
            return (top < ctop + self._viewport.winfo_height()
                    and top + self.winfo_height() > ctop)
        except Exception:
            return True        # window minimized etc.: behave as before

    def _tick(self):
        if self._stopped:
            return
        if not self._frames:
            self.configure(text="(no gif)", width=self._width, height=120)
            return
        if not self._visible():
            self._after = self.after(400, self._tick)   # off-screen: just wait
            return
        if self._photo is None:
            self._photo = [ctk.CTkImage(light_image=f, dark_image=f, size=f.size)
                           for f in self._frames]
        self.configure(image=self._photo[self._idx], text="")
        delay = max(20, self._durations[self._idx])
        self._idx = (self._idx + 1) % len(self._frames)
        self._after = self.after(delay, self._tick)

    def stop(self):
        self._stopped = True
        if self._after is not None:
            self.after_cancel(self._after)
            self._after = None


class PhotoThumb(ctk.CTkLabel):
    """Small thumbnail of one source photo; click opens the full-res file.

    Decoded in a background thread (4K JPEGs are expensive) so the UI never
    blocks; the thumbnail pops in a moment later."""

    def __init__(self, master, path: Path, size: int = THUMB):
        super().__init__(master, text="?", width=size, height=size)
        self.path = path
        self.bind("<Button-1>", lambda e: open_full(path))
        decode_submit(self._load, path, size)

    def _load(self, path: Path, size: int):
        try:
            with Image.open(path) as im:
                im.draft("RGB", (size * 2, size * 2))   # fast JPEG downscale decode
                im.thumbnail((size, size), Image.LANCZOS)
                thumb = im.convert("RGB")
        except (OSError, ValueError):
            return
        try:
            self.after(0, lambda: self._show(thumb))
        except Exception:
            pass  # widget already destroyed

    def _show(self, im):
        try:
            self.configure(image=ctk.CTkImage(light_image=im, dark_image=im,
                                              size=im.size), text="")
        except Exception:
            pass  # widget already destroyed


class RunCard(ctk.CTkFrame):
    def __init__(self, master, run_name: str, gif: Path | None, photos: list[Path],
                 on_delete=None, on_pi: bool = False, mp4: Path | None = None):
        super().__init__(master, corner_radius=12, fg_color="#1c1f2b")
        self.run_name = run_name
        self.photos = list(photos)     # lets refresh() spot a still-growing run
        self._on_delete = on_delete
        self._gif: GifPreview | None = None
        self._mp4_btn = None               # "Open MP4" button, once it exists
        self._count_lbl = None             # "N photo(s)" label (anchor for the button)
        self._bottom = None
        self._on_pi: bool | None = None
        self._pi_btns: list = []
        self._pc_btn = None

        if gif is not None:
            self._gif = GifPreview(self, gif)
            self._gif.grid(row=0, column=0, rowspan=3, padx=12, pady=12, sticky="n")
            self._gif.bind("<Button-1>", lambda e: open_full(gif))

        ctk.CTkLabel(self, text=run_name, font=ctk.CTkFont(size=14, weight="bold"),
                     anchor="w").grid(row=0, column=1, sticky="w", padx=(0, 12), pady=(12, 2))

        # delete buttons: "PC" always; the Pi ones only when the run IS on the Pi
        if on_delete is not None:
            btns = ctk.CTkFrame(self, fg_color="transparent")
            btns.grid(row=0, column=2, sticky="ne", padx=(0, 12), pady=(10, 0))
            self._pc_btn = ctk.CTkButton(btns, text="Delete from PC", width=104,
                                         fg_color="#7a2e2e", hover_color="#994040",
                                         command=lambda: on_delete("pc", run_name))
            self._pc_btn.pack(side="left")
            self.set_on_pi(on_pi)

        # columnspan=2: the photo row must also use the space under the
        # delete buttons - with the GIF preview taking column 0, column 1
        # alone is too narrow for 4 thumbnails and the last one gets cut off
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.grid(row=1, column=1, columnspan=2, sticky="w", padx=(0, 12))
        for p in photos:
            PhotoThumb(row, p).pack(side="left", padx=(0, 6))

        bottom = ctk.CTkFrame(self, fg_color="transparent")
        bottom.grid(row=2, column=1, columnspan=2, sticky="w",
                    padx=(0, 12), pady=(2, 12))
        self._bottom = bottom
        if mp4 is not None:
            self._mp4_btn = ctk.CTkButton(bottom, text="Open MP4", width=86,
                                          command=lambda: open_full(mp4))
            self._mp4_btn.pack(side="left", padx=(0, 10))
        self._count_lbl = ctk.CTkLabel(
            bottom, text=f"{len(photos)} photo(s)"
            + ("  -  click any image to open it full size" if photos else ""),
            text_color="#8a90a6", font=ctk.CTkFont(size=11),
            anchor="w")
        self._count_lbl.pack(side="left")
        self.grid_columnconfigure(1, weight=1)

    def update_media(self, gif: Path | None, mp4: Path | None) -> None:
        """The flipbook appeared after the card was built (MediaBuilder
        created it from the run's photos): add the preview and the Open
        MP4 button IN PLACE - the card itself is never rebuilt."""
        if gif is not None and self._gif is None:
            self._gif = GifPreview(self, gif)
            self._gif.grid(row=0, column=0, rowspan=3, padx=12, pady=12, sticky="n")
            self._gif.bind("<Button-1>", lambda e: open_full(gif))
        if mp4 is not None and self._mp4_btn is None:
            self._mp4_btn = ctk.CTkButton(self._bottom, text="Open MP4", width=86,
                                          command=lambda: open_full(mp4))
            self._mp4_btn.pack(side="left", before=self._count_lbl, padx=(0, 10))

    def set_on_pi(self, on_pi: bool) -> None:
        """Show/hide the Pi delete buttons in place - the card is never rebuilt."""
        if on_pi == self._on_pi:
            return
        self._on_pi = on_pi
        for b in self._pi_btns:
            b.destroy()
        self._pi_btns = []
        if on_pi and self._pc_btn is not None:
            btns = self._pc_btn.master
            b1 = ctk.CTkButton(btns, text="Delete from Pi", width=104,
                               fg_color="#7a2e2e", hover_color="#994040",
                               command=lambda: self._on_delete("pi", self.run_name))
            b1.pack(side="left", before=self._pc_btn, padx=(0, 6))
            b2 = ctk.CTkButton(btns, text="Delete from both", width=116,
                               fg_color="#5c2626", hover_color="#7a3434",
                               command=lambda: self._on_delete("both", self.run_name))
            b2.pack(side="left", before=self._pc_btn, padx=(0, 6))
            self._pi_btns = [b1, b2]

    def stop(self):
        if self._gif is not None:
            self._gif.stop()


# --------------------------------------------------------------------------
# dialogs
# --------------------------------------------------------------------------
class PiDialog(ctk.CTkToplevel):
    """Connect (or disconnect) the Pi library server.

    Type the address manually, or press Auto-detect: it listens for the
    Pi's LAN announcement and, on networks that block broadcasts, falls
    back to scanning the local subnet for the Pi's port."""

    def __init__(self, master, current_url: str | None):
        super().__init__(master)
        self.result = None            # None = cancelled, "" = disconnect
        self.title("Pi connection")
        self.geometry("480x240")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        ctk.CTkLabel(self, text="Pi library server address",
                     font=ctk.CTkFont(size=14, weight="bold")).pack(pady=(18, 8))
        self.entry = ctk.CTkEntry(self, width=360,
                                  placeholder_text="http://192.168.1.42:8091")
        if current_url:
            self.entry.insert(0, current_url)
        self.entry.pack()
        self.hint = ctk.CTkLabel(self, text="", text_color="#8a90a6",
                                 font=ctk.CTkFont(size=11), wraplength=440)
        self.hint.pack(pady=(8, 2))

        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(pady=(12, 14))
        self.detect_btn = ctk.CTkButton(btns, text="Auto-detect", width=110,
                                        command=self._detect)
        self.detect_btn.pack(side="left", padx=(0, 8))
        ctk.CTkButton(btns, text="Disconnect", width=100, fg_color="#7a2e2e",
                      hover_color="#994040",
                      command=self._disconnect).pack(side="left", padx=(0, 8))
        ctk.CTkButton(btns, text="OK", width=80,
                      command=self._ok).pack(side="left")
        self.protocol("WM_DELETE_WINDOW", self._cancel)

    def _set_hint(self, text: str) -> None:
        try:
            self.hint.configure(text=text)
        except Exception:
            pass                      # dialog already closed

    def _scan_port(self) -> int:
        """Port to scan: the one in the entry, if it has one, else the default."""
        tail = self.entry.get().rsplit(":", 1)[-1].split("/")[0]
        return int(tail) if tail.isdigit() else 8091

    def _detect(self) -> None:
        port = self._scan_port()
        self.detect_btn.configure(state="disabled")
        self._set_hint("Listening for the Pi's announcement...")

        def work():
            # 1) the app's discovery thread hears announcements continuously -
            #    give it a few seconds if nothing was seen yet
            url = self.master._pi_last_seen
            if not url:
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    url = self.master._pi_last_seen
                    if url:
                        break
                    time.sleep(0.2)
            # 2) nothing heard -> broadcasts are probably blocked: subnet scan
            if not url:
                self.after(0, lambda: self._set_hint(
                    "No announcement heard - scanning the local network "
                    "(takes a few seconds)..."))
                url = discovery.find_pi(port=port)
            if url:
                self.after(0, lambda: self._found(url))
            else:
                self.after(0, self._not_found)
            self.after(0, lambda: self.detect_btn.configure(state="normal"))

        threading.Thread(target=work, daemon=True).start()

    def _found(self, url: str) -> None:
        self.entry.delete(0, "end")
        self.entry.insert(0, url)
        self._set_hint(f"Found the Pi at {url} - press OK to connect.")

    def _not_found(self) -> None:
        self._set_hint("No Pi found automatically. Type its address instead, "
                       "e.g. http://192.168.1.42:8091")

    def _ok(self) -> None:
        url = self.entry.get().strip()
        if url and not url.startswith(("http://", "https://")):
            url = "http://" + url
        self.result = url
        self.destroy()

    def _disconnect(self) -> None:
        self.result = ""
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.destroy()


def _decode_touchpad_delta(raw) -> int:
    """Decode Tk 9's packed touchpad delta.

    Tk 9 stuffs the vertical and horizontal movement of one gesture into
    a single int: the low 16 bits are the vertical delta, the high 16
    bits the horizontal one - both signed. Returns the vertical part."""
    raw = int(raw) & 0xFFFFFFFF
    dy = raw & 0xFFFF
    return dy - 0x10000 if dy >= 0x8000 else dy


class TouchpadScrollFix:
    """Make two-finger trackpad scrolling work in CTkScrollableFrames.

    Tk 9 (on macOS and Windows) delivers trackpad gestures as a new
    <TouchpadScroll> event instead of <MouseWheel>, and customtkinter
    6.0 only listens for the latter - so the gallery ignores trackpad
    scrolling while dragging the scrollbar still works (known upstream
    bug). This routes those events to the scrollable frame under the
    pointer. Tk 8 doesn't even know the event name (binding it raises a
    TclError), so the binding is only added on Tk >= 9 - there, <Mouse-
    Wheel> keeps working for regular mice, this just adds trackpads."""

    MAX_UNITS_PER_EVENT = 20        # sanity clamp: never a giant jump

    def __init__(self, root):
        self.root = root
        self._frames = []           # CTkScrollableFrames to scroll
        try:
            tk9 = float(root.tk.call("info", "patchlevel")) >= 9.0
        except Exception:
            tk9 = False
        if tk9:                     # Tk 8 rejects the unknown event name
            root.bind_all("<TouchpadScroll>", self._on_scroll, add="+")

    def register(self, frame) -> None:
        if frame not in self._frames:
            self._frames.append(frame)

    def _frame_under(self, widget):
        """The scrollable frame the pointer is over, or None."""
        w = widget
        while w is not None:                       # inside the content
            if isinstance(w, ctk.CTkScrollableFrame):
                return w
            try:
                w = w.master
            except Exception:
                return None
        for f in self._frames:                     # canvas background
            try:
                if widget is f._parent_canvas or widget is f._parent_frame:
                    return f
            except Exception:
                continue
        return None

    def _on_scroll(self, event):
        widget = getattr(event, "widget", None)
        if isinstance(widget, str):
            try:
                widget = self.root.nametowidget(widget)
            except Exception:
                return
        frame = self._frame_under(widget) if widget is not None else None
        if frame is None:
            return
        dy = _decode_touchpad_delta(event.delta)
        if dy:
            dy = max(-self.MAX_UNITS_PER_EVENT, min(self.MAX_UNITS_PER_EVENT, dy))
            frame._parent_canvas.yview_scroll(-dy, "units")
        return "break"


class PiConfigDialog(ctk.CTkToplevel):
    """View and edit the Pi's config.json from the PC.

    Every value is validated here and again on the Pi; saving writes
    config.json there and the camera daemon picks changes up on its next
    shot - no restart, no keyboard/monitor at the Pi. A few settings
    (server port, shots folder, GPIO pins) only apply after the Pi's
    server/daemon restarts; the dialog says so when it matters."""

    FIELDS = [
        # (section, key, label, kind, entry placeholder hint)
        ("GIF output", "duration", "Frame duration (s)", "float", "smaller = faster"),
        ("GIF output", "order", "Frame order", "choice", None),
        ("GIF output", "loop", "Loop count", "int", "0 = loop forever"),
        ("GIF output", "gif_width", "GIF width (px)", "nullable_int", "empty = camera native"),
        ("GIF output", "max_gif_width", "Max GIF width (px)", "nullable_int", "empty = no cap"),
        ("GIF output", "align_views", "Align views", "bool", "shift each camera so the subject lines up"),
        ("GIF output", "align_max_shift", "Alignment tolerance", "float", "max shift as a fraction of width (0.3)"),
        ("GIF output", "align_crop", "Crop to overlap", "bool", "cut off the bars alignment would leave"),
        ("GIF output", "mp4", "Also write MP4", "bool", "H.264 next to the GIF; needs imageio-ffmpeg wherever the flipbook is built"),
        ("Capture", "capture_size", "Capture size", "size", "empty = sensor native, e.g. 1920x1080"),
        ("Capture", "capture_warmup", "CSI warm-up (s)", "float", "AF + exposure settle time"),
        ("Capture", "usb_warmup_frames", "USB warm-up (frames)", "int", "frames discarded"),
        ("Capture", "focus_distance", "Focus distance (m)", "nullable_float", "empty = autofocus, e.g. 1.7"),
        ("Capture", "shutter_speed", "Shutter speed (1/N s)", "nullable_int", "empty = auto, e.g. 100 = 1/100 s"),
        ("Capture", "aperture", "Aperture (f-number)", "nullable_float", "empty = lens default; B0388 lenses have a fixed aperture"),
        ("Capture", "iso", "ISO", "iso", "'auto' or a number, e.g. 1000"),
        ("Capture", "keep_camera_warm", "Keep camera warm", "bool",
         "on = button captures straight away; off = re-open camera every shot (slower, safer focus)"),
        ("Storage & sync", "shots_dir", "Shots folder", "str", "folder on the Pi"),
        ("Storage & sync", "keep_runs", "Keep newest runs", "int", "0 = keep everything"),
        ("Storage & sync", "pc_url", "PC receiver URL", "url", "empty = runs stay on the Pi"),
        ("Storage & sync", "pc_builds_media", "PC builds the flipbook", "bool",
         "on = the Pi sends just the photos and this app builds the GIF/MP4; off = the Pi builds them"),
        ("Storage & sync", "serve_port", "Library server port", "int", "0 = server off"),
        ("Pi access", "allow_remote_delete", "Let the app delete runs", "bool", None),
        ("Pi access", "allow_remote_config", "Let the app edit these settings", "bool", None),
        ("Pi access", "button_pin", "Shutter button pin", "int", "GPIO (BCM) number"),
        ("Pi access", "led_pin", "Activity LED pin", "nullable_int", "empty = no LED"),
    ]

    # client-side mirrors of the Pi's validation ranges
    RANGES = {
        "duration": (0.02, 60), "capture_warmup": (0, 30),
        "gif_width": (16, 7680), "max_gif_width": (16, 7680),
        "loop": (0, 999999), "usb_warmup_frames": (0, 600),
        "keep_runs": (0, 10 ** 9), "serve_port": (0, 65535),
        "button_pin": (0, 40), "led_pin": (0, 40),
        "align_max_shift": (0, 1),
        "focus_distance": (0.1, 1000), "shutter_speed": (1, 8000),
        "aperture": (1.0, 64),
    }

    def __init__(self, master, pi_url: str):
        super().__init__(master)
        self.pi_url = pi_url
        self.title("Pi settings")
        self.geometry("620x700")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()
        self._widgets: dict = {}
        self._busy = False

        ctk.CTkLabel(self, text="Pi settings  (config.json on the Pi)",
                     font=ctk.CTkFont(size=15, weight="bold")).pack(pady=(14, 2))
        self.hint = ctk.CTkLabel(self, text="Loading the Pi's current settings...",
                                 text_color="#8a90a6", font=ctk.CTkFont(size=11),
                                 wraplength=580)
        self.hint.pack(pady=(0, 4))

        self.body = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.body.pack(fill="both", expand=True, padx=16)
        fix = getattr(self.master, "_touchpad", None)   # share the app's fix
        if fix is not None:
            fix.register(self.body)

        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(pady=(8, 12))
        self.save_btn = ctk.CTkButton(btns, text="Save", width=100,
                                      command=self._save)
        self.save_btn.pack(side="left", padx=(0, 8))
        ctk.CTkButton(btns, text="Reload", width=90,
                      command=self._reload).pack(side="left", padx=(0, 8))
        ctk.CTkButton(btns, text="Close", width=90,
                      command=self.destroy).pack(side="left")
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self._load()

    # --- loading / building the fields ---
    def _load(self) -> None:
        def work():
            cfg = fetch_pi_config(self.pi_url)
            self.after(0, lambda: self._loaded(cfg))
        threading.Thread(target=work, daemon=True).start()

    def _loaded(self, cfg) -> None:
        for c in self.body.winfo_children():
            c.destroy()
        self._widgets = {}
        if not isinstance(cfg, dict):
            self.hint.configure(text=str(cfg), text_color="#c96a6a")
            self.save_btn.configure(state="disabled")
            return
        section = None
        for sec, key, label, kind, tip in self.FIELDS:
            if sec != section:
                section = sec
                ctk.CTkLabel(self.body, text=sec.upper(), text_color="#8a90a6",
                             font=ctk.CTkFont(size=10, weight="bold")).pack(
                    anchor="w", pady=(10, 2))
            row = ctk.CTkFrame(self.body, fg_color="transparent")
            row.pack(fill="x", pady=2)
            ctk.CTkLabel(row, text=label, width=195, anchor="w",
                         font=ctk.CTkFont(size=12)).pack(side="left")
            value = cfg.get(key)
            if kind == "bool":
                var = ctk.BooleanVar(value=bool(value))
                ctk.CTkSwitch(row, text=tip or "", variable=var,
                              width=(42 if not tip else 300)).pack(side="left")
                self._widgets[key] = ("bool", var)
                continue
            if kind == "choice":
                var = ctk.StringVar(value=str(value))
                ctk.CTkOptionMenu(row, values=["pingpong", "linear"],
                                  variable=var, width=130).pack(side="left")
                self._widgets[key] = ("choice", var)
                continue
            entry = ctk.CTkEntry(row, width=250, placeholder_text=tip or "")
            entry.pack(side="left")
            if kind == "size" and isinstance(value, (list, tuple)) and len(value) == 2:
                entry.insert(0, f"{value[0]}x{value[1]}")
            elif value is not None:
                entry.insert(0, str(value))
            self._widgets[key] = (kind, entry)
        self.hint.configure(
            text="Changes apply to the Pi's next picture. Fields that may "
                 "stay empty show 'empty = ...'.", text_color="#8a90a6")
        self.save_btn.configure(state="normal")

    def _reload(self) -> None:
        self.hint.configure(text="Loading the Pi's current settings...",
                            text_color="#8a90a6")
        self.save_btn.configure(state="disabled")
        self._load()

    # --- collecting + validating what the user typed ---
    def _collect(self):
        """Parse and validate every field (the Pi validates again).
        Returns (updates, None) on success, or (None, error message)."""
        updates = {}
        for _sec, key, label, kind, _tip in self.FIELDS:
            wkind, w = self._widgets[key]
            if kind == "bool":
                updates[key] = bool(w.get())
                continue
            if kind == "choice":
                updates[key] = w.get()
                continue
            text = w.get().strip()
            if kind == "str":
                if not text:
                    return None, f"{label}: must not be empty"
                updates[key] = text
                continue
            if kind == "url":
                if not text:
                    updates[key] = None
                    continue
                if not text.startswith(("http://", "https://")):
                    text = "http://" + text
                if any(c.isspace() for c in text):
                    return None, f"{label}: must not contain spaces"
                updates[key] = text.rstrip("/")
                continue
            if kind == "size":
                if not text:
                    updates[key] = None
                    continue
                a, _sep, b = text.lower().replace(",", "x").replace(" ", "x").partition("x")
                try:
                    wa, wb = int(a), int(b)
                except ValueError:
                    return None, f"{label}: use W x H, e.g. 1920x1080"
                if not (16 <= wa <= 7680 and 16 <= wb <= 7680):
                    return None, f"{label}: each side must be 16-7680 px"
                updates[key] = [wa, wb]
                continue
            if kind == "nullable_float" and not text:
                updates[key] = None
                continue
            if kind == "iso":
                if not text or text.lower() == "auto":
                    updates[key] = "auto"
                    continue
                try:
                    num = float(text)
                except ValueError:
                    return None, f"{label}: use 'auto' or a number like 1000"
                if not (50 <= num <= 25600):
                    return None, f"{label}: must be between 50 and 25600"
                updates[key] = int(num)
                continue
            # numeric kinds: float / int / nullable_int
            if kind == "nullable_int" and not text:
                updates[key] = None
                continue
            if not text:
                return None, f"{label}: must not be empty"
            try:
                num = float(text)
            except ValueError:
                return None, f"{label}: must be a number"
            if kind in ("int", "nullable_int"):
                if not num.is_integer():
                    return None, f"{label}: must be a whole number"
                num = int(num)
            updates[key] = num
        for key, (lo, hi) in self.RANGES.items():
            v = updates.get(key)
            if v is not None and not (lo <= v <= hi):
                lbl = next(l for s, k, l, kd, t in self.FIELDS if k == key)
                return None, f"{lbl}: must be between {lo} and {hi}"
        return updates, None

    # --- saving ---
    def _save(self) -> None:
        if self._busy:
            return
        updates, error = self._collect()
        if error:
            self.hint.configure(text=error, text_color="#c96a6a")
            return
        self._busy = True
        self.save_btn.configure(state="disabled", text="Saving...")
        self.hint.configure(text="Saving to the Pi...", text_color="#8a90a6")

        def work():
            reply = post_pi_config(self.pi_url, updates)
            self.after(0, lambda: self._saved(reply))

        threading.Thread(target=work, daemon=True).start()

    def _saved(self, reply) -> None:
        self._busy = False
        self.save_btn.configure(state="normal", text="Save")
        if isinstance(reply, str):
            self.hint.configure(text=reply, text_color="#c96a6a")
            return
        changed = reply.get("changed") or []
        if not changed:
            msg = "Saved - the Pi already had all of those values."
        else:
            msg = ("Saved: " + ", ".join(changed)
                   + ". Applies to the Pi's next picture.")
            restart = reply.get("restart_required") or []
            if restart:
                msg += (" Restart the Pi's server/daemon for: "
                        + ", ".join(restart) + ".")
        if isinstance(reply.get("config"), dict):
            self._loaded(reply["config"])     # rebuild fields from the new values
        self.hint.configure(text=msg, text_color="#8a90a6")
        self.master.on_pi_config_saved(reply)


# --------------------------------------------------------------------------
# main window
# --------------------------------------------------------------------------
class App(ctk.CTk):
    def __init__(self, inbox: Path, pi_url: str | None, port: int, server_ok: bool,
                 discover: bool = False):
        super().__init__()
        # the ONE library folder: the gallery reads it, sync and the receiver
        # write to it, deletes here are final - there is no second copy
        self.inbox = inbox
        self.pi_url = pi_url
        self.port = port
        self.server_ok = server_ok
        self._cards: dict[str, RunCard] = {}   # run name -> card (kept, never rebuilt)
        self._empty_lbl = None
        self._last_status = None               # only touch widgets when text changes
        self._last_pi = None
        self._filter = "all"                   # gallery filter: all / pi / pc
        self._clearing = False                 # "Clear Pi" is running
        self._taking_picture = False           # a remote shutter POST is in flight
        self._syncing = False
        self._sync_error = None
        self._notice = None
        self._resync_pending = False         # a delete just happened: sync again
        self._rebuild_pending = False        # "Sync from Pi": rebuild every card afterwards
        self._pi_runs = None                  # set of run names on the Pi (None = unknown)
        self._autosync_on = False
        # runs deliberately deleted on this PC: never re-fetched by sync
        self._skip = set(load_settings().get("skip_sync") or [])
        # every run name ever seen in the library folder; a name that
        # disappears from disk means the user deleted it -> tombstone it,
        # even if the deletion happened while the app was closed
        self._seen = set(load_settings().get("seen_runs") or [])
        self._no_tombstone_next = False    # set when the folder is switched
        # --- LAN auto-pairing (discovery) ---
        # workers/discovery threads only write these plain attributes;
        # the UI thread consumes them in _poll
        self._discovered_pi = None            # Pi URL heard via announcement/scan
        self._pi_last_seen = None             # most recent Pi announcement (sticky)
        self._pi_adopting = False             # a discovered URL is being checked
        self._need_connect = False            # adoption done: connect on UI thread
        self._pi_manual_off = False           # user disconnected: ignore announcements
        self._last_scan = 0.0                 # subnet-scan throttle
        if discover:
            announce = f"http://{local_ip()}:{self.port}" if server_ok else None
            self._discovery_on = discovery.start(
                "pc", announce, self._on_pi_announced) is not None
            if self._discovery_on and not pi_url:
                # no saved Pi yet: if no announcement arrives (broadcasts
                # blocked), fall back to scanning the local subnet
                self.after(15000, self._scan_for_pi)

        self.title("ViewMerge")
        self.geometry("980x680")
        ctk.set_appearance_mode("dark")

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=16, pady=(14, 6))
        ctk.CTkLabel(header, text="ViewMerge",
                     font=ctk.CTkFont(size=24, weight="bold")).pack(side="left")
        ctk.CTkButton(header, text="Sync from Pi", width=110,
                      command=self.on_sync).pack(side="right")
        ctk.CTkButton(header, text="Take picture", width=110,
                      command=self.on_take_picture).pack(side="right", padx=(0, 8))
        ctk.CTkButton(header, text="Clear Pi", width=90, fg_color="#7a2e2e",
                      hover_color="#994040",
                      command=self.on_clear_pi).pack(side="right", padx=(0, 8))
        self.folder_btn = ctk.CTkButton(header, text=self._folder_label(), width=210,
                                        command=self.on_pick_folder)
        self.folder_btn.pack(side="right", padx=(0, 8))
        self.pi_btn = ctk.CTkButton(header, text="Pi: ...", width=130,
                                    command=self.on_set_pi)
        self.pi_btn.pack(side="right", padx=(0, 8))
        ctk.CTkButton(header, text="Pi settings", width=95,
                      command=self.on_pi_config).pack(side="right", padx=(0, 8))

        self.status = ctk.CTkLabel(self, text="", text_color="#8a90a6",
                                   font=ctk.CTkFont(size=11), anchor="w",
                                   justify="left")
        self.status.pack(fill="x", padx=18)

        filter_row = ctk.CTkFrame(self, fg_color="transparent")
        filter_row.pack(fill="x", padx=16, pady=(8, 0))
        ctk.CTkLabel(filter_row, text="Show:", text_color="#8a90a6",
                     font=ctk.CTkFont(size=11)).pack(side="left", padx=(0, 8))
        self.filter_btns = ctk.CTkSegmentedButton(
            filter_row, values=["All runs", "On the Pi", "On the PC"],
            command=self._on_filter)
        self.filter_btns.set("All runs")
        self.filter_btns.pack(side="left")

        self.gallery = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.gallery.pack(fill="both", expand=True, padx=12, pady=10)
        self.gallery.grid_columnconfigure(0, weight=1)
        # Tk 9 sends trackpad gestures as <TouchpadScroll>, which
        # customtkinter ignores - route them to the gallery (and dialogs)
        self._touchpad = TouchpadScrollFix(self)
        self._touchpad.register(self.gallery)

        # When the Pi has "pc_builds_media" on, the PC builds the flipbooks:
        # the receiver notifies this as soon as a run's _meta.json (the last
        # file) arrives, a startup scan catches runs from before this session,
        # and every completed sync scans again (see _start_sync).
        self._builder = MediaBuilder(self.inbox, get_pi_url=lambda: self.pi_url)
        Receiver.on_complete = self._builder.notify
        self.after(1500, self._startup_scan)

        self.refresh()
        self._poll()
        if self.pi_url:
            self.after(300, self._autosync)   # first sync just after opening
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # --- data ---
    def _scan(self):
        runs = []
        if self.inbox.exists():
            for d in sorted(self.inbox.iterdir(), reverse=True):
                if not d.is_dir():
                    continue
                files = [f for f in d.iterdir()
                         if f.is_file() and f.suffix.lower() in ALLOWED]
                if not files:
                    continue
                # outputs are named <run-folder>_flipbook.gif/.mp4; fall
                # back to the old fixed "flipbook.*" names for old runs
                gif = next((p for p in (d / f"{d.name}_flipbook.gif",
                                        d / "flipbook.gif") if p.exists()), None)
                mp4 = next((p for p in (d / f"{d.name}_flipbook.mp4",
                                        d / "flipbook.mp4") if p.exists()), None)
                photos = sorted(f for f in files if f not in (gif, mp4))
                runs.append((d.name, gif, mp4, photos))
        return runs

    def refresh(self):
        runs = self._scan()
        names = [name for name, *_ in runs]

        # a run that disappears from the library folder was deleted by the
        # user (in the app, or in Finder/Explorer, while open or closed):
        # tombstone it for good so sync never re-downloads it. Exception:
        # right after switching folders, where "missing" runs simply live
        # in the other folder.
        if self._no_tombstone_next:
            self._no_tombstone_next = False
            self._seen = set(names)          # fresh tracking for the new folder
        else:
            vanished = self._seen - set(names) - self._skip
            if vanished or not set(names) <= self._seen:
                self._skip |= vanished
                self._seen |= set(names)
                settings = load_settings()
                settings["skip_sync"] = sorted(self._skip)
                settings["seen_runs"] = sorted(self._seen)
                save_settings(settings)

        # drop cards of runs that are gone
        for name in list(self._cards):
            if name not in names:
                card = self._cards.pop(name)
                card.stop()
                card.destroy()

        # which runs pass the current filter? Location-based:
        #   "pi" -> runs the Pi also has;  "all"/"pc" -> everything stored
        #   on this PC (the whole library folder - there is no other copy)
        def passes(name) -> bool:
            if self._filter == "pi":
                return bool(self._pi_runs) and name in self._pi_runs
            return True

        visible = [name for name in names if passes(name)]

        # empty-state label
        if not runs:
            msg = ("No shots yet.\n\nPress the button on the camera -\n"
                   "or click \"Sync from Pi\" to pull the Pi's library.")
        elif not visible:
            msg = "No runs match this filter."
        else:
            msg = None
        if msg is None:
            if self._empty_lbl is not None:
                self._empty_lbl.destroy()
                self._empty_lbl = None
        else:
            if self._empty_lbl is None:
                self._empty_lbl = ctk.CTkLabel(
                    self.gallery, text_color="#8a90a6", text=msg)
            else:
                self._empty_lbl.configure(text=msg)
            self._empty_lbl.grid(row=0, column=0, pady=60)

        # add new cards / update existing ones in place / reposition -
        # existing cards are NEVER rebuilt, so nothing flashes.
        # filtered-out cards are hidden, not destroyed.
        row = 0
        for name, gif, mp4, photos in runs:
            on_pi = bool(self._pi_runs) and name in self._pi_runs
            card = self._cards.get(name)
            if card is not None and card.photos != photos:
                # the run was carded while a sync was still downloading its
                # photos: rebuild so the missing thumbnails appear
                card.stop()
                card.destroy()
                self._cards.pop(name, None)
                card = None
            if card is None:
                card = RunCard(self.gallery, name, gif, photos,
                               on_delete=self.on_delete_run, on_pi=on_pi,
                               mp4=mp4)
                self._cards[name] = card
            else:
                card.set_on_pi(on_pi)
                card.update_media(gif, mp4)   # flipbook may have just been built
            if passes(name):
                card.grid(row=row, column=0, sticky="ew", pady=6)
                row += 1
            else:
                card.grid_remove()

        count = (f"{len(runs)} run(s)" if self._filter in ("all", "pc")
                 else f"{len(visible)} of {len(runs)} run(s)")
        recv = (f"receiving on http://{local_ip()}:{self.port}"
                if self.server_ok else "receiver offline (port in use)")
        if self._clearing:
            tail = "  |  clearing the Pi..."
        elif self._notice:
            tail = f"  |  {self._notice}"
        elif self._syncing:
            tail = f"  |  syncing from {self.pi_url}..."
        elif self._sync_error:
            tail = f"  |  sync failed: {self._sync_error}"
        else:
            tail = ""
            if self.pi_url:
                tail += f"  |  Pi: {self.pi_url}"
        tail += f"  |  library: {self.inbox}"

        # Pi button shows the connection state; click to change it
        connected = bool(self.pi_url)
        if connected != self._last_pi:
            self._last_pi = connected
            if connected:
                self.pi_btn.configure(text="Pi: connected", fg_color="#2e6e3e",
                                      hover_color="#38854a")
            else:
                self.pi_btn.configure(text="Pi: not connected", fg_color="#3a3f52",
                                      hover_color="#4a5068")

        status_text = f"{count}  |  {recv}{tail}"
        if status_text != self._last_status:
            self._last_status = status_text
            self.status.configure(text=status_text)

    # --- library folder ---
    def _folder_label(self) -> str:
        return f"Folder: {self.inbox.name}"[:36]

    def on_pick_folder(self) -> None:
        """Switch the library folder. The gallery, the receiver and sync all
        read/write this ONE folder - there is no second copy anywhere."""
        chosen = filedialog.askdirectory(
            title="Choose the folder that holds your runs",
            initialdir=str(self.inbox))
        if not chosen:
            return
        new_inbox = Path(chosen)
        try:
            same = new_inbox.resolve() == self.inbox.resolve()
        except OSError:
            same = False
        if same:
            return
        new_inbox.mkdir(parents=True, exist_ok=True)
        # tear down the old cards before pointing at the new folder
        for card in self._cards.values():
            card.stop()
            card.destroy()
        self._cards.clear()
        if self._empty_lbl is not None:
            self._empty_lbl.destroy()
            self._empty_lbl = None
        self.inbox = new_inbox
        self._no_tombstone_next = True       # nothing was deleted, we moved
        Receiver.inbox = new_inbox           # the Pi uploads to the new folder
        self._builder.inbox = new_inbox      # flipbook builder follows too
        settings = load_settings()
        settings["export_dir"] = str(new_inbox)
        save_settings(settings)
        self.folder_btn.configure(text=self._folder_label())
        self.refresh()
        self._builder.scan()        # the new folder may hold photo-only runs

    def _poll(self):
        # a Pi announced itself (or the subnet scan found one): check it's
        # really a ViewMerge Pi, then adopt it
        if self._discovered_pi:
            url = self._discovered_pi
            self._discovered_pi = None
            if (not self._pi_adopting and not self._pi_manual_off
                    and (url != self.pi_url or self._pi_runs is None)):
                self._pi_adopting = True
                threading.Thread(target=self._adopt_pi, args=(url,),
                                 daemon=True).start()
        # a discovered Pi was just adopted: connect / start syncing
        if self._need_connect:
            self._need_connect = False
            if self.pi_url:
                if not self._autosync_on:
                    self._autosync()
                else:
                    self._start_sync()
        # a delete button was just pressed: pull the library state again
        if self._resync_pending and not self._syncing:
            self._resync_pending = False
            self._start_sync()
        # "Sync from Pi" was pressed: once no sync is in flight any more,
        # tear every card down (and drop the decoded-frame cache) so the
        # refresh below rebuilds the whole gallery from the files on disk -
        # the same state the app boots into
        if self._rebuild_pending and not self._syncing:
            self._rebuild_pending = False
            for card in self._cards.values():
                card.stop()
                card.destroy()
            self._cards.clear()
            _FRAME_CACHE.clear()
        try:
            self.refresh()
        finally:
            self.after(POLL_MS, self._poll)

    # --- actions ---
    def on_sync(self):
        if not self.pi_url:
            self.status.configure(
                text="No Pi configured - start with:  viewmerge_app.py --pi http://<pi-ip>:8091")
            return
        # a manual sync is also a full refresh: once any running sync has
        # landed, every card is torn down and rebuilt from scratch - exactly
        # what starting the app does - so late GIFs are decoded again instead
        # of sticking on "(no gif)"
        self._rebuild_pending = True
        self._start_sync()

    def on_take_picture(self) -> None:
        """Ask the Pi's camera daemon (via its library server) to shoot -
        the same shot the physical button would take, warm camera included."""
        if not self.pi_url:
            self.status.configure(
                text="No Pi configured - use the Pi button to connect one")
            self._last_status = None
            return
        if self._taking_picture:
            return
        self._taking_picture = True
        self._notice = None

        def worker():
            try:
                req = urllib.request.Request(
                    f"{self.pi_url.rstrip('/')}/capture", method="POST")
                with urllib.request.urlopen(req, timeout=15) as r:
                    reply = json.loads(r.read().decode("utf-8"))
                if reply.get("busy"):
                    self._notice = ("Pi is already taking a picture - "
                                    "this press was ignored")
                else:
                    self._notice = "picture requested - it will sync in shortly"
            except urllib.error.HTTPError as exc:
                try:
                    msg = json.loads(exc.read().decode("utf-8")).get("error", str(exc))
                except Exception:
                    msg = str(exc)
                self._notice = f"the Pi refused the shutter: {msg}"
            except Exception as exc:
                self._notice = f"could not reach the Pi: {exc}"
            finally:
                self._taking_picture = False

        threading.Thread(target=worker, daemon=True).start()

    def on_clear_pi(self) -> None:
        """Delete every run from the Pi - the PC keeps its copies."""
        if not self.pi_url:
            self.status.configure(
                text="No Pi configured - use the Pi button to connect one")
            self._last_status = None
            return
        if self._clearing:
            return
        if not messagebox.askyesno(
                "Clear Pi",
                "Delete ALL runs from the Pi?\n\n"
                "Your PC keeps its copies - only the Pi's storage is cleared.",
                icon="warning"):
            return
        self._clearing = True
        self._notice = None

        def worker():
            problems = []
            n = 0
            try:
                runs = fetch_pi_runs(self.pi_url)
                if runs is False:
                    raise ConnectionError("Pi unreachable")
                for name in sorted(runs):
                    try:
                        req = urllib.request.Request(
                            f"{self.pi_url.rstrip('/')}/delete/{name}", method="POST")
                        with urllib.request.urlopen(req, timeout=15) as r:
                            pass
                        n += 1
                    except Exception as exc:
                        problems.append(f"{name}: {exc}")
            except Exception as exc:
                problems.append(str(exc))
            self._clearing = False
            self._pi_runs = set()          # nothing is on the Pi any more
            self._notice = (f"cleared {n} run(s) from the Pi - {', '.join(problems[:3])}"
                            if problems else
                            f"cleared {n} run(s) from the Pi (PC copies kept)")

        threading.Thread(target=worker, daemon=True).start()

    def _on_filter(self, value: str) -> None:
        self._filter = {"All runs": "all", "On the Pi": "pi",
                        "On the PC": "pc"}.get(value, "all")
        self.refresh()

    def _start_sync(self) -> None:
        if self._syncing:
            return
        self._syncing = True
        self._sync_error = None

        def worker():
            # runs off the UI thread: only plain I/O + flag writes, no widget calls
            try:
                sync_from_pi(self.pi_url, self.inbox, skip=self._skip)
            except Exception as exc:
                self._sync_error = str(exc)
            finally:
                self._syncing = False
                # sync done: the library is consistent again, so photo-only
                # runs (pc_builds_media) can be built from it
                self._builder.scan()

        threading.Thread(target=worker, daemon=True).start()

    def _startup_scan(self) -> None:
        """First library scan of a session. Skipped while the opening sync
        is still running - its finally clause scans once the library is
        complete (a half-synced run would build from missing photos)."""
        if not self._syncing:
            self._builder.scan()

    def on_set_pi(self) -> None:
        dlg = PiDialog(self, self.pi_url)
        if dlg.result is None:
            return                            # cancelled
        self._pi_runs = None                  # re-learn what the (new) Pi has
        if dlg.result == "":
            self.pi_url = None
            self._pi_manual_off = True        # user said no: stay off until they say yes
        else:
            self.pi_url = dlg.result
            self._pi_manual_off = False
            if not self._autosync_on:
                self._autosync_on = True
                self._autosync()              # connect + start polling right away
        settings = load_settings()
        settings["pi_url"] = self.pi_url or ""
        save_settings(settings)
        self.refresh()

    def on_pi_config(self) -> None:
        """Open the dialog that edits the Pi's config.json over the LAN."""
        if not self.pi_url:
            self._notice = "connect to a Pi first (the 'Pi: ...' button)"
            return
        PiConfigDialog(self, self.pi_url)

    def on_pi_config_saved(self, reply: dict) -> None:
        """The dialog saved new Pi settings: follow a serve_port change so
        we keep talking to the Pi, and refresh the run list either way."""
        self._resync_pending = True
        if "serve_port" not in (reply.get("changed") or []):
            return
        from urllib.parse import urlsplit
        parts = urlsplit(self.pi_url) if self.pi_url else None
        if not parts or not parts.hostname:
            return
        port = (reply.get("config") or {}).get("serve_port")
        if port:
            new_url = f"{parts.scheme}://{parts.hostname}:{port}"
            if new_url != self.pi_url:
                self.pi_url = new_url
                settings = load_settings()
                settings["pi_url"] = new_url
                save_settings(settings)
                self._notice = f"the Pi's library server moved - now at {new_url}"
        else:
            self._notice = ("the Pi's library server is now off (serve_port 0) "
                            "- syncing will fail until it's switched back on")

    # --- LAN auto-pairing ---
    def _on_pi_announced(self, url: str) -> None:
        """Discovery thread: a Pi announced itself. Plain attribute writes
        only - _poll picks it up on the UI thread."""
        self._pi_last_seen = url
        self._discovered_pi = url

    def _adopt_pi(self, url: str) -> None:
        """Worker: health-check a discovered Pi URL, then adopt it."""
        try:
            runs = fetch_pi_runs(url)
            if runs is False:
                return                      # not really a Pi / gone again
            changed = url != self.pi_url
            self.pi_url = url
            self._pi_runs = runs
            if changed:
                settings = load_settings()
                settings["pi_url"] = url
                save_settings(settings)
                self._notice = f"Pi auto-discovered: {url}"
            self._need_connect = True
        finally:
            self._pi_adopting = False

    def _scan_for_pi(self) -> None:
        """Fallback for networks that block broadcasts: scan our own subnet
        for a Pi. Re-checks every 30 s until a Pi is connected."""
        if self.pi_url:
            return                          # connected - stop scanning
        now = time.monotonic()
        if now - self._last_scan >= 60:
            self._last_scan = now

            def work():
                url = discovery.find_pi()
                if url:
                    self._discovered_pi = url    # _poll verifies + adopts it

            threading.Thread(target=work, daemon=True).start()
        self.after(30000, self._scan_for_pi)

    def _autosync(self) -> None:
        """Periodically pull anything new from the Pi (only when --pi is set)."""
        self._autosync_on = True
        self._start_sync()
        if self.pi_url:
            def list_worker(url=self.pi_url):
                runs = fetch_pi_runs(url)
                if runs is not False:
                    self._pi_runs = runs
            threading.Thread(target=list_worker, daemon=True).start()
        self.after(AUTOSYNC_MS, self._autosync)

    def on_delete_run(self, where: str, run_name: str) -> None:
        """Button handler: where is 'pc', 'pi' or 'both'. Each re-syncs after."""
        what = {"pc": "this PC", "pi": "the Pi",
                "both": "both this PC and the Pi"}[where]
        if not messagebox.askyesno(
                "Delete", f"Delete \"{run_name}\" from {what}?", icon="warning"):
            return
        {"pc": self._delete_from_pc,
         "pi": self._delete_from_pi,
         "both": self._delete_from_both}[where](run_name)

    def _delete_local(self, run_name: str, problems: list) -> None:
        """Remove the run from the library folder and tombstone it so sync
        never downloads it again."""
        # tombstone FIRST - a sync already in progress re-checks the skip
        # list per file, so nothing can re-download the run mid-delete
        self._skip.add(run_name)          # sync must not fetch this run back
        settings = load_settings()
        settings["skip_sync"] = sorted(self._skip)
        save_settings(settings)
        try:
            shutil.rmtree(self.inbox / run_name)
        except FileNotFoundError:
            pass                          # already gone - fine
        except OSError as exc:
            problems.append(str(exc))

    def _delete_from_pc(self, run_name: str) -> None:
        """Remove the PC copies (and remember: never sync again), then re-sync."""
        def worker():
            problems = []
            self._delete_local(run_name, problems)
            self._notice = (f"deleted {run_name} from PC - {', '.join(problems)}"
                            if problems else f"deleted {run_name} from PC (won't re-sync)")
            self._resync_pending = True

        threading.Thread(target=worker, daemon=True).start()

    def _delete_from_pi(self, run_name: str) -> None:
        """Ask the Pi to delete the run - it removes the whole run folder,
        every image in it - then re-sync. The PC keeps its own copy."""
        def worker():
            try:
                req = urllib.request.Request(
                    f"{self.pi_url.rstrip('/')}/delete/{run_name}", method="POST")
                with urllib.request.urlopen(req, timeout=15) as r:
                    pass
                if isinstance(self._pi_runs, set):
                    self._pi_runs.discard(run_name)   # button disappears
                self._notice = f"deleted {run_name} from the Pi (all its images)"
            except Exception as exc:
                self._notice = f"could not delete {run_name} from the Pi: {exc}"
                return
            self._resync_pending = True

        threading.Thread(target=worker, daemon=True).start()

    def _delete_from_both(self, run_name: str) -> None:
        """Delete from the PC and the Pi, then re-sync."""
        def worker():
            problems = []
            self._delete_local(run_name, problems)
            try:
                req = urllib.request.Request(
                    f"{self.pi_url.rstrip('/')}/delete/{run_name}", method="POST")
                with urllib.request.urlopen(req, timeout=15) as r:
                    pass
                if isinstance(self._pi_runs, set):
                    self._pi_runs.discard(run_name)
            except Exception as exc:
                problems.append(f"Pi: {exc}")
            self._notice = (f"deleted {run_name} everywhere - {', '.join(problems)}"
                            if problems else f"deleted {run_name} from PC and Pi")
            self._resync_pending = True

        threading.Thread(target=worker, daemon=True).start()

    def _on_close(self):
        for c in self._cards.values():
            c.stop()
        self.destroy()


def main() -> None:
    setup_logging()
    ap = argparse.ArgumentParser(description="ViewMerge native desktop app.")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--inbox", default=None, metavar="FOLDER",
                    help="the library folder runs are read/written (default: "
                         "remembered setting, else Pictures/ViewMerge)")
    ap.add_argument("--pi", default=None, metavar="URL",
                    help="Pi library server URL, e.g. http://raspberrypi.local:8091")
    args = ap.parse_args()

    # the ONE library folder: CLI flag > saved setting > default. Runs are
    # never copied anywhere else - deleting one from this folder is final.
    saved = load_settings().get("export_dir")
    inbox = Path(args.inbox) if args.inbox else (
        Path(saved) if saved else default_library_dir())
    inbox.mkdir(parents=True, exist_ok=True)

    # which Pi to sync from? CLI flag wins, otherwise the saved connection
    settings = load_settings()
    pi_url = args.pi or (settings.get("pi_url") or None)

    server = start_server(inbox, args.port)
    print(f"ViewMerge app - library folder: {inbox.resolve()}")
    if pi_url:
        print(f"  syncing from Pi: {pi_url}")
    if server:
        print(f"  The Pi pairs automatically on the LAN (discovery port "
              f"{discovery.DISCOVERY_PORT}).")
        print(f"  Manual fallback for the Pi's config.json:  "
              f"\"pc_url\": \"http://{local_ip()}:{args.port}\"")

    app = App(inbox, pi_url, args.port, server is not None, discover=True)
    app.mainloop()


if __name__ == "__main__":
    main()