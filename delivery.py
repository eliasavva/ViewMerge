#!/usr/bin/env python3
"""
delivery.py - send a finished run (photos + GIF) from the Pi to the PC.

Used automatically by camera_daemon.py and capture4.py whenever "pc_url"
is set in config.json. When "pc_builds_media" is on, the Pi sends just the
photos plus "_meta.json" (the GIF settings, sent last) and the desktop app
builds the GIF/MP4 itself. Can also resend a run by hand, e.g. when the PC
was off during a shot:

    python3 delivery.py http://192.168.1.25:8080 shots/2026-12-08_215243

Standard library only.
"""

import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ALLOWED = {".jpg", ".jpeg", ".png", ".gif", ".mp4", ".json"}

# The run's GIF settings, sent to the PC as "_meta.json" (the last file of a
# run) so the desktop app can build the flipbook exactly like the Pi would.
META_NAME = "_meta.json"
META_KEYS = ("duration", "gif_width", "max_gif_width", "loop", "order",
             "align_views", "align_max_shift", "align_crop", "mp4")


def writes_media_on_pc(cfg: dict) -> bool:
    """True when the PC app builds the GIF/MP4: pc_url set AND pc_builds_media
    on. Then the Pi sends the photos + _meta.json and builds nothing itself."""
    return bool(cfg.get("pc_url")) and bool(cfg.get("pc_builds_media", True))


def write_meta(run_dir: Path, cfg: dict) -> None:
    """Write the GIF settings into <run>/_meta.json (plain JSON, no deps)."""
    import json
    meta = {k: cfg.get(k) for k in META_KEYS}
    (run_dir / META_NAME).write_text(json.dumps(meta, indent=2) + "\n",
                                     encoding="utf-8")


def send_run(pc_url: str, run_dir: Path, retries: int = 2, timeout: int = 15) -> bool:
    """Upload every file in run_dir to the PC receiver. True if all arrived.
    _meta.json (when present) goes LAST - its arrival tells the PC the run
    is complete and triggers its flipbook build."""
    pc_url = pc_url.rstrip("/")
    run_name = run_dir.name
    files = sorted(p for p in run_dir.iterdir()
                   if p.is_file()
                   and (p.suffix.lower() in ALLOWED or p.name == META_NAME))
    if not files:
        print(f"  nothing to send in {run_dir}")
        return False
    files.sort(key=lambda p: p.name == META_NAME)   # _meta.json last

    ok = True
    for path in files:
        data = path.read_bytes()
        url = f"{pc_url}/files/{run_name}/{path.name}"
        for attempt in range(1, retries + 1):
            try:
                req = urllib.request.Request(
                    url, data=data, method="POST",
                    headers={"Content-Type": "application/octet-stream"},
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if resp.status in (200, 201):
                        print(f"  sent {path.name} ({len(data) // 1024} KB)")
                        break
            except (urllib.error.URLError, OSError) as exc:
                print(f"  send failed ({path.name}, attempt {attempt}/{retries}): {exc}")
                if attempt == retries:
                    ok = False
                time.sleep(1.5)
    return ok


def deliver(cfg: dict, run_dir: Path) -> None:
    """Send a run to the PC when pc_url is set in config.json. When the PC
    builds the media (writes_media_on_pc), the GIF settings go along as
    _meta.json - written first, sent last, so the PC knows how to build."""
    pc_url = cfg.get("pc_url")
    if not pc_url:
        return
    if writes_media_on_pc(cfg):
        write_meta(run_dir, cfg)
    if send_run(pc_url, run_dir):
        print(f"  delivered to PC: {pc_url}")
    else:
        print("  WARNING: PC delivery failed - the run is still saved locally")


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit("usage: python3 delivery.py <pc_url> <run_folder>\n"
                 "example: python3 delivery.py http://192.168.1.25:8080 shots/2026-12-08_215243")
    ok = send_run(sys.argv[1], Path(sys.argv[2]))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
