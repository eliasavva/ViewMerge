#!/usr/bin/env python3
"""
pi_server.py - the ViewMerge library server on the Pi.

Serves the run folders inside shots_dir so the desktop app on the PC can:

    GET  /api/runs              list every run and its files
    GET  /files/<run>/<name>    download one file of a run
    GET  /api/config            read the Pi's current settings
    POST /api/config            edit settings (merged into config.json)
    POST /delete/<run>          delete a whole run folder

It also hosts LAN auto-pairing: the Pi announces itself (role "pi", see
discovery.py); when the PC app announces itself, the app's address is saved
as "pc_url" in config.json - that is all push delivery needs.

Two ways to run it:

  * camera_daemon.py imports start_server()/start_discovery() when the
    config has serve_port set - no separate process needed;
  * standalone, e.g. for testing or a server without the button:

        python3 pi_server.py [--port N] [--dir FOLDER] [--config-off]

    --config-off refuses every remote settings edit, whatever config.json
    says (see README, "Pi settings").

Settings edits are validated field by field here - the same ranges the PC
app checks - and written into config.json in place: every other key,
including the _comments block, is preserved.

Standard library only (plus config.py, delivery.py, discovery.py beside it).
"""

import argparse
import json
import mimetypes
import os
import shutil
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import config as vmconfig
import discovery
from delivery import ALLOWED
from discovery import local_ip

# settings that only take effect after the daemon/server restarts
RESTART_KEYS = {"serve_port", "shots_dir", "button_pin", "led_pin"}


# ---------------------------------------------------------------------------
# config.json read/write - always in place, comments and all
# ---------------------------------------------------------------------------

def _read_config_file() -> dict:
    """The raw config.json contents, or {} when the file is missing."""
    if not vmconfig.CONFIG_PATH.exists():
        return {}
    return json.loads(vmconfig.CONFIG_PATH.read_text(encoding="utf-8"))


