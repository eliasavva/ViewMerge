# Plan: let the PC app build the GIF/MP4 (Pi only captures photos)

Goal: a button press on the Pi should capture → deliver photos → done. The
slow GIF/MP4 encoding (currently ~10 s on the Pi before delivery even
starts) moves to the desktop app, which builds it from the received photos.

## Design summary

- New Pi config key `pc_builds_media` (default `true`): when `pc_url` is
  set, the Pi sends the 4 photos plus a small `_meta.json` (the GIF
  settings at capture time) and skips building anything locally.
- `_meta.json` is always sent **last** — its arrival is the "run complete"
  signal that triggers the PC-side build.
- The PC app builds `<run>_flipbook.gif` + `.mp4` with the existing
  `build_gif()` code (same alignment, ping-pong order, MP4 logic), in a
  background thread, and updates the run card in place.
- With `pc_url` null (or `pc_builds_media: false`) everything behaves
  exactly as today: the Pi builds the flipbook.

## Pi-side changes

1. `config.py` / `config.json`
   - `DEFAULTS`: `"pc_builds_media": True` (next to `keep_camera_warm`).
   - `DESCRIPTIONS` / `_comments`: matching entry.

2. `delivery.py`
   - `ALLOWED` gains `".json"` (pi_server imports this set, so synced runs
     then carry `_meta.json` too).
   - New: `META_NAME = "_meta.json"`,
     `META_KEYS = (duration, gif_width, max_gif_width, loop, order,
     align_views, align_max_shift, align_crop, mp4)`.
   - `writes_media_on_pc(cfg)` → `pc_url` set and `pc_builds_media` true.
   - `write_meta(run_dir, cfg)` → writes the META_KEYS subset as JSON.
   - `send_run`: include `_meta.json` (only that .json), sorted **last**.
   - `deliver()`: call `write_meta` before sending when `writes_media_on_pc`.

3. `camera_daemon.py` — `take_picture()`
   - If `writes_media_on_pc(cfg)`: skip `build_gif`, go straight to
     `deliver` (which writes the meta). Otherwise unchanged.
   - Docstring: mention photos-only delivery.

4. `capture4.py` — `main()`
   - Same skip: `if args.no_gif or writes_media_on_pc(cfg): deliver; return`.

5. `pi_server.py`
   - `_check()`: add `pc_builds_media` to the bool-validated key tuple,
     otherwise the app's Pi-settings dialog gets "unknown setting".
   - Run manifest picks `_meta.json` up automatically via `ALLOWED`.

## PC app changes (`viewmerge_app.py`)

1. Imports (after the PIL guard, next to `import discovery`):
   - `import config as vmconfig` (for DEFAULTS) and
     `from viewmerge import build_gif`. PyInstaller bundles both local
     modules automatically.
2. `_ensure_deps()`: add `numpy` + `imageio-ffmpeg` to the source-run venv
   install (alignment needs numpy, MP4 needs imageio-ffmpeg).
3. `Receiver`
   - Accept POSTs named `_meta.json` (special-case; ALLOWED unchanged).
   - Class attribute `on_complete = None`; after storing `_meta.json`,
     call `Receiver.on_complete(run)` (wrapped in try/except).
4. New `MediaBuilder` class (own daemon thread + pending set + lock/event):
   - `notify(run_name)` — enqueue one run.
   - `scan()` — enqueue every library run with ≥2 photos and no
     `<run>_flipbook.gif` / `flipbook.gif`. Covers Pi-synced photo-only
     runs, manual `delivery.py` resends, and runs that arrived while the
     app was closed.
   - Settings resolution per run: `_meta.json` in the run folder → else
     live Pi config (`fetch_pi_config`) → else `vmconfig.DEFAULTS`;
     always filtered to known DEFAULTS keys.
   - Build into a `_building/` staging subfolder with `build_gif()`
     (it writes the .mp4 next to the .gif), then `os.replace` both into
     the run folder — the gallery only ever sees complete files.
   - Optional `on_done(name)` callback for a status notice.
5. `App.__init__`
   - Create the builder (`get_pi_url=lambda: self.pi_url`), set
     `Receiver.on_complete = self._builder.notify`, and
     `self.after(1500, self._builder.scan)`.
6. `_start_sync()` worker `finally`: `self._builder.scan()`.
7. `on_pick_folder()`: repoint `self._builder.inbox` and scan.
8. `RunCard.update_media(gif, mp4)` — new method; cards are never rebuilt
   today, so a card created before the GIF existed would stay "(no gif)":
   - add the `GifPreview` in place when a GIF appears,
   - add the "Open MP4" button in place (pack `before=` the photo-count
     label; keep a reference so it's only added once).
   - `refresh()`'s existing-card branch calls `card.update_media(gif, mp4)`.
9. `PiConfigDialog.FIELDS`: add a "Storage & sync" row for
   `pc_builds_media` ("PC builds the flipbook"); update the `mp4` hint
   ("wherever the flipbook is built").

## Packaging / rebuild

- Build environment needs `pip install numpy imageio-ffmpeg`.
- Rebuild command gains `--collect-all imageio_ffmpeg` (bundles the
  ffmpeg binary):
  `py -m PyInstaller --onefile --noconsole --clean --name ViewMerge --collect-all customtkinter --collect-all imageio_ffmpeg --icon viewmerge.ico viewmerge_app.py`
- Update the README rebuild command and `build_mac.sh` to match.

## Docs

- README config table: `pc_builds_media` row (after `keep_camera_warm`).
- `mp4` row: imageio-ffmpeg needed wherever the flipbook is built.
- Short note in the delivery/sync section: with `pc_builds_media` the Pi
  sends photos only and the app builds the flipbook a moment later.

## Edge cases

- Old Pi firmware (no `_meta.json`): builder falls back to the Pi's live
  config, then to defaults — runs still get built.
- `pc_url` null: Pi builds as before; nothing changes.
- Pi keeps the photos (and meta) in `shots/` — no GIFs pile up on the Pi;
  "Clear Pi" / delete flows unaffected.
- Failed builds are silent (thread must not die); the run stays
  photo-only and a later scan retries it.

## Test checklist

1. Pi with `pc_builds_media: true` + `pc_url` set: press button →
   `shots/<run>/` holds 4 photos + `_meta.json`, no GIF; PC receives and
   the card's GIF appears in place within seconds.
2. Sync path: delete a run on the PC, "Sync from Pi" → photo-only run is
   fetched and the builder creates the GIF.
3. `pc_builds_media: false` → Pi builds GIF/MP4 as before and delivers
   them; PC does not rebuild.
4. Frozen exe: alignment works (numpy bundled) and MP4 is written
   (imageio-ffmpeg bundled).
