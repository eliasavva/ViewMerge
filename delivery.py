#!/usr/bin/env python3
"""
delivery.py - send a finished run (photos + GIF) from the Pi to the PC.

Used automatically by camera_daemon.py and capture4.py whenever "pc_url"
is set in config.json. Can also resend a run by hand, e.g. when the PC
was off during a shot:

    python3 delivery.py http://192.168.1.25:8080 shots/2026-12-08_215243

Standard library only.
"""

import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ALLOWED = {".jpg", ".jpeg", ".png", ".gif", ".mp4"}


def send_run(pc_url: str, run_dir: Path, retries: int = 2, timeout: int = 15) -> bool:
    """Upload every file in run_dir to the PC receiver. True if all arrived."""
    pc_url = pc_url.rstrip("/")
    run_name = run_dir.name
    files = sorted(p for p in run_dir.iterdir() if p.is_file() and p.suffix.lower() in ALLOWED)
    if not files:
        print(f"  nothing to send in {run_dir}")
        return False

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
    """Send a run to the PC when pc_url is set in config.json."""
    pc_url = cfg.get("pc_url")
    if not pc_url:
        return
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