def _write_config_updates(updates: dict) -> None:
    """Merge updates into config.json, keeping every other key (including
    _comments). Written via a temp file so a power cut can't corrupt it."""
    raw = _read_config_file()
    if not raw:
        raw = {"_comments": vmconfig.DESCRIPTIONS, **vmconfig.DEFAULTS}
    raw.update(updates)
    tmp = vmconfig.CONFIG_PATH.with_name(vmconfig.CONFIG_PATH.name + ".tmp")
    tmp.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, vmconfig.CONFIG_PATH)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _check(key: str, v):
    """Validate one setting; returns the cleaned value or raises ValueError
    with a message the PC app shows to the user."""
    if key == "duration":
        if not _is_num(v) or not (0.02 <= float(v) <= 60):
            raise ValueError("duration must be a number between 0.02 and 60 seconds")
        return float(v)
    if key in ("gif_width", "max_gif_width"):
        if v is None:
            return None
        if not _is_int(v) or not (16 <= v <= 7680):
            raise ValueError(f"{key} must be empty (null) or 16-7680 px")
        return int(v)
    if key == "loop":
        if not _is_int(v) or not (0 <= v <= 999999):
            raise ValueError("loop must be 0-999999 (0 = loop forever)")
        return int(v)
    if key == "order":
        if v not in ("pingpong", "linear"):
            raise ValueError("order must be 'pingpong' or 'linear'")
        return v
    if key in ("align_views", "align_crop", "mp4", "keep_camera_warm",
               "allow_remote_delete", "allow_remote_config", "pc_builds_media"):
        if not isinstance(v, bool):
            raise ValueError(f"{key} must be true or false")
        return v
    if key == "align_max_shift":
        if not _is_num(v) or not (0 < float(v) <= 1):
            raise ValueError("align_max_shift must be a fraction between 0 and 1, e.g. 0.3")
        return float(v)
    if key == "capture_warmup":
        if not _is_num(v) or not (0 <= float(v) <= 30):
            raise ValueError("capture_warmup must be between 0 and 30 seconds")
        return float(v)
    if key == "usb_warmup_frames":
        if not _is_int(v) or not (0 <= v <= 600):
            raise ValueError("usb_warmup_frames must be between 0 and 600")
        return int(v)
    if key == "capture_size":
        if v is None:
            return None
        if (not isinstance(v, (list, tuple)) or len(v) != 2
                or not all(_is_int(n) and 16 <= n <= 7680 for n in v)):
            raise ValueError("capture_size must be empty (null) or [width, height], each 16-7680 px")
        return [int(v[0]), int(v[1])]
    if key == "focus_distance":
        if v is None:
            return None
        if not _is_num(v) or not (0.1 <= float(v) <= 1000):
            raise ValueError("focus_distance must be empty (null = autofocus) or metres between 0.1 and 1000")
        return float(v)
    if key == "shutter_speed":
        if v is None:
            return None
        if not _is_num(v) or not (1 <= float(v) <= 8000):
            raise ValueError("shutter_speed must be empty (null = auto) or 1/N seconds with N between 1 and 8000")
        return int(float(v))
    if key == "aperture":
        if v is None:
            return None
        if not _is_num(v) or not (1.0 <= float(v) <= 64):
            raise ValueError("aperture must be empty (null = lens default) or an f-number between 1.0 and 64")
        return float(v)
    if key == "iso":
        if isinstance(v, str) and v.strip().lower() == "auto":
            return "auto"
        if not _is_num(v) or not (50 <= float(v) <= 25600):
            raise ValueError("iso must be 'auto' or a number between 50 and 25600")
        return int(float(v))
    if key == "shots_dir":
        if not isinstance(v, str) or not v.strip():
            raise ValueError("shots_dir must not be empty")
        return v.strip()
    if key == "keep_runs":
        if not _is_int(v) or v < 0:
            raise ValueError("keep_runs must be 0 or more (0 = keep everything)")
        return int(v)
    if key == "pc_url":
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("pc_url must be empty (null) or an http(s):// address")
        v = v.strip().rstrip("/")
        if not v.startswith(("http://", "https://")) or any(c.isspace() for c in v):
            raise ValueError("pc_url must look like http://192.168.1.25:8080")
        return v
    if key == "serve_port":
        if not _is_int(v) or not (0 <= v <= 65535):
            raise ValueError("serve_port must be 0-65535 (0 = server off)")
        return int(v)
    if key in ("button_pin", "led_pin"):
        if v is None and key == "led_pin":
            return None
        if not _is_int(v) or not (0 <= v <= 40):
            raise ValueError(f"{key} must be a GPIO (BCM) number between 0 and 40")
        return int(v)
    raise ValueError(f"unknown setting: {key}")


# ---------------------------------------------------------------------------
# the HTTP server
# ---------------------------------------------------------------------------

class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    shots_dir: Path            # resolved runs folder
    allow_delete: bool         # honour POST /delete/<run>
    allow_config: bool         # honour GET/POST /api/config
    on_capture = None          # callable -> POST /capture queues a shot


