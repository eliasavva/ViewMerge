#!/usr/bin/env python3
"""
capture4.py - Raspberry Pi capture script for ViewMerge.

Captures one still from the synchronized quad camera HAT - it combines its
four lenses into a single 2x2 composite frame (4656 x 3496, each lens
2328 x 1748) - splits that frame into the four quadrant views
(top-left, top-right, bottom-left, bottom-right), then builds a ping-pong
GIF with viewmerge.py: the four lenses are mounted in a line, so the
default order (1-2-3-4-3-2) sweeps the viewpoint back and forth across
the line.

The four lenses are synchronised in pairs (views 1-2 and views 3-4 each
capture at the same instant; the second pair comes one frame behind the
first, per Arducam's B0388 spec). The HAT shows up as ONE camera on the
Pi's single CSI port (no mux board needed - a Pi 4B is enough).

Run on the Raspberry Pi (Raspberry Pi OS with picamera2):
    python3 capture4.py                  # capture 4 photos + make <run>_flipbook.gif
    python3 capture4.py --no-gif         # just save the photos
    python3 capture4.py --show-config    # show the active settings

Defaults (speed, resolution, storage) come from config.json; command-line
options override it.

Setup: enable the HAT (Arducam B0388: camera_auto_detect=0 and
dtoverlay=imx519 in /boot/firmware/config.txt), reboot, then check that
it is seen as one camera: rpicam-still --list-cameras

Requires: sudo apt install python3-picamera2 python3-pil
"""

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    from picamera2 import Picamera2
except ImportError:
    sys.exit(
        "picamera2 is not installed.\n"
        "This script must run on a Raspberry Pi with Raspberry Pi OS:\n"
        "    sudo apt install python3-picamera2"
    )

try:
    from PIL import Image
except ImportError:
    sys.exit("Pillow is required:  sudo apt install python3-pil")

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config as vmconfig  # noqa: E402
from delivery import deliver  # noqa: E402
from viewmerge import build_gif  # noqa: E402

# The HAT's four quadrants in GIF view order (views 1-4). ASSUMPTION:
# the lenses are mounted in a line, mapped onto the quadrants in this
# order, so the views sweep left-to-right. Verify with a test capture
# (README, "Raspberry Pi camera setup"); if the sweep jumps around,
# reorder this tuple to match the hardware.
QUADRANTS = ("top-left", "top-right", "bottom-left", "bottom-right")


def quadrant_boxes(width: int, height: int) -> list[tuple[int, int, int, int]]:
    """Crop boxes of the four quadrants of a width x height composite frame.

    Each quadrant is half the frame's width and height, so this also works
    for a capture_size override or any other composite resolution (on odd
    sizes the right/bottom views pick up the extra pixel).
    """
    mid_x, mid_y = width // 2, height // 2
    return [
        (0, 0, mid_x, mid_y),           # top-left
        (mid_x, 0, width, mid_y),       # top-right
        (0, mid_y, mid_x, height),      # bottom-left
        (mid_x, mid_y, width, height),  # bottom-right
    ]


def camera_available() -> bool:
    """Check that the HAT shows up as camera 0."""
    try:
        cam = Picamera2(0)
        cam.close()
        return True
    except Exception:
        return False


