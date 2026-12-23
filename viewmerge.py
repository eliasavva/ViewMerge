#!/usr/bin/env python3
"""
ViewMerge - builds an animated GIF that ping-pongs back and forth
between 4 (or more) camera images.

Usage:
    python viewmerge.py cam1.jpg cam2.jpg cam3.jpg cam4.jpg
    python viewmerge.py *.jpg -o flipbook.gif -d 0.4
    python viewmerge.py --show-config

Defaults come from config.json (same folder); command-line options
override it. Requires Pillow:  pip install pillow
"""

# Lazy annotations: the "X | None" syntax used below needs Python 3.10+
# when evaluated eagerly; this keeps the file runnable on Python 3.9.
from __future__ import annotations

import argparse
import sys
from pathlib import Path

try:
    from PIL import Image, ImageOps
except ImportError:
    sys.exit("Pillow is required:  pip install pillow")

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config as vmconfig  # noqa: E402


def pingpong_indices(n: int) -> list[int]:
    """Frame order for a smooth back-and-forth cycle.

    For 4 images: 0,1,2,3,2,1  (then the cycle restarts at 0 -
    no duplicated frames at the seam).
    """
    if n <= 1:
        return [0]
    return list(range(n)) + list(range(n - 2, 0, -1))


def load_frame(path: Path, size: tuple[int, int] | None) -> Image.Image:
    """Open an image, convert to RGB, and fit it to the target size."""
    img = Image.open(path)
    img.load()
    # Phones/cameras store rotation in EXIF; without this a portrait shot
    # comes out sideways. No-op for images without an orientation tag
    # (e.g. anything picamera2 writes).
    img = ImageOps.exif_transpose(img)
    img = img.convert("RGB")
    if size is not None and img.size != size:
        # Center-crop to the target aspect ratio first, so images from
        # different lenses/sensors don't get stretched out of shape.
        target_ratio = size[0] / size[1]
        img_ratio = img.width / img.height
        if img_ratio > target_ratio:
            new_w = round(img.height * target_ratio)
            left = (img.width - new_w) // 2
            img = img.crop((left, 0, left + new_w, img.height))
        elif img_ratio < target_ratio:
            new_h = round(img.width / target_ratio)
            top = (img.height - new_h) // 2
            img = img.crop((0, top, img.width, top + new_h))
        img = img.resize(size, Image.LANCZOS)
    return img


# --- view alignment -------------------------------------------------------
# The four cameras see the subject from slightly different positions, so a
# plain flip-book makes the subject "jump" around between frames. Aligning
# every view to the first one (estimating the pixel shift with phase
# correlation and warping) makes the subject sit still while the viewpoint
# sweeps past it.

ALIGN_WORK_SIZE = 256          # correlations are estimated on this downscaled size
ALIGN_MAX_FRACTION = 0.30      # refuse "matches" bigger than this (wrong pairing)


def _to_gray_array(img: Image.Image):
    """Grayscale float array of img downscaled to ALIGN_WORK_SIZE (numpy)."""
    import numpy as np
    g = img.convert("L")
    scale = ALIGN_WORK_SIZE / max(g.size)
    if scale < 1.0:
        g = g.resize((max(1, round(g.width * scale)),
                      max(1, round(g.height * scale))), Image.BILINEAR)
    return np.asarray(g, dtype=np.float32), 1.0 / scale


