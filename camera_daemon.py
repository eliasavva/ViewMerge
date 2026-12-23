#!/usr/bin/env python3
"""
camera_daemon.py - run ViewMerge like a real camera on a Raspberry Pi.

One press of a physical shutter button = one "picture": the synchronized
quad camera HAT captures a single composite frame, which is split into its
four lens views and merged into one ping-pong GIF (+ MP4 when the "mp4"
setting is on), stored in shots/. With "pc_builds_media" on and a PC
receiver set ("pc_url"), the Pi skips the GIF/MP4 entirely: it sends the
photos plus "_meta.json" (the GIF settings) and the desktop app builds the
flipbook from them. A "Take picture" button in the PC app (or POST
/capture) triggers the same shot over the LAN.

By default the camera stays open between shots ("keep_camera_warm"), so a
press captures straight away - no re-initialisation per shot.

Wiring (no resistors needed for the button - internal pull-up is used):
    Shutter button: one leg to GPIO 17 (pin 11), other leg to GND (pin 39)
    Optional LED:   anode (long leg) through a 220-330 ohm resistor to
                    GPIO 27 (pin 13), cathode (short leg) to GND

Defaults (speed, resolution, storage, pins) come from config.json;
command-line options override it. Settings edited from the desktop app
("Pi settings" dialog) are re-read before every shot, so they take
effect on the next picture without a restart.

Setup on the Raspberry Pi (Raspberry Pi OS):
    sudo apt install python3-picamera2 python3-gpiozero python3-pil
    pip install imageio-ffmpeg   # for the flipbook.mp4 output (config: "mp4")
    mkdir -p ~/viewmerge    # copy viewmerge.py, capture4.py, camera_daemon.py,
                            # config.py, config.json, delivery.py,
                            # pi_server.py, discovery.py here
    python3 camera_daemon.py    # test it, then install as a boot service (README.md)

Run options:
    python3 camera_daemon.py --show-config   # see the active values
    python3 camera_daemon.py --pin 17 --led 27
    python3 camera_daemon.py --keep 200      # optional: cap the Pi's storage
                                             # to the newest 200 runs (default
                                             # 0 = keep everything)
"""

import argparse
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

try:
    from gpiozero import Button, LED
except ImportError:
    sys.exit("gpiozero is not installed. On a Raspberry Pi:  sudo apt install python3-gpiozero")

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config as vmconfig  # noqa: E402
from capture4 import WarmCamera, capture_all  # noqa: E402
from delivery import deliver, writes_media_on_pc  # noqa: E402
from viewmerge import build_gif  # noqa: E402


def prune_old_shots(shots_dir: Path, keep: int) -> None:
    """Delete the oldest run folders so only the newest `keep` remain."""
    if keep <= 0:
        return
    runs = sorted(d for d in shots_dir.iterdir() if d.is_dir())
    for old in runs[: max(0, len(runs) - keep)]:
        shutil.rmtree(old, ignore_errors=True)
        print(f"  pruned old run: {old.name}")


def sync_warm_camera(cfg: dict, warm):
    """Match the kept-warm camera to the keep_camera_warm setting. Called at
    startup and before every shot (the config is re-read per shot, so the
    setting can be toggled without a restart)."""
    if cfg.get("keep_camera_warm", True):
        if warm is None:
            try:
                return WarmCamera(cfg["capture_size"])
            except Exception as exc:
                print(f"  WARNING: could not open the camera ({exc})")
        return warm
    if warm is not None:
        warm.close()
    return None