class WarmCamera:
    """The HAT camera, opened once and left running.

    Keeping the pipeline alive between shots skips the re-init per capture
    and keeps exposure / white balance settled, so the daemon can fire
    straight away on a button press.
    """

    def __init__(self, capture_size):
        self.size = list(capture_size) if capture_size else None
        self.cam = None
        self._open()

    def _open(self):
        self.cam = Picamera2(0)
        if self.size is None:
            config = self.cam.create_still_configuration()  # kit's full-res composite mode
        else:
            config = self.cam.create_still_configuration(main={"size": tuple(self.size)})
        self.cam.configure(config)
        self.cam.start()

    def _close(self):
        for step in (self.cam.stop, self.cam.close):
            try:
                step()
            except Exception:
                pass

    def set_size(self, capture_size):
        """Reconfigure for a new capture_size (config changed between shots)."""
        size = list(capture_size) if capture_size else None
        if size != self.size:
            self._close()
            self.size = size
            self._open()

    def _autofocus(self, budget: float):
        """Focus the lens before a shot, and wait for it.
        picamera2 never touches autofocus on its own - without this the
        lens stays wherever it was and the photos come out soft (live
        preview looks fine because rpicam-vid runs continuous AF).
        First try one single-shot cycle; if that fails or runs out of
        budget, hand over to continuous AF - the mode the HAT's live
        video focuses fine with - for another budget. Returns True when
        the lens reports focus, False when neither sweep locked, None
        when this camera exposes no autofocus at all."""
        try:
            if "AfMode" not in self.cam.camera_controls:
                return None
            from libcamera import controls
            single = controls.AfModeEnum.Autofocus
            continuous = controls.AfModeEnum.Continuous
            manual = controls.AfModeEnum.Manual
            trigger = controls.AfTriggerEnum.Start
            focused = controls.AfStateEnum.Focused
            failed = controls.AfStateEnum.Failed
        except Exception:
            # no python enums (old libcamera bindings): the values from
            # Arducam's B0388 docs for the Raspberry Pi's libcamera fork
            single, continuous, manual = 1, 2, 0
            trigger, focused, failed = 0, 2, 3

        def current_state():
            try:
                return self.cam.capture_metadata().get("AfState")
            except Exception:
                return None

        def wait_for(states, deadline):
            """Poll until AfState is in `states`; the deadline's state
            is returned when time runs out."""
            while time.time() < deadline:
                s = current_state()
                if s is None:
                    return None
                if s in states:
                    return s
                time.sleep(0.05)
            return current_state()

        t0 = time.time()
        try:
            self.cam.set_controls({"AfMode": single, "AfTrigger": trigger})
        except Exception as exc:
            print(f"  autofocus unavailable ({exc})")
            return None
        s = wait_for((focused, failed), t0 + budget)
        if s == focused:
            print(f"  autofocus: focused in {time.time() - t0:.1f}s")
            return True
        print(f"  autofocus: single sweep did not lock (AfState={s})"
              " - trying continuous AF")
        try:
            self.cam.set_controls({"AfMode": continuous})
        except Exception:
            return False
        s = wait_for((focused,), time.time() + budget)
        try:
            # park the lens (stop it hunting while the camera waits warm)
            self.cam.set_controls({"AfMode": manual})
        except Exception:
            pass
        if s == focused:
            print(f"  autofocus: focused (continuous) in {time.time() - t0:.1f}s")
            return True
        print(f"  autofocus: not converged (AfState={s}) - capturing anyway")
        return False

    def capture(self, out_dir: Path, warmup: float) -> list[Path]:
        """Grab one composite frame and split it into the four quadrant views."""
        t_settle = time.time()
        af = self._autofocus(warmup)
        if af is None:
            time.sleep(warmup)  # no autofocus control: plain settle time
        elif af:
            # keep the AE / white-balance settle about as long as before
            time.sleep(max(0.0, warmup - (time.time() - t_settle)))
        else:
            time.sleep(0.2)  # AF spent its budget: brief AE settle
        composite = out_dir / "_composite.jpg"  # temp: the HAT's full 2x2 frame
        try:
            self.cam.capture_file(str(composite))
            # Split with Pillow: decode the composite JPEG once, crop the four
            # quadrants, re-encode at high quality. The temp composite is
            # removed again - a run folder always holds exactly the 4 views.
            img = Image.open(composite)
            img.load()
            paths: list[Path] = []
            for name, box in zip(QUADRANTS, quadrant_boxes(*img.size)):
                path = out_dir / f"cam{len(paths)}.jpg"
                img.crop(box).save(path, quality=95)
                paths.append(path)
                print(f"  captured {name} view -> {path}")
            return paths
        finally:
            composite.unlink(missing_ok=True)

    def recover(self):
        """Restart the pipeline after a failed capture."""
        self._close()
        self._open()

    def close(self):
        self._close()
        self.cam = None


def capture_all(out_dir: Path, cfg: dict) -> list[Path]:
    """Capture one composite frame from the HAT and split it into the four
    quadrant views. Returns the saved file paths, in view order."""
    warm = WarmCamera(cfg["capture_size"])
    try:
        return warm.capture(out_dir, cfg["capture_warmup"])
    finally:
        warm.close()


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Capture the quad camera HAT's composite frame, split it into 4 views, build a ping-pong GIF.")
    ap.add_argument("--no-gif", action="store_true", help="only save the photos, skip GIF creation")
    ap.add_argument("-d", "--duration", type=float, default=None, help="GIF: seconds per frame (config: duration)")
    ap.add_argument("-W", "--width", type=int, default=None, help="GIF: width in px (config: gif_width)")
    ap.add_argument("-l", "--loop", type=int, default=None, help="GIF: loop count (config: loop)")
    ap.add_argument("--order", choices=["pingpong", "linear"], default=None, help="GIF frame order (config: order)")
    ap.add_argument("--warmup", type=float, default=None, help="camera settle time in s (config: capture_warmup)")
    ap.add_argument("--size", type=int, nargs=2, metavar=("W", "H"), default=None,
                    help="composite-frame resolution (config: capture_size; default the kit's native composite)")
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
        capture_warmup=args.warmup,
        capture_size=args.size,
    )
    print(f"Settings ({vmconfig.CONFIG_PATH.name}): {vmconfig.summarize(cfg)}")

    if not camera_available():
        sys.exit(
            "No camera found.\n"
            "Check the HAT's ribbon cable, and that its device-tree overlay is\n"
            "enabled in /boot/firmware/config.txt. Debug with: rpicam-still --list-cameras"
        )
    print("Found the quad camera HAT (camera 0).")

    out_dir = Path(cfg["shots_dir"]) / datetime.now().strftime("%Y-%m-%d_%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    try:
        paths = capture_all(out_dir, cfg)
    except Exception as exc:
        print(f"  WARNING: capture failed ({exc})")
        paths = []
    print(f"Captured {len(paths)} photo(s) in {time.time() - t0:.1f}s -> {out_dir}")

    if len(paths) < 2:
        sys.exit("Need at least 2 photos for a GIF - nothing to do.")

    if args.no_gif:
        deliver(cfg, out_dir)
        return

    gif_path = out_dir / f"{out_dir.name}_flipbook.gif"
    build_gif(paths, gif_path, cfg)
    print(f"GIF ready: {gif_path}")
    deliver(cfg, out_dir)


if __name__ == "__main__":
    main()