class _Handler(BaseHTTPRequestHandler):
    server_version = "ViewMerge/1.0"
    protocol_version = "HTTP/1.1"
    timeout = 30               # a stalled client never ties a thread down

    def log_message(self, fmt, *args):
        pass                   # quiet: shots and syncs report themselves

    # --- helpers ---
    def _json(self, obj, code=200) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _fail(self, code: int, msg: str) -> None:
        self._json({"error": msg}, code)

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    # --- GET ---
    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        try:
            if path == "/api/runs":
                self._json(self._runs_manifest())
            elif path == "/api/config":
                self._send_config()
            elif path.startswith("/files/"):
                self._send_file(path[len("/files/"):])
            else:
                self._fail(404, f"no such endpoint: {path}")
        except (BrokenPipeError, ConnectionResetError):
            pass               # the client went away mid-response - fine
        except Exception as exc:
            try:
                self._fail(500, f"server error: {exc}")
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _runs_manifest(self) -> list:
        """One entry per run folder: {"run": name, "files": [...]} - the
        same file filter delivery.py uses when pushing, so pull and push
        always carry the same set."""
        runs = []
        base = self.server.shots_dir
        if not base.is_dir():
            return runs
        for d in sorted(base.iterdir()):
            if not d.is_dir():
                continue
            try:
                files = sorted(p.name for p in d.iterdir()
                               if p.is_file() and p.suffix.lower() in ALLOWED)
            except OSError:
                files = []
            runs.append({"run": d.name, "files": files})
        return runs

    def _send_config(self) -> None:
        try:
            cfg = _read_config_file() or dict(vmconfig.DEFAULTS)
        except (json.JSONDecodeError, OSError) as exc:
            self._fail(500, f"config.json on the Pi is unreadable: {exc}")
            return
        if not isinstance(cfg, dict):
            cfg = dict(vmconfig.DEFAULTS)
        self._json({k: v for k, v in cfg.items() if not str(k).startswith("_")})

    def _send_file(self, quoted: str) -> None:
        rest = urllib.parse.unquote(quoted)
        run, _sep, name = rest.partition("/")
        if (not run or not name or "/" in run or "/" in name
                or run in (".", "..") or name in (".", "..") or "\x00" in rest):
            self._fail(404, "not found")
            return
        path = self.server.shots_dir / run / name
        if not path.is_file():
            self._fail(404, f"no such file: {run}/{name}")
            return
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(path.stat().st_size))
        self.end_headers()
        with path.open("rb") as fh:
            shutil.copyfileobj(fh, self.wfile, 256 * 1024)

    # --- POST ---
    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        try:
            if path == "/api/config":
                self._save_config()
            elif path == "/capture":
                self._queue_capture()
            elif path.startswith("/delete/"):
                self._delete_run(path[len("/delete/"):])
            else:
                self._fail(404, f"no such endpoint: {path}")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            try:
                self._fail(500, f"server error: {exc}")
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _save_config(self) -> None:
        if not self.server.allow_config:
            self._fail(403, "remote editing is disabled on the Pi "
                            "(allow_remote_config = false)")
            return
        try:
            updates = json.loads(self._body().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._fail(400, "request body is not valid JSON")
            return
        if not isinstance(updates, dict):
            self._fail(400, "request body must be a JSON object of settings")
            return

        clean = {}
        for key, value in updates.items():
            try:
                clean[key] = _check(key, value)
            except ValueError as exc:
                self._fail(400, str(exc))
                return

        try:
            old = vmconfig.load_config()
        except SystemExit:
            old = dict(vmconfig.DEFAULTS)   # missing/broken file: compare with defaults
        changed = {k: v for k, v in clean.items() if old.get(k) != v}

        if changed:
            try:
                _write_config_updates(changed)
            except OSError as exc:
                self._fail(500, f"could not write config.json: {exc}")
                return
            print("config.json updated from the PC: " + ", ".join(sorted(changed)))

        try:
            new_cfg = vmconfig.load_config()
        except SystemExit:
            new_cfg = {**vmconfig.DEFAULTS, **clean}
        self._json({
            "ok": True,
            "changed": sorted(changed),
            "restart_required": sorted(k for k in changed if k in RESTART_KEYS),
            "config": new_cfg,
        })

    def _queue_capture(self) -> None:
        """POST /capture - queue one shot on the camera daemon. The daemon
        owns the camera (and the shutter button), so the trigger lives here
        and the main loop picks it up; a standalone server has no camera."""
        trigger = getattr(self.server, "on_capture", None)
        if trigger is None:
            self._fail(503, "no camera daemon behind this server - "
                            "start camera_daemon.py to shoot remotely")
            return
        # consume the (empty) request body so HTTP/1.1 keep-alive stays sane
        self._body()
        busy = trigger()
        print("capture requested from the PC app"
              + (" (a shot was already in progress)" if busy else ""))
        self._json({"ok": True, "queued": True, "busy": bool(busy)})

    def _delete_run(self, quoted: str) -> None:
        if not self.server.allow_delete:
            self._fail(403, "deleting runs on the Pi is disabled "
                            "(allow_remote_delete = false)")
            return
        name = urllib.parse.unquote(quoted)
        if (not name or "/" in name or "\\" in name or "\x00" in name
                or name in (".", "..")):
            self._fail(400, "invalid run name")
            return
        run_dir = self.server.shots_dir / name
        existed = run_dir.is_dir()
        if existed:
            shutil.rmtree(run_dir)
            print(f"deleted run {name} from the Pi (all its images)")
        # idempotent on purpose: a run that is already gone is a success
        self._json({"ok": True, "deleted": name, "existed": existed})


def start_server(shots_dir, port: int, allow_delete: bool = True,
                 allow_config: bool = True, on_capture=None):
    """Start the library server in a daemon thread. Returns the server
    object, or None when the port could not be bound (never fatal: the
    daemon keeps shooting without sync). `on_capture` (a callable taking
    no arguments) enables POST /capture - see camera_daemon.py."""
    try:
        server = _Server(("", int(port)), _Handler)
    except OSError as exc:
        print(f"WARNING: library server could not start on port {port}: {exc}")
        return None
    server.shots_dir = Path(shots_dir).resolve()
    server.allow_delete = bool(allow_delete)
    server.allow_config = bool(allow_config)
    server.on_capture = on_capture
    threading.Thread(target=server.serve_forever, daemon=True,
                     name="vm-library-server").start()
    return server


def start_discovery(port: int):
    """Announce this Pi on the LAN (discovery.py). When the PC app appears,
    its address is saved as pc_url in config.json - push delivery needs
    nothing else. Returns the listener socket, or None on failure."""
    url = f"http://{local_ip()}:{int(port)}"

    def on_peer(pc_url):
        pc_url = (pc_url or "").strip().rstrip("/")
        if not pc_url.startswith(("http://", "https://")):
            return
        try:
            _write_config_updates({"pc_url": pc_url})
        except OSError as exc:
            print(f"  paired with the PC app but could not save pc_url: {exc}")
            return
        print(f"  paired: PC app at {pc_url} (saved to {vmconfig.CONFIG_PATH.name})")

    return discovery.start("pi", url, on_peer)


# ---------------------------------------------------------------------------
# standalone use
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="ViewMerge library server: lets the PC app fetch runs, "
                    "delete them and edit the Pi's settings over the LAN.")
    ap.add_argument("--port", type=int, default=None,
                    help="port to serve on (default: serve_port from config.json)")
    ap.add_argument("--dir", default=None, metavar="FOLDER",
                    help="runs folder (default: shots_dir from config.json)")
    ap.add_argument("--config-off", action="store_true",
                    help="refuse every remote settings edit, whatever "
                         "config.json says")
    args = ap.parse_args()

    cfg = vmconfig.load_config()
    port = args.port if args.port is not None else int(cfg.get("serve_port") or 0)
    shots = Path(args.dir) if args.dir else Path(cfg["shots_dir"])
    shots.mkdir(parents=True, exist_ok=True)
    allow_delete = bool(cfg.get("allow_remote_delete", True))
    allow_config = bool(cfg.get("allow_remote_config", True)) and not args.config_off

    if not port:
        sys.exit("serve_port is 0 - the library server is disabled. "
                 "Set serve_port in config.json or pass --port.")
    if start_server(shots, port, allow_delete=allow_delete,
                    allow_config=allow_config) is None:
        sys.exit(1)

    print(f"ViewMerge library server: http://{local_ip()}:{port}")
    print(f"Serving runs from: {shots.resolve()}")
    print(f"Remote deletes: {'on' if allow_delete else 'off'}   "
          f"Remote config edits: {'on' if allow_config else 'off'}")
    if start_discovery(port):
        print("Auto-pairing: the PC app finds this Pi by itself on the LAN.")
    print("Ctrl+C to stop.")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\nViewMerge library server stopped.")


if __name__ == "__main__":
    main()