def _corr_peak(a, b, win):
    """Normalised phase correlation of two same-shape arrays.

    Returns (sx, sy, peak): the signed integer peak position in work
    coordinates (the *negative* of b's offset relative to a) and the peak
    height. Sub-pixel accuracy comes from a parabola through the peak.
    """
    import numpy as np
    cross = np.fft.rfft2(a * win) * np.conj(np.fft.rfft2(b * win))
    mag = np.abs(cross)
    mag[mag < 1e-9] = 1e-9
    corr = np.fft.irfft2(cross / mag, s=a.shape)

    py, px = np.unravel_index(np.argmax(corr), corr.shape)
    # peak coordinates > half mean a negative (wrapped) shift
    sy = py - a.shape[0] if py > a.shape[0] // 2 else py
    sx = px - a.shape[1] if px > a.shape[1] // 2 else px

    # sub-pixel refinement along each axis (neighbours wrap around, the
    # correlation is periodic - using the peak itself at the borders would
    # bias the result by half a pixel)
    def refine(values, idx):
        n = len(values)
        y0 = values[(idx - 1) % n]
        y2 = values[(idx + 1) % n]
        denom = y0 - 2.0 * values[idx] + y2
        if denom == 0:
            return float(idx)
        return float(idx) + 0.5 * (y0 - y2) / denom

    ry = refine(corr[:, px], py) - (a.shape[0] if py > a.shape[0] // 2 else 0)
    rx = refine(corr[py, :], px) - (a.shape[1] if px > a.shape[1] // 2 else 0)

    # sanity: with a normalised cross-spectrum a real match peaks around
    # 0.5-1.0; unrelated images peak far lower. (The irfft divides by the
    # sample count, so the peak is O(1), not O(array size).)
    peak = corr[sy % a.shape[0], sx % a.shape[1]]
    if peak < max(0.08, 30.0 * float(corr.mean())):
        return None
    return -sx, -sy, peak


def _estimate_shift(ref: Image.Image, img: Image.Image):
    """Global pixel shift (dx, dy): where img's dominant structure sits
    relative to ref's, or None if the frames don't correlate at all.

    Hann window over the whole frame - images have hard edges, which smear
    the correlation peak.
    """
    try:
        import numpy as np
    except ImportError:
        return None
    a, inv_a = _to_gray_array(ref)
    b, _ = _to_gray_array(img)
    if a.shape != b.shape:
        return None
    win = np.hanning(a.shape[0])[:, None] * np.hanning(a.shape[1])[None, :]
    peak = _corr_peak(a, b, win)
    if peak is None:
        return None
    sx, sy, _ = peak
    # flip: the returned value is "where img's content is relative to ref's"
    return sx * inv_a, sy * inv_a


def _edge_fill_color(img: Image.Image) -> tuple[int, int, int]:
    """Median colour of the outermost pixels - used to fill the gap that a
    translation warp opens up, so the border blends with the frame edge."""
    small = img.resize((64, 64), Image.BILINEAR)
    n = 64
    border = [small.getpixel((i, 0)) for i in range(n)]
    border += [small.getpixel((i, n - 1)) for i in range(n)]
    border += [small.getpixel((0, i)) for i in range(n)]
    border += [small.getpixel((n - 1, i)) for i in range(n)]
    rs = sorted(p[0] for p in border)
    gs = sorted(p[1] for p in border)
    bs = sorted(p[2] for p in border)
    m = len(border) // 2
    return rs[m], gs[m], bs[m]


def align_frames(frames: list[Image.Image],
                 max_fraction: float = ALIGN_MAX_FRACTION,
                 crop: bool = True) -> list[Image.Image]:
    """Shift every frame so its dominant structure matches frame 0's.

    Returns the warped frames, all at the original size. Frames whose
    estimated shift exceeds max_fraction of the image (config:
    align_max_shift) are left untouched rather than warped into nonsense.

    A translation warp opens a gap along one or more edges of every frame
    it moves. With crop=True (config: align_crop) every frame - reference
    included - is cropped to the largest region with the source's aspect
    ratio that all frames still cover, so the gap never appears and nothing
    is stretched; the GIF just comes out slightly smaller. With crop=False
    the gap is filled with the median edge colour instead.
    """
    if len(frames) < 2:
        return frames
    w, h = frames[0].size
    max_dx = w * max_fraction
    max_dy = h * max_fraction
    fill = _edge_fill_color(frames[0])

    out = [frames[0]]
    shifts = [(0.0, 0.0)]
    for img in frames[1:]:
        est = _estimate_shift(frames[0], img)
        if est is None:
            out.append(img)
            shifts.append((0.0, 0.0))
            continue
        dx, dy = est
        if abs(dx) > max_dx or abs(dy) > max_dy:
            print(f"warning: alignment shift too large ({dx:.0f}, {dy:.0f}); "
                  f"frame left unaligned")
            out.append(img)
            shifts.append((0.0, 0.0))
            continue
        # Note: this aligns each view's dominant structure to view 1 - it
        # removes *camera* misregistration. Motion of the subject itself
        # (posing between shots) cannot be removed by a rigid warp, and
        # shouldn't be: it's what makes the flipbook feel alive.
        out.append(img.transform(
            img.size, Image.AFFINE, (1, 0, dx, 0, 1, dy),
            resample=Image.BICUBIC, fillcolor=fill))
        shifts.append((dx, dy))

    if not crop or not any(dx or dy for dx, dy in shifts):
        return out

    # Common region still covered by every frame: the frame warped by
    # (dx, dy) is only valid on output x in [-dx, w - dx) (same for y),
    # so intersect those windows over all shifts.
    x0 = int(max(0, max(-dx for dx, _ in shifts)))
    x1 = int(min(w, min(w - dx for dx, _ in shifts)))
    y0 = int(max(0, max(-dy for _, dy in shifts)))
    y1 = int(min(h, min(h - dy for _, dy in shifts)))
    if (x0, y0, x1, y1) == (0, 0, w, h):
        return out
    ow, oh = x1 - x0, y1 - y0
    if ow * oh < 0.5 * w * h:
        return out  # overlap too small - cropping would lose the scene
    # Keep the source aspect ratio: fit the largest same-aspect rectangle
    # inside the overlap and centre it. Resolution drops a little, but the
    # image is never stretched or squeezed.
    aspect = w / h
    if ow / oh > aspect:
        cw, ch = oh * aspect, oh
    else:
        cw, ch = ow, ow / aspect
    cx0 = x0 + (ow - cw) / 2
    cy0 = y0 + (oh - ch) / 2
    box = (int(cx0), int(cy0), int(cx0 + cw), int(cy0 + ch))
    return [im.crop(box) for im in out]


def write_mp4(frames: list[Image.Image], indices: list[int],
              duration: float, output: Path) -> None:
    """Write the same frame sequence as an H.264 MP4.

    MP4 has no 256-colour limit, so the colours survive intact - no
    quantisation, no dithering. The GIF loops forever via the format itself;
    MP4 has no loop flag, so the cycle is simply repeated until the video
    is a few seconds long. Needs:  pip install imageio-ffmpeg
    """
    try:
        import imageio_ffmpeg
    except ImportError:
        # never fatal: the GIF is the primary output, keep going without MP4
        print("WARNING: imageio-ffmpeg is not installed - skipping the MP4 "
              "(to enable:  pip install imageio-ffmpeg)")
        return

    # H.264 requires even dimensions - drop a row/column if needed
    w, h = frames[0].size
    if w % 2 or h % 2:
        frames = [f.crop((0, 0, f.width - f.width % 2, f.height - f.height % 2))
                  for f in frames]
    w, h = frames[0].size

    # repeat the cycle until the video is ~4s (the GIF's loop=forever,
    # MP4 viewers just stop - a short file would look broken)
    cycles = max(1, round(4.0 / max(duration * len(indices), 1e-6)))

    gen = imageio_ffmpeg.write_frames(
        str(output), (w, h), fps=1.0 / max(duration, 0.02),
        codec="libx264", pix_fmt_out="yuv420p", macro_block_size=1,
        output_params=["-movflags", "+faststart"])
    gen.send(None)  # start the encoder
    try:
        for _ in range(cycles):
            for i in indices:
                gen.send(frames[i].tobytes())   # RGB bytes, size matches
    finally:
        gen.close()
    print(f"Wrote {output}  ({w}x{h}, {cycles * len(indices)} frames, "
          f"{1.0 / duration:.1f} fps, ~{cycles * len(indices) * duration:.1f}s, H.264)")


def build_gif(image_paths: list[Path], output: Path, cfg: dict,
              mp4: Path | None = None) -> None:
    """Build the GIF using settings from cfg (see config.py)."""
    native_w, native_h = load_frame(image_paths[0], None).size

    width = vmconfig.clamp_gif_width(native_w, cfg)
    height = round(native_h * width / native_w) if width != native_w else native_h
    size = (width, height)

    frames = [load_frame(p, size) for p in image_paths]

    if cfg.get("align_views", True) and len(frames) > 1:
        frames = align_frames(
            frames,
            float(cfg.get("align_max_shift", ALIGN_MAX_FRACTION)),
            crop=bool(cfg.get("align_crop", True)))

    if cfg["order"] == "pingpong":
        indices = pingpong_indices(len(frames))
    else:  # linear: 0,1,2,3 and restart
        indices = list(range(len(frames)))

    gif_frames = [frames[i] for i in indices]
    duration_ms = max(20, round(cfg["duration"] * 1000))  # 20ms is the GIF floor
    loop = cfg["loop"]

    gif_frames[0].save(
        output,
        save_all=True,
        append_images=gif_frames[1:],
        duration=duration_ms,
        loop=loop,
        optimize=True,
    )

    # explicit --mp4 wins; otherwise the "mp4" config key decides (on by
    # default: write flipbook.mp4 next to the GIF)
    if mp4 is None and cfg.get("mp4", True):
        mp4 = output.with_suffix(".mp4")
    if mp4 is not None:
        write_mp4(frames, indices, cfg["duration"], mp4)

    view = " -> ".join(str(i + 1) for i in indices)
    fw, fh = gif_frames[0].size  # actual size (alignment crop may shrink it)
    print(f"Wrote {output}  ({len(gif_frames)} frames, {duration_ms}ms each, "
          f"{fw}x{fh}, loop={'forever' if loop == 0 else loop})")
    print(f"Frame order (cam numbers): {view} | repeat")


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Make an animated GIF that ping-pongs between camera images."
    )
    ap.add_argument("images", nargs="*", help="image files (ideally 4), in view order")
    ap.add_argument("-o", "--output", default="output.gif", help="output GIF path (default: output.gif)")
    ap.add_argument("-d", "--duration", type=float, default=None, help="seconds per frame (config: duration)")
    ap.add_argument("-l", "--loop", type=int, default=None, help="loop count, 0 = forever (config: loop)")
    ap.add_argument("--order", choices=["pingpong", "linear"], default=None, help="frame order (config: order)")
    ap.add_argument("-W", "--width", type=int, default=None, help="GIF width in px (config: gif_width)")
    ap.add_argument("--no-align", action="store_true",
                    help="skip view alignment (config: align_views)")
    ap.add_argument("--mp4", nargs="?", const="", default=None, metavar="PATH",
                    help="also write an H.264 MP4 of the same sequence "
                         "(no path = same name as the GIF, .mp4 extension)")
    vmconfig.add_show_config_flag(ap)
    args = ap.parse_args()

    if args.show_config:
        vmconfig.show_config()
        return

    if len(args.images) < 2:
        ap.error("need at least 2 images")

    paths = []
    for raw in args.images:
        p = Path(raw)
        if not p.is_file():
            sys.exit(f"Image not found: {raw}")
        paths.append(p)

    cfg = vmconfig.apply_overrides(
        vmconfig.load_config(),
        duration=args.duration,
        loop=args.loop,
        order=args.order,
        gif_width=args.width,
        align_views=False if args.no_align else None,
    )
    print(f"Settings ({vmconfig.CONFIG_PATH.name}): {vmconfig.summarize(cfg)}")
    out_path = Path(args.output)
    mp4_path = None
    if args.mp4 is not None:
        mp4_path = Path(args.mp4) if args.mp4 else out_path.with_suffix(".mp4")
    build_gif(paths, out_path, cfg, mp4=mp4_path)


if __name__ == "__main__":
    main()