def take_picture(cfg: dict, shots_dir: Path, led, warm) -> None:
    """Capture every camera, merge into a GIF, store, tidy up."""
    out_dir = shots_dir / datetime.now().strftime("%Y-%m-%d_%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    if led is not None:
        led.on()  # "exposure" indicator while capturing
    t0 = time.time()
    try:
        if warm is not None:
            warm.set_size(cfg["capture_size"])  # no-op unless capture_size changed
            paths = warm.capture(out_dir, cfg["capture_warmup"], cfg)
        else:
            paths = capture_all(out_dir, cfg)
    except Exception as exc:
        print(f"  WARNING: capture failed ({exc})")
        paths = []
        if warm is not None:
            try:
                warm.recover()  # restart the pipeline so the next shot can work
            except Exception:
                pass
    finally:
        if led is not None:
            led.off()
    print(f"  captured {len(paths)} photo(s) in {time.time() - t0:.1f}s")

    if len(paths) < 2:
        print("  ERROR: fewer than 2 photos - no GIF made. Ready for next shot.")
        return

    if writes_media_on_pc(cfg):
        # the PC app builds the flipbook from the photos (+ _meta.json)
        print("  PC builds the flipbook - sending photos only")
    else:
        gif_path = out_dir / f"{out_dir.name}_flipbook.gif"
        build_gif(paths, gif_path, cfg)
        print(f"  saved: {gif_path}")
    deliver(cfg, out_dir)
    prune_old_shots(shots_dir, cfg["keep_runs"])


def main() -> None:
    ap = argparse.ArgumentParser(description="ViewMerge shutter-button camera daemon (Raspberry Pi).")
    ap.add_argument("--pin", type=int, default=None, help="GPIO pin for the shutter button (config: button_pin)")
    ap.add_argument("--led", type=int, default=None, help="GPIO pin for an activity LED (config: led_pin)")
    ap.add_argument("--shots-dir", default=None, help="where runs are stored (config: shots_dir)")
    ap.add_argument("--keep", type=int, default=None, help="keep newest N runs (config: keep_runs)")
    ap.add_argument("-d", "--duration", type=float, default=None, help="GIF: seconds per frame (config: duration)")
    ap.add_argument("-W", "--width", type=int, default=None, help="GIF: width in px (config: gif_width)")
    ap.add_argument("-l", "--loop", type=int, default=None, help="GIF: loop count (config: loop)")
    ap.add_argument("--order", choices=["pingpong", "linear"], default=None, help="GIF frame order (config: order)")
    ap.add_argument("--warmup", type=float, default=None, help="camera settle time in s (config: capture_warmup)")
    ap.add_argument("--size", type=int, nargs=2, metavar=("W", "H"), default=None,
                    help="capture resolution (config: capture_size; default sensor native)")
    vmconfig.add_show_config_flag(ap)
    args = ap.parse_args()

    if args.show_config:
        vmconfig.show_config()
        return

    overrides = dict(
        duration=args.duration,
        gif_width=args.width,
        loop=args.loop,
        order=args.order,
        capture_warmup=args.warmup,
        capture_size=args.size,
        shots_dir=args.shots_dir,
        keep_runs=args.keep,
        button_pin=args.pin,
        led_pin=args.led,
    )
    cfg = vmconfig.apply_overrides(vmconfig.load_config(), **overrides)

    shots_dir = Path(cfg["shots_dir"])
    shots_dir.mkdir(parents=True, exist_ok=True)

    # one shared "shutter" signal: the physical button and POST /capture
    # (from the PC app) both set it; the main loop below waits for it
    shot = threading.Event()

    def remote_capture():
        """Trigger used by the library server's POST /capture. Returns
        True when a shot was already queued/in progress."""
        if shot.is_set():
            return True
        shot.set()
        return False

    if cfg.get("serve_port"):
        from pi_server import local_ip, start_server, start_discovery
        if start_server(shots_dir, cfg["serve_port"],
                        allow_delete=bool(cfg.get("allow_remote_delete", True)),
                        allow_config=bool(cfg.get("allow_remote_config", True)),
                        on_capture=remote_capture):
            print(f"PC sync: library server at http://{local_ip()}:{cfg['serve_port']}")
            print("  the PC app can also shoot remotely (POST /capture)")
            start_discovery(cfg["serve_port"])
            print("  auto-pairing: the PC app finds this Pi by itself on the LAN")

    button = Button(cfg["button_pin"], pull_up=True, bounce_time=0.3)

    def watch_button():
        """Forward physical button presses onto the shared shutter signal."""
        while True:
            button.wait_for_press()
            shot.set()

    threading.Thread(target=watch_button, daemon=True,
                     name="vm-shutter-button").start()

    led = LED(cfg["led_pin"]) if cfg["led_pin"] is not None else None
    warm = sync_warm_camera(cfg, None)

    print(f"Settings ({vmconfig.CONFIG_PATH.name}): {vmconfig.summarize(cfg)}")
    print(f"ViewMerge camera ready - press the button on GPIO {cfg['button_pin']} "
          "or POST /capture to take a picture.")
    print(f"Storing runs in: {shots_dir.resolve()}   (Ctrl+C to quit)")

    def fresh_config():
        """Re-read config.json before every shot: settings edited from the
        PC app take effect on the next picture, no restart needed. A broken
        file never kills the daemon - the last good settings stay in use."""
        try:
            return vmconfig.apply_overrides(vmconfig.load_config(), **overrides)
        except (Exception, SystemExit) as exc:
            print(f"  (config reload failed, keeping current settings: {exc})")
            return None

    try:
        while True:
            shot.wait()
            shot.clear()
            print(f"[{datetime.now():%H:%M:%S}] Shutter pressed - capturing...")
            new_cfg = fresh_config()
            if new_cfg is not None:
                cfg = new_cfg
                shots_dir = Path(cfg["shots_dir"])
                shots_dir.mkdir(parents=True, exist_ok=True)
            warm = sync_warm_camera(cfg, warm)
            take_picture(cfg, shots_dir, led, warm)
            print("Ready.")
    except KeyboardInterrupt:
        if warm is not None:
            warm.close()
        print("Bye.")


if __name__ == "__main__":
    main()
