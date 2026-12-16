#!/usr/bin/env python3
"""
desktop_receiver.py - runs on your PC, receives shots from the Pi.

Start it and note the URL it prints, then put that URL in config.json on
the Pi ("pc_url"). From then on, every capture the Pi takes is uploaded
here automatically (4 JPEGs + the run's flipbook GIF/MP4) and appears in
the gallery.

Usage:
    python desktop_receiver.py                  # listen on port 8080
    python desktop_receiver.py --port 9000      # different port
    python desktop_receiver.py --inbox shots_pc # different folder
    python desktop_receiver.py --pi http://raspberrypi.local:8091
        ^ also fetches any runs the Pi has that this PC is missing,
          on startup and via the "Sync from Pi" button in the gallery

Standard library only - no pip installs needed.
Also ships as a one-click Windows program: build with
    py -m PyInstaller --onefile --noconsole desktop_receiver.py
which produces "dist/desktop_receiver.exe" (double-click to run; it opens
the gallery by itself and saves runs in 'received' next to the .exe).
"""

import argparse
import json
import mimetypes
import socket
import sys
import threading
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ALLOWED = {".jpg", ".jpeg", ".png", ".gif", ".mp4"}


def app_dir() -> Path:
    """Folder that 'belongs' to this program.

    When run as a normal script this is the script's folder. When frozen
    into an .exe by PyInstaller, __file__ points inside a temp extraction
    folder that is deleted on exit - so we anchor to the .exe's own folder
    instead, which keeps received/ and the log next to the program.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def setup_logging() -> None:
    """In a windowed (.exe, no console) build stdout/stderr can be None,
    which would crash every print(). Send them to receiver.log instead."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_path = app_dir() / "receiver.log"
    try:
        log = open(log_path, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
        print(f"[{__import__('datetime').datetime.now():%Y-%m-%d %H:%M:%S}] "
              f"ViewMerge receiver starting (logging to {log_path})")
    except OSError:
        pass

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>ViewMerge gallery</title>
<style>
body{font-family:system-ui;background:#111;color:#eee;margin:24px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:16px}
.card{background:#1c1c1c;border:1px solid #333;border-radius:10px;padding:12px}
.card img.m{width:100%;border-radius:6px}
.card img.t{width:24%;border-radius:4px}
.m{font-size:12px;color:#999}
</style></head><body>
<h1>ViewMerge - received shots <button id="b" onclick="sync()" style="font-size:13px;padding:4px 10px;cursor:pointer">Sync from Pi</button>
<button onclick="stopServer()" style="font-size:13px;padding:4px 10px;cursor:pointer;background:#511;color:#eee;border:1px solid #833;border-radius:4px">Stop server</button></h1>
<p id="s" class="m">loading...</p><div class="grid" id="g"></div>
<script>
async function stopServer(){
 try{await fetch('/api/shutdown',{method:'POST'});}catch(e){}
 document.body.innerHTML='<h1>ViewMerge server stopped</h1><p class="m">You can close this tab. Double-click the ViewMerge Receiver program again to restart it.</p>';
}
async function sync(){
 const st=await (await fetch('/api/sync',{method:'POST'})).json();
 document.getElementById('s').textContent=st.message;
}
async function r(){
 const runs=await (await fetch('/api/runs')).json();
 const st=await (await fetch('/api/status')).json();
 document.getElementById('s').textContent=runs.length+' run(s) received - auto-refreshes | '+st.message;
 document.getElementById('g').innerHTML=runs.map(x=>'<div class="card">'
  +(x.gif?'<a href="/files/'+x.run+'/'+x.gif+'"><img class="m" src="/files/'+x.run+'/'+x.gif+'"></a>':'')
  +(x.mp4?'<a href="/files/'+x.run+'/'+x.mp4+'">&#9654; MP4</a>':'')
  +'<div>'+x.photos.map(p=>'<a href="/files/'+x.run+'/'+p+'"><img class="t" src="/files/'+x.run+'/'+p+'"></a>').join('')+'</div>'
  +'<div class="m">'+x.run+'</div></div>').join('');
}
r();setInterval(r,4000);
</script></body></html>"""


def local_ip() -> str:
    """Best guess at this PC's LAN address, for the Pi's config.json."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


PI_URL = None  # Pi library server URL, set from --pi
sync_state = {"running": False, "message": "not synced yet", "downloaded": 0}


def _pi_get(path: str, timeout: int = 30) -> bytes:
    with urllib.request.urlopen(PI_URL.rstrip("/") + path, timeout=timeout) as resp:
        return resp.read()


def sync_from_pi() -> int:
    """Download every run the Pi has that this PC is missing. Returns file count."""
    manifest = json.loads(_pi_get("/api/runs", timeout=10))
    downloaded = 0
    for run in manifest:
        name = run["run"]
        for fname in run.get("files", []):
            dest = Handler.inbox / name / fname
            if dest.exists():
                continue
            data = _pi_get(f"/files/{name}/{fname}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            downloaded += 1
            print(f"  fetched {name}/{fname} ({len(data) // 1024} KB)")
    return downloaded


def start_sync() -> dict:
    """Kick off a background sync (if a Pi is configured). Returns current state."""
    global sync_state
    if PI_URL is None:
        sync_state = {**sync_state,
                      "message": "no Pi configured - restart with --pi http://<pi-ip>:8091"}
        return sync_state
    if sync_state["running"]:
        return sync_state
    sync_state = {**sync_state, "running": True, "message": "syncing from Pi..."}

    def worker():
        global sync_state
        try:
            n = sync_from_pi()
            sync_state = {"running": False,
                          "message": f"last sync: {n} new file(s) fetched",
                          "downloaded": n}
        except Exception as exc:
            sync_state = {"running": False, "message": f"sync failed: {exc}", "downloaded": 0}

    threading.Thread(target=worker, daemon=True).start()
    return sync_state


class Handler(BaseHTTPRequestHandler):
    inbox: Path = Path("received")

    # --- helpers ---
    def _safe(self, run: str, name: str):
        """Resolve a run/file name inside the inbox, rejecting anything sneaky."""
        if not run or not name or ".." in (run, name) or "/" in (run, name) or "\\" in (run, name):
            return None
        p = self.inbox / run / name
        try:
            p.resolve().relative_to(self.inbox.resolve())
        except ValueError:
            return None
        return p

    def _send(self, code: int, body: bytes = b"", ctype: str = "text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_file(self, p: Path) -> None:
        data = p.read_bytes()
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        self._send(200, data, ctype)

    # --- routes ---
    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/runs":
            runs = []
            if self.inbox.exists():
                for d in sorted(self.inbox.iterdir(), reverse=True):
                    if not d.is_dir():
                        continue
                    files = sorted(f.name for f in d.iterdir() if f.is_file())
                    # outputs are named <run-folder>_flipbook.gif/.mp4; fall
                    # back to the old fixed "flipbook.*" names for old runs
                    gif = next((n for n in (f"{d.name}_flipbook.gif", "flipbook.gif")
                                if n in files), None)
                    mp4 = next((n for n in (f"{d.name}_flipbook.mp4", "flipbook.mp4")
                                if n in files), None)
                    runs.append({
                        "run": d.name,
                        "gif": gif,
                        "photos": [f for f in files if Path(f).suffix.lower() in ALLOWED
                                   and f not in (gif, mp4)],
                        "mp4": mp4,
                    })
            self._send(200, json.dumps(runs).encode(), "application/json")
        elif path == "/api/status":
            self._send(200, json.dumps({k: sync_state[k] for k in ("message", "running")}).encode(),
                       "application/json")
        elif path.startswith("/files/"):
            run, _, name = path[len("/files/"):].partition("/")
            p = self._safe(unquote(run), unquote(name))
            if p is not None and p.is_file():
                self._send_file(p)
            else:
                self._send(404, b"not found")
        else:
            self._send(404, b"not found")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/shutdown":
            self._send(200, b"stopping")
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if path == "/api/sync":
            st = start_sync()
            self._send(200, json.dumps({k: st[k] for k in ("message", "running")}).encode(),
                       "application/json")
            return
        if not path.startswith("/files/"):
            self._send(404, b"not found")
            return
        run, _, name = path[len("/files/"):].partition("/")
        p = self._safe(unquote(run), unquote(name))
        if p is None or Path(name).suffix.lower() not in ALLOWED:
            self._send(400, b"bad name")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        p.parent.mkdir(parents=True, exist_ok=True)
        remaining = length
        with open(p, "wb") as fh:
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                fh.write(chunk)
                remaining -= len(chunk)
        print(f"  received {run}/{name} ({length // 1024} KB)")
        self._send(201, b"ok")

    def log_message(self, fmt, *args):  # quieter console
        pass


def main() -> None:
    global PI_URL
    setup_logging()

    ap = argparse.ArgumentParser(description="ViewMerge PC receiver + gallery.")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--inbox", default=None,
                    help="folder runs are saved into (default: 'received' next to the program)")
    ap.add_argument("--pi", default=None, metavar="URL",
                    help="Pi library server URL, e.g. http://raspberrypi.local:8091; "
                         "fetches any runs the PC is missing on startup")
    ap.add_argument("--no-browser", action="store_true",
                    help="don't open the gallery in a web browser automatically")
    args = ap.parse_args()

    PI_URL = args.pi
    inbox = Path(args.inbox) if args.inbox else app_dir() / "received"
    Handler.inbox = inbox
    inbox.mkdir(parents=True, exist_ok=True)

    url = f"http://localhost:{args.port}"
    try:
        server = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    except OSError:
        # Port already in use - almost always means a second copy is running.
        print(f"Port {args.port} is already in use - is the receiver already running?")
        if not args.no_browser:
            webbrowser.open(url)
        sys.exit(1)

    ip = local_ip()
    print("ViewMerge receiver listening.")
    print(f"  Gallery on this PC:   {url}")
    print(f"  Pi config.json says:  \"pc_url\": \"http://{ip}:{args.port}\"")
    print(f"  Runs are saved in:    {inbox.resolve()}")
    if PI_URL:
        print(f"  Fetching from Pi:     {PI_URL}")
        start_sync()  # grab anything the PC is missing right away
    print("  Stop it with the 'Stop server' button in the gallery (or Ctrl+C here).")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


if __name__ == "__main__":
    main()
