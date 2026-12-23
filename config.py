#!/usr/bin/env python3
"""
config.py - shared settings for ViewMerge.

Every tunable default lives in config.json, next to this file: GIF speed,
resolutions, storage, GPIO pins. Command-line options override the config,
so you can hardcode your preferred values in one place and still tweak
per-run when needed.

Precedence:  command-line flag  >  config.json  >  built-in defaults

See the active values anytime:
    python viewmerge.py --show-config
"""

import json
import sys
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"

# Built-in fallbacks; config.json (when present) overrides these.
DEFAULTS = {
    # --- GIF output ---
    "duration": 0.5,
    "gif_width": None,
    "max_gif_width": None,
    "loop": 0,
    "order": "pingpong",
    "align_views": True,
    "align_max_shift": 0.30,
    "align_crop": True,
    "mp4": True,             # also write an H.264 MP4 next to each GIF

    # --- capture ---
    "capture_warmup": 0.7,
    "usb_warmup_frames": 15,
    "capture_size": None,
    "keep_camera_warm": True,   # daemon: keep the camera open between shots

    # --- camera settings (exposure / focus) ---
    "focus_distance": 1.7,      # metres; null = continuous autofocus
    "shutter_speed": 100,       # 1/N s (100 = 1/100 s); null = auto exposure
    "aperture": 8.0,            # f-number; null = leave the lens as it is
    "iso": "auto",              # "auto" or a number (100-1600 on the B0388)

    # --- storage ---
    "shots_dir": "shots",
    "keep_runs": 0,
    "pc_url": None,             # e.g. "http://192.168.1.25:8080"; null = don't send
    "pc_builds_media": True,    # true = the PC app builds the GIF/MP4; false = the Pi does
    "serve_port": 8091,         # Pi library server port for PC sync; 0 = disabled
    "allow_remote_delete": True,  # let the PC app delete runs on the Pi
    "allow_remote_config": True,  # let the PC app view/edit this file over the LAN

    # --- shutter button daemon ---
    "button_pin": 17,
    "led_pin": None,
}

# Plain-English explanation of every field. Written into config.json as the
# "_comments" block and printed by --show-config. Keys starting with "_"
# in config.json are documentation only and ignored at runtime.
DESCRIPTIONS = {
    "duration": "seconds each GIF frame is shown (smaller = faster)",
    "gif_width": "GIF width in pixels; null = use the camera's native resolution",
    "max_gif_width": "hard cap on GIF width in pixels; null = no cap",
    "loop": "how many times the GIF plays; 0 = loop forever",
    "order": "frame order: 'pingpong' (1-2-3-4-3-2, the default - the four lenses sit in a line) or 'linear' (1-2-3-4)",
    "align_views": "shift each camera view so the subject lines up across frames (looks like rotating around them); false = use the raw views",
    "align_max_shift": "alignment tolerance as a fraction of image width (e.g. 0.3 = 30%); a view needing a bigger shift is considered a mismatch and left unaligned",
    "align_crop": "crop frames to the region they all still cover (same aspect ratio, centred) so alignment doesn't leave a coloured bar on one edge; the GIF comes out slightly smaller; false = keep the bar and fill it with the edge colour",
    "mp4": "also write flipbook.mp4 (H.264) next to every GIF - full colour, no 256-colour limit, ~7x smaller, plays in browsers and phones; needs imageio-ffmpeg installed (pip install imageio-ffmpeg), the GIF is built either way",
    "capture_warmup": "seconds budgeted before the shot for autofocus to converge and exposure to settle; with focus_distance and shutter_speed set manually there is little left to settle, so a small value is fine",
    "usb_warmup_frames": "frames a USB webcam discards before the shot so exposure settles",
    "capture_size": "capture resolution of the HAT's composite frame as [width, height]; null = the kit's native composite (e.g. 4656x3496)",
    "keep_camera_warm": "daemon: keep the camera open between shots so a button press captures straight away (no re-init per shot); false = re-open the camera for every shot",
    "focus_distance": "focus distance in metres (e.g. 1.7 = fixed focus at 1.7 m); null = continuous autofocus. The B0388's lenses are motorised, so this is a real manual focus point",
    "shutter_speed": "shutter speed as 1/N of a second (e.g. 100 = 1/100 s); null = let the camera pick (auto exposure). Note: with a manual shutter the camera cannot vary ISO by itself (AeEnable drives exposure AND gain together), so iso 'auto' falls back to a fixed 1000",
    "aperture": "f-number (e.g. 8.0 = f8); null = leave the lens alone. The B0388's M12 lenses have a FIXED aperture (~f1.8-f2.4, no iris) - libcamera has no Aperture control for them, so this setting is ignored with a warning",
    "iso": "'auto' or a number: camera sensitivity (e.g. 1000). Applied as analogue gain (ISO is roughly 100 x gain on these sensors, gain range 1-16, so 1000 = gain 10). With a manual shutter_speed, 'auto' means a fixed fallback of 1000 - libcamera cannot keep the shutter fixed and vary ISO",
    "shots_dir": "folder where each run's photos and GIF are stored",
    "keep_runs": "keep only the newest N runs in shots_dir; 0 = keep everything",
    "pc_url": "address of the desktop receiver, e.g. 'http://192.168.1.25:8080'; null = keep everything on the Pi",
    "pc_builds_media": "true = the Pi sends just the photos and the desktop app builds the GIF/MP4 (fast on the Pi); false = the Pi builds the flipbook itself before sending. Only applies when pc_url is set",
    "serve_port": "port for the Pi's library server the PC fetches runs from; 0 = disabled",
    "allow_remote_delete": "let the PC app delete runs from the Pi's storage; false = deletes only affect the PC",
    "allow_remote_config": "let the PC app view and edit this file over the LAN; false = settings only change on the Pi itself",
    "button_pin": "GPIO pin number the shutter button is wired to",
    "led_pin": "GPIO pin for an activity LED; null = no LED",
}


