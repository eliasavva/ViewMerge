#!/usr/bin/env python3
"""
capture_usb4.py - USB webcam capture script for ViewMerge.

Grabs one still from each of up to 4 USB webcams (works on Windows,
Linux, and Raspberry Pi), then builds a GIF with viewmerge.py.

Run anywhere OpenCV is installed:
    python capture_usb4.py                # capture 4 photos + make <run>_flipbook.gif
    python capture_usb4.py --no-gif       # just save the photos
    python capture_usb4.py --list         # show which camera indices exist
    python capture_usb4.py --show-config  # show the active settings

Defaults (speed, resolution, storage) come from config.json; command-line
options override it.

Requires:  pip install opencv-python
"""

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import cv2
except ImportError:
    sys.exit(
        "OpenCV is not installed.\n"
        "    pip install opencv-python"
    )

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config as vmconfig  # noqa: E402
from viewmerge import build_gif  # noqa: E402

MAX_CAMERAS = 4


def _backend() -> int:
    """Pick the most reliable capture backend per platform."""
    if sys.platform.startswith("linux"):
        return cv2.CAP_V4L2
    if sys.platform == "win32":
        return cv2.CAP_DSHOW
    return cv2.CAP_ANY


def detect_camera_count() -> int:
    """Count available webcams by probing indices 0..MAX_CAMERAS-1."""
    count = 0
    for index in range(MAX_CAMERAS):
        cap = cv2.VideoCapture(index, _backend())
        if cap.isOpened():
            cap.release()
            count += 1
        else:
            break
    return count


def capture_all(out_dir: Path, cfg: dict) -> list[Path]:
    """Capture one still per webcam, in order. Returns saved file paths."""
    warmup_frames = cfg["usb_warmup_frames"]
    size = tuple(cfg["capture_size"]) if cfg["capture_size"] else None

    paths: list[Path] = []
    for index in range(MAX_CAMERAS):
        cap = cv2.VideoCapture(index, _backend())
        if not cap.isOpened():
            print(f"  WARNING: camera {index} could not be opened - stopping")
            break
        if size is not None:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, size[0])
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, size[1])
        # Warm-up: discard some frames so auto-exposure / white balance settle.
        for _ in range(warmup_frames):
            cap.read()
        ok, frame = cap.read()
        cap.release()
        if not ok or frame is None:
            print(f"  WARNING: camera {index} returned no frame - stopping")
            break
        path = out_dir / f"cam{index}.jpg"
        cv2.imwrite(str(path), frame)
        paths.append(path)
        print(f"  captured camera {index} -> {path}")
    return paths


def main() -> None:
    ap = argparse.ArgumentParser(description="Capture 4 USB webcam stills and build a GIF.")
    ap.add_argument("--no-gif", action="store_true", help="only save the photos, skip GIF creation")
    ap.add_argument("--list", action="store_true", help="list available camera indices and exit")
    ap.add_argument("-d", "--duration", type=float, default=None, help="GIF: seconds per frame (config: duration)")
    ap.add_argument("-W", "--width", type=int, default=None, help="GIF: width in px (config: gif_width)")
    ap.add_argument("-l", "--loop", type=int, default=None, help="GIF: loop count (config: loop)")
    ap.add_argument("--order", choices=["pingpong", "linear"], default=None, help="GIF frame order (config: order)")
    ap.add_argument("--warmup", type=int, default=None, help="frames discarded per camera (config: usb_warmup_frames)")
    ap.add_argument("--size", type=int, nargs=2, metavar=("W", "H"), default=None,
                    help="capture resolution (config: capture_size; default webcam native)")
    vmconfig.add_show_config_flag(ap)
    args = ap.parse_args()

    if args.show_config:
        vmconfig.show_config()
        return

    cfg = vmconfig.apply_overrides(
        vmconfig.load_config(),
        duration=args.duration,
        gif_width=args.width,
        loop=args.loop,
        order=args.order,
        usb_warmup_frames=args.warmup,
        capture_size=args.size,
    )
    print(f"Settings ({vmconfig.CONFIG_PATH.name}): {vmconfig.summarize(cfg)}")

    n = detect_camera_count()

    if args.list:
        if n == 0:
            print("No webcams found.")
        else:
            print(f"Found {n} webcam(s): indices 0..{n - 1}")
        return

    if n == 0:
        sys.exit(
            "No webcams found.\n"
            "Check that cameras are plugged in and not in use by another app.\n"
            "Debug with: python capture_usb4.py --list"
        )
    print(f"Found {n} camera(s).")

    out_dir = Path(cfg["shots_dir"]) / datetime.now().strftime("%Y-%m-%d_%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    paths = capture_all(out_dir, cfg)
    print(f"Captured {len(paths)} photo(s) in {time.time() - t0:.1f}s -> {out_dir}")

    if len(paths) < 2:
        sys.exit("Need at least 2 photos for a GIF - nothing to do.")

    if args.no_gif:
        return

    gif_path = out_dir / f"{out_dir.name}_flipbook.gif"
    build_gif(paths, gif_path, cfg)
    print(f"GIF ready: {gif_path}")


if __name__ == "__main__":
    main()
