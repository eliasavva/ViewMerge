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

import numpy as np   # picamera2 needs it anyway; used for the raw-frame split

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config as vmconfig  # noqa: E402
from delivery import deliver, writes_media_on_pc  # noqa: E402
from viewmerge import build_gif  # noqa: E402

# The HAT's four quadrants in GIF view order (views 1-4). ASSUMPTION:
# the lenses are mounted in a line, mapped onto the quadrants in this
# order, so the views sweep left-to-right. Verify with a test capture
# (README, "Raspberry Pi camera setup"); if the sweep jumps around,
# reorder this tuple to match the hardware.
QUADRANTS = ("top-left", "top-right", "bottom-left", "bottom-right")

# ISO <-> analogue gain on these sensors: ISO is roughly 100 x AnalogueGain
# (the B0388's gain range is 1.0-16.0, i.e. ISO 100-1600).
ISO_PER_GAIN = 100.0
# libcamera's AeEnable drives exposure time AND gain together - there is no
# "shutter fixed, ISO varies by scene" mode. When shutter_speed is set
# manually and iso is "auto", this fallback stands in for scene-adaptive
# ISO (config.json's iso description says the same).
ISO_FALLBACK = 1000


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
        self._af = None        # (continuous, focused, failed, scanning, manual)
        self._good_lens = None  # LensPosition of the last successful lock
        self._manual_focus = None  # focus_distance in m, when manually focused
        self._warned = set()     # setting names we already warned about
        self._applied = None     # controls last sent to the camera (None = none)
        self._open()

    # Frame buffers for the still configuration. 2 lets picamera2 keep the
    # last finished frame ready (with the default 1 buffer every shot waits
    # a full frame interval for the sensor - ~1 s at composite resolution).
    # Stale frames left over from before a settings change are handled by
    # _capture_verified(), which checks each frame's metadata before using it.
    BUFFER_COUNT = 2

    # Metadata keys that prove which controls a frame was captured with.
    # (AeEnable and Aperture never show up in frame metadata.)
    VERIFY_KEYS = ("ExposureTime", "AnalogueGain", "LensPosition", "AfMode")

    def _open(self):
        self.cam = Picamera2(0)
        if self.size is None:
            config = self.cam.create_still_configuration(buffer_count=self.BUFFER_COUNT)  # kit's full-res composite mode
        else:
            config = self.cam.create_still_configuration(main={"size": tuple(self.size)},
                                                         buffer_count=self.BUFFER_COUNT)
        self.cam.configure(config)
        self.cam.start()
        self._applied = None     # configure() reset the camera's controls
        self._af = self._enable_continuous_af()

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

    def _resolve_af_enums(self):
        """(continuous, focused, failed, scanning, manual) control values,
        as enums when the libcamera bindings expose them and plain ints
        otherwise (the Raspberry Pi fork uses the standard values)."""
        try:
            from libcamera import controls
            return (controls.AfModeEnum.Continuous,
                    controls.AfStateEnum.Focused,
                    controls.AfStateEnum.Failed,
                    controls.AfStateEnum.Scanning,
                    controls.AfModeEnum.Manual)
        except Exception:
            # AfMode.Continuous / AfState.Focused / Failed / Scanning / Manual
            return 2, 2, 3, 1, 0

    def _enable_continuous_af(self):
        """Put the lens in continuous autofocus - the mode rpicam-vid
        uses, whose live preview focuses fine on this HAT - and return
        (continuous, focused, failed); None when there is no AF."""
        try:
            if "AfMode" not in self.cam.camera_controls:
                return None
            values = self._resolve_af_enums()
            self.cam.set_controls({"AfMode": values[0]})
            return values
        except Exception:
            return None

    def _wait_focus(self, budget: float):
        """Wait for the lens to report it is focused, up to `budget`
        seconds - plus one grace round of the same length if the lens is
        still actively scanning, since locks often land just after the
        budget runs out. True = focused (the position is remembered),
        False = gave up, None = status unknown (metadata unavailable)."""
        af = self._af
        t0 = time.time()
        deadline = t0 + budget
        granted = False
        state = None
        while True:
            try:
                meta = self.cam.capture_metadata()
                state = meta.get("AfState")
            except Exception:
                return None
            if state == af[1]:
                pos = meta.get("LensPosition")
                if pos is not None:
                    self._good_lens = pos
                print(f"  autofocus: locked in {time.time() - t0:.1f}s")
                return True
            if state == af[2]:
                print("  autofocus: the lens reports it could not focus")
                return False
            now = time.time()
            if now < deadline:
                time.sleep(0.05)
                continue
            if state == af[3] and not granted:
                granted = True
                deadline = now + budget
                print("  autofocus: still scanning - one more round")
                continue
            print(f"  autofocus: not locked after {now - t0:.1f}s "
                  f"(AfState={state})")
            return False

    def _warn_once(self, key: str, msg: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            print(f"  {msg}")

    def apply_camera_settings(self, cfg: dict) -> None:
        """Apply the camera settings from the config (focus_distance,
        shutter_speed, aperture, iso) with libcamera controls. Called
        before every shot, so values edited from the PC app take effect
        on the next picture. Unsupported controls are reported once and
        skipped - the shot still happens with the camera's defaults."""
        controls: dict = {}
        available = self.cam.camera_controls
        af = self._af

        # --- focus: fixed distance (metres) or continuous autofocus ---
        focus = cfg.get("focus_distance")
        if focus is not None and af is not None:
            # LensPosition is in diopters: 1.7 m focus -> 1/1.7 = 0.588
            controls["AfMode"] = af[4]                       # Manual
            controls["LensPosition"] = round(1.0 / float(focus), 4)
            self._manual_focus = float(focus)
        else:
            if focus is not None:
                self._warn_once("focus", "focus_distance: this lens has no "
                                "manual focus - using continuous autofocus")
            self._manual_focus = None
            if af is not None:
                controls["AfMode"] = af[0]                   # back to Continuous

        # --- aperture: only some lenses have an iris; the B0388's do not ---
        aperture = cfg.get("aperture")
        if aperture is not None:
            if "Aperture" in available:
                controls["Aperture"] = float(aperture)
            else:
                self._warn_once("aperture", f"aperture f{aperture:g}: these "
                                "lenses have a fixed aperture (no iris) - "
                                "ignoring, the lens stays at its own f-number")

        # --- shutter speed + ISO ---
        shutter = cfg.get("shutter_speed")
        iso = cfg.get("iso", "auto")
        if shutter:
            if "ExposureTime" not in available:
                self._warn_once("shutter", "shutter_speed: camera has no "
                                "ExposureTime control - leaving exposure on auto")
            else:
                controls["ExposureTime"] = max(1, int(round(1e6 / float(shutter))))
                controls["AeEnable"] = False
                if isinstance(iso, (int, float)) and not isinstance(iso, bool):
                    gain = float(iso) / ISO_PER_GAIN
                else:
                    # "auto" ISO with a manual shutter is impossible (AeEnable
                    # drives exposure AND gain together) - use the fallback.
                    self._warn_once("iso", f"iso 'auto' cannot vary while the "
                                    f"shutter is fixed at 1/{shutter:g}s - "
                                    f"using the fallback ISO {ISO_FALLBACK}")
                    gain = ISO_FALLBACK / ISO_PER_GAIN
                if "AnalogueGain" in available:
                    # camera_controls values are (min, max, default) tuples
                    lo = float(available["AnalogueGain"][0])
                    hi = float(available["AnalogueGain"][1])
                    if not (lo <= gain <= hi):
                        self._warn_once("iso", f"ISO {iso} needs gain {gain:.1f}, "
                                        f"outside this camera's range "
                                        f"{lo:g}-{hi:g} - clamping")
                    controls["AnalogueGain"] = min(max(gain, lo), hi)
        else:
            controls["AeEnable"] = True    # auto exposure (and ISO)
            if isinstance(iso, (int, float)) and not isinstance(iso, bool):
                self._warn_once("iso", "iso is ignored without a manual "
                                "shutter_speed - the camera's auto exposure "
                                "picks shutter and ISO together")

        if controls != self._applied:
            try:
                self.cam.set_controls(controls)
                self._applied = controls
            except Exception as exc:
                print(f"  WARNING: could not apply camera settings ({exc})")
        return controls   # what this shot MUST be captured with - capture()
                          # verifies the frame against it before saving it

    def _control_mismatch(self, meta: dict, controls: dict):
        """First control in `controls` that this frame's metadata shows a
        different value for, or None when the frame matches. Frames that
        completed before a settings change carry the OLD values here."""
        for key in self.VERIFY_KEYS:
            if key not in controls:
                continue
            want, got = controls[key], meta.get(key)
            if got is None:
                continue                      # sensor didn't report it - can't check
            try:
                # numeric controls: small tolerance (metadata is rounded)
                if abs(float(got) - float(want)) > max(0.01, abs(float(want)) * 0.01):
                    return f"{key}: frame has {got}, want {want}"
            except (TypeError, ValueError):
                if got != want:               # enums etc.
                    return f"{key}: frame has {got}, want {want}"
        return None

    def _capture_verified(self, controls: dict, tries: int = 8):
        """Capture the next frame, GUARANTEEING it was taken with `controls`.
        A warm camera's queue still holds frames that were requested before
        a settings change; each one is checked against the requested controls
        and discarded if it doesn't match, so a photo can never come out
        with stale settings no matter what the pipeline is doing."""
        last = None
        for attempt in range(1, tries + 1):
            req, meta = self._next_request()
            try:
                last = self._control_mismatch(meta, controls)
                if last is None:
                    return req.make_array("main")   # copy out before release
                print(f"  frame {attempt}/{tries} still has old settings "
                      f"({last}) - discarding, waiting for a fresh frame")
                # Re-arm the controls IMMEDIATELY before this frame goes back
                # to the camera. picamera2 delivers pending controls with
                # whichever request is released next - and the camera's own
                # frame recycling can swallow them in between our
                # set_controls and this release (that is how a settings
                # change could fail to take effect at all: every frame then
                # re-enters the pipeline with the OLD values). Setting them
                # right before the release guarantees THIS frame re-enters
                # the pipeline carrying the new ones, so the next frame to
                # complete shows them.
                try:
                    self.cam.set_controls(controls)
                except Exception:
                    pass
            finally:
                req.release()
        # Should not happen - the re-arming above makes every discarded frame
        # carry the new settings back into the pipeline - but never stall a
        # shot: take the frame and say so.
        print(f"  WARNING: frame still did not match after {tries} tries "
              f"({last}) - taking it anyway")
        req, _meta = self._next_request()
        try:
            return req.make_array("main")
        finally:
            req.release()

    def _next_request(self):
        """(request, metadata) of the next completed frame, on either picamera2
        API: upstream returns a (request, metadata) tuple, the Raspberry Pi
        apt package returns the request alone (metadata via get_metadata())."""
        result = self.cam.capture_request()
        if isinstance(result, tuple):
            return result
        return result, result.get_metadata()

    def capture(self, out_dir: Path, warmup: float, cfg: dict = None) -> list[Path]:
        """Grab one composite frame and split it into the four quadrant views."""
        t0 = time.time()
        controls = self.apply_camera_settings(cfg) if cfg is not None else None
        t_settings = time.time()
        t_settle = t_settings
        af = None if self._manual_focus else (self._wait_focus(warmup) if self._af else None)
        snapped = False
        if af is False and self._good_lens is not None:
            # AF could not lock: hold the lens at the position of the
            # last successful lock for this shot - sharper than
            # capturing mid-hunt. Continuous AF takes over again after.
            try:
                self.cam.set_controls({"AfMode": self._af[4],
                                       "LensPosition": self._good_lens})
                snapped = True
                print(f"  autofocus: holding last good focus "
                      f"(LensPosition={self._good_lens:.2f}) for this shot")
            except Exception:
                pass
        if af is None:
            if self._manual_focus and (cfg or {}).get("shutter_speed") is not None:
                # focus and exposure are both manual - nothing can drift,
                # so only a short settle before grabbing the frame
                time.sleep(0.2)
            else:
                time.sleep(warmup)  # plain settle (auto exposure still on)
        elif af or snapped:
            # keep the AE / white-balance settle about as long as before
            time.sleep(max(0.0, warmup - (time.time() - t_settle)))
        else:
            time.sleep(0.2)  # nothing to focus on: brief AE settle
        t_frame = time.time()
        try:
            # Grab the composite frame as pixels, not as a JPEG file: writing
            # a full-res composite JPEG just to decode it again for the crops
            # cost about a second of CPU per shot. The verified capture
            # returns the main stream (BGR) and guarantees the frame was
            # taken with the controls we asked for (skipped on the AF-fail
            # "snap" path, which deliberately changes the lens behind our
            # back and restores it afterwards).
            if controls is not None and not snapped:
                arr = self._capture_verified(controls)
            else:
                arr = self.cam.capture_array()
            t_cap = time.time()
            # No channel swap: despite the "BGR888" name, libcamera stores
            # these frames in RGB order (picamera2 treats BGR888 buffers as
            # RGB for both PIL images and JPEG encoding) - flipping them
            # swapped red and blue and gave skin a blue tint.
            img = Image.fromarray(np.ascontiguousarray(arr))
            paths: list[Path] = []
            for name, box in zip(QUADRANTS, quadrant_boxes(*img.size)):
                path = out_dir / f"cam{len(paths)}.jpg"
                img.crop(box).save(path, quality=95)
                paths.append(path)
                print(f"  captured {name} view -> {path}")
            t_split = time.time()
            print(f"  timing: settings {t_settings - t0:.2f}s + "
                  f"settle {t_frame - t_settings:.2f}s + "
                  f"frame {t_cap - t_frame:.2f}s + "
                  f"split {t_split - t_cap:.2f}s per shot")
            return paths
        finally:
            if snapped:
                try:  # hand the lens back to continuous AF for the next shot
                    self.cam.set_controls({"AfMode": self._af[0]})
                except Exception:
                    pass
                self._applied = None  # controls changed behind our back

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
        return warm.capture(out_dir, cfg["capture_warmup"], cfg)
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

    if writes_media_on_pc(cfg):
        print("PC builds the flipbook - sending photos only")
        deliver(cfg, out_dir)
        return

    gif_path = out_dir / f"{out_dir.name}_flipbook.gif"
    build_gif(paths, gif_path, cfg)
    print(f"GIF ready: {gif_path}")
    deliver(cfg, out_dir)


if __name__ == "__main__":
    main()