def load_config() -> dict:
    """Defaults merged with config.json (file wins). Creates the file if missing."""
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            sys.exit(f"{CONFIG_PATH.name} is not valid JSON: {exc}")
        if not isinstance(user, dict):
            sys.exit(f"{CONFIG_PATH.name} must contain a JSON object")
        user = {k: v for k, v in user.items() if not str(k).startswith("_")}
        unknown = sorted(set(user) - set(DEFAULTS))
        if unknown:
            print(f"warning: {CONFIG_PATH.name}: ignoring unknown key(s): {', '.join(unknown)}")
        cfg.update({k: v for k, v in user.items() if k in DEFAULTS})
    else:
        save_config(cfg)
        print(f"Created {CONFIG_PATH.name} with default values - edit it to change settings.")
    return cfg


def save_config(cfg: dict) -> None:
    """Write config.json, with the _comments block explaining every field."""
    out = {"_comments": DESCRIPTIONS, **cfg}
    CONFIG_PATH.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")


def apply_overrides(cfg: dict, **overrides) -> dict:
    """Command-line values override the config - but only when actually given."""
    cfg = dict(cfg)
    for key, value in overrides.items():
        if value is not None:
            cfg[key] = value
    return cfg


def clamp_gif_width(native_width: int, cfg: dict) -> int:
    """Final GIF width: gif_width setting, clamped by max_gif_width."""
    width = cfg["gif_width"] or native_width
    cap = cfg["max_gif_width"]
    if cap and width > cap:
        width = int(cap)
    return width


def summarize(cfg: dict) -> str:
    """One-line summary of the settings in effect."""
    width = cfg["gif_width"] or "native"
    return (f"duration={cfg['duration']}s  gif_width={width}  "
            f"max_gif_width={cfg['max_gif_width']}  order={cfg['order']}  loop={cfg['loop']}")


def add_show_config_flag(ap) -> None:
    ap.add_argument("--show-config", action="store_true",
                    help="print the active settings and exit")


def show_config() -> None:
    cfg = load_config()
    print(f"Active settings from {CONFIG_PATH}:\n")
    for key, value in cfg.items():
        desc = DESCRIPTIONS.get(key, "")
        suffix = f"   # {desc}" if desc else ""
        print(f"  {key:<20} = {value!r}{suffix}")
