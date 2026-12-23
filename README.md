# ViewMerge

A 4-lens "point-and-shoot camera" built around a synchronized quad-camera
HAT (confirmed hardware: **Arducam B0388** CamArray HAT + four **IMX519**
16 MP autofocus modules): one shutter press captures the four lenses into
a single 2×2 composite frame (the HAT synchronises them in pairs), which
the script splits into four views, and merges them into one animated GIF
that ping-pongs between the views (1→2→3→4→3→2).

| File | What it does |
|---|---|
| `viewmerge.py` | The GIF maker: any images in, ping-pong GIF out. Runs anywhere. |
| `capture4.py` | Raspberry Pi capture (quad-camera HAT: splits one composite frame into 4 views) + GIF, run by hand. |
| `capture_usb4.py` | USB webcam capture (any OS) + GIF, run by hand. |
| `camera_daemon.py` | The full camera experience on a Pi: press a button → capture → GIF stored. |
| `viewmerge_app.py` | **The PC app: a native window** that receives every run from the Pi and shows the gallery (animated GIFs + photos). |
| `dist/ViewMerge.exe` | The native PC app as a one-click Windows program (no Python needed). |
| `desktop_receiver.py` | Optional headless/browser gallery (same receiving + sync, viewed in a browser). |
| `delivery.py` | Uploads a run to the PC (automatic; also a manual resend tool). |
| `pi_server.py` | Library server on the Pi: lets the PC fetch, delete and configure runs over the LAN. |
| `discovery.py` | LAN auto-pairing: Pi and PC announce each other and learn the other's address by themselves. |
| `make_icon.py` / `viewmerge.ico` / `viewmerge.png` | Source + generated app icons (Windows `.ico`, and the PNG the macOS build turns into an `.icns`). |
| `build_mac.sh` | One-command build of the macOS app - run it on a Mac. |
| `build_linux.sh` | One-command build of the Linux binary - installs Tk by itself; also runnable via curl from anywhere. |

---

## Quick start (any computer, no camera needed)

```
pip install pillow
python viewmerge.py img1.jpg img2.jpg img3.jpg img4.jpg -o out.gif
```

Options: `-d 0.5` seconds per frame · `-W 640` resize width ·
`--order linear` (no ping-pong) · `-l 3` loop count · `--no-align` skip view
alignment.

By default the four views are **aligned** before merging: each camera's
pixel shift relative to the first view is estimated (phase correlation,
sub-pixel) and the frames are warped so the subject sits in the same spot
in every frame. The result reads like the camera is *rotating around* the
subject instead of the subject jumping around. Views that can't be matched
(e.g. totally different scenes) are left untouched, and alignment is
skipped entirely if numpy isn't installed.

---

## Settings (config.json)

All tunable defaults live in **`config.json`** next to the scripts - speed,
resolutions, storage, GPIO pins. Edit it once and every run picks it up.
Each field is explained by the `_comments` block at the top of the file
(read-only documentation; ignored at runtime).

| Key | What it does | Default |
|---|---|---|
| `duration` | seconds each GIF frame is shown (speed) | `0.2` |
| `gif_width` | GIF width in px; `null` = camera native resolution | `null` |
| `max_gif_width` | hard cap on GIF width in px; `null` = no cap | `null` |
| `loop` | how many times the GIF plays; `0` = forever | `0` |
| `order` | `pingpong` (1-2-3-4-3-2) or `linear` (1-2-3-4) | `pingpong` |
| `align_views` | shift each view so the subject lines up across frames (sweep look) | `true` |
| `align_max_shift` | alignment tolerance as a fraction of image width; a bigger shift counts as a mismatch and the view stays unaligned | `0.30` |
| `align_crop` | crop every frame to the region they all still cover (same aspect ratio, centred), so alignment leaves no coloured bar on an edge; the GIF comes out slightly smaller; `false` = keep the bar, filled with the edge colour | `true` |
| `mp4` | also write `<run>_flipbook.mp4` (H.264) next to every GIF - full colour (no 256-colour limit), ~7× smaller, plays in browsers and phones; needs `pip install imageio-ffmpeg` wherever the flipbook is built - the Pi or the PC app (the GIF is built either way) | `true` |
| `capture_warmup` | seconds the camera settles before the shot | `0.7` |
| `usb_warmup_frames` | frames a USB webcam discards before the shot | `15` |
| `capture_size` | `[w, h]` composite-frame resolution; `null` = the kit's native composite (4656×3496) | `null` |
| `keep_camera_warm` | daemon: keep the camera open between shots so a button press captures straight away (no re-init per shot); `false` = re-open the camera for every shot | `true` |
| `focus_distance` | focus distance in metres (the B0388's lenses are motorised, so this is a real manual focus point); `null` = continuous autofocus | `1.7` |
| `shutter_speed` | shutter speed as 1/N of a second (`100` = 1/100 s); `null` = auto exposure | `100` |
| `aperture` | f-number (`8.0` = f8); `null` = leave the lens alone. The B0388's M12 lenses have a **fixed aperture** (no iris), so this is ignored with a warning | `8.0` |
| `iso` | `"auto"` or a number, applied as analogue gain (ISO ≈ 100 × gain, range 100–1600). With a manual `shutter_speed`, `"auto"` falls back to `1000` | `"auto"` |
| `pc_builds_media` | `true` = when `pc_url` is set, the Pi sends just the photos (+ the GIF settings as `_meta.json`) and the PC app builds the GIF/MP4 - shots land instantly and the Pi stays fast; `false` = the Pi builds the flipbook itself before sending. Only applies when `pc_url` is set | `true` |
| `shots_dir` | folder where each run's photos + GIF are stored | `shots` |
| `keep_runs` | keep only the newest N runs; `0` = keep everything | `0` |
| `pc_url` | PC receiver address for auto-delivery; `null` = keep on Pi. Set automatically by auto-pairing. | `null` |
| `serve_port` | Pi library-server port for PC fetch; `0` = disabled | `8091` |
| `allow_remote_delete` | let the PC app's Delete button remove runs from the Pi; `false` = deletes only affect the PC | `true` |
| `allow_remote_config` | let the PC app view/edit these settings over the LAN; `false` = edit config.json on the Pi only | `true` |
| `button_pin` | GPIO pin for the shutter button | `17` |
| `led_pin` | GPIO pin for activity LED; `null` = none | `null` |

Precedence: **command-line flag → config.json → built-in default.**
Print the active values anytime with `python viewmerge.py --show-config`
(each value is shown with its description).

---

## Auto-pairing (no IP addresses to type)

The Pi and the PC app find each other on their own. Both broadcast a tiny
announcement on the local network every few seconds (`discovery.py`, UDP
port 8099):

1. the **Pi** announces its library server → the app saves it and starts
   syncing;
2. the **app** announces its receiver → the Pi saves it as `pc_url` in its
   `config.json` and pushes every shot to it.

So the whole setup is: **connect both to the same Wi-Fi, done.** Change
Wi-Fi, or swap to a different PC, and they re-pair by themselves - no
re-entering anything, ever. The address that answers a health check is the
one adopted, so a stale/wrong announcement never sticks. Each side also
re-announces its **current** address every few seconds, so if an IP changes
while everything is already running, both sides pick up the new address
within a few seconds - no restart needed.

### If the network blocks discovery

Some networks (guest Wi-Fi, "AP isolation") block broadcasts. Fallbacks,
in order:

- **Auto-detect button** (in the app's **Pi** dialog): first waits for the
  Pi's announcement, then - if broadcasts are blocked - scans the local
  subnet with plain TCP connects, which usually still work. Press it and
  it fills in the Pi's address for you.
- **Type it once:** the app's **Pi** button accepts any address, e.g.
  `http://192.168.1.42:8091` (find the Pi's IP with `hostname -I` on it,
  or in your router's device list).
- **Pi → PC direction:** set `"pc_url"` in the Pi's `config.json` once to
  the address shown in the app's status bar. It re-reads the file on every
  shot, so edits apply immediately - no restart.

### Notes

- Allow the app through the Windows firewall (one prompt, click Allow), or:
  `netsh advfirewall firewall add rule name="ViewMerge" dir=in action=allow protocol=TCP localport=8080`
- Best: reserve fixed IPs for the Pi and PC in your router - discovery
  makes it optional, but it removes all address churn.
- Two Pis or two PCs on one network: the most recently heard one wins.

---

## Sending shots to your PC

### The native Windows app (recommended)

`dist/ViewMerge.exe` is a standalone desktop program - copy it to any
Windows PC and **double-click it**. No install, no browser, no console:

- opens a real window showing every run as a card: the **animated
  flip-book GIF** plus the 4 source photos as thumbnails;
- **click any image** to open it full size in your default viewer;
- runs the receiver in the background, so the Pi can upload to it - with
  auto-pairing (below) the Pi learns this on its own; the status bar still
  shows the address for manual setups;
- **Take picture** button fires the Pi's shutter over the LAN (POST
  `/capture` to its library server) - the exact same shot the physical
  button takes, warm camera included; the run syncs in automatically a
  moment later;
- **Sync from Pi** button pulls the Pi's whole library (anything the PC is
  missing) on demand - with `--pi` set, it also checks automatically every
  10 seconds, so new shots appear by themselves;
- **one library folder** holds every run (received *and* synced) as its own
  subfolder - default `Pictures\ViewMerge`, click **Folder** to change it,
  the choice is remembered. There is no second copy anywhere: deleting a
  run from that folder (in the app *or* in Finder/Explorer, even while the
  app is closed) removes it for good - sync never re-downloads it;
- each run card has delete buttons, shown only when they apply:
  **Delete from PC** (always - removes the run from the library folder
  *and* remembers it so sync never downloads it again), **Delete from Pi**
  (only when the run is on the Pi - sends the Pi a delete message and the
  Pi removes the whole run folder with *every image* in it; the PC keeps
  its own copy; the Pi only obeys if `allow_remote_delete` is true
  there) and **Delete from both**; every delete is followed by a re-sync
  so the library state stays current;
- **Clear Pi** button deletes *every* run from the Pi in one go (after a
  confirmation) - your PC keeps its copies, only the Pi's storage is
  freed;
- a **Show** filter narrows the gallery by where each run lives:
  **All runs** and **On the PC** show everything stored on this computer
  (the library folder), **On the Pi** shows just the runs the Pi also has;
- the gallery stays fast with a large library: previews decode in the
  background through a small worker pool, only the cards actually on
  screen animate (off-screen ones idle until you scroll to them), and the
  first sync pulls runs from the Pi in parallel;
- a **Pi settings** button opens the Pi's `config.json` for editing over
  the LAN (details below) - speed, resolutions, storage and pins, without
  ever attaching a keyboard/monitor to the Pi;
- your **Pi connection and library folder are remembered** - the Pi is
  normally found by auto-pairing, or set it once with the **Pi** button
  (which has an **Auto-detect** fallback for blocked networks) and the app
  reconnects and keeps saving after every restart;
- everything is saved at **full resolution** (raw bytes, no re-encoding)
  straight into the library folder;
- writes `viewmerge.log` next to the .exe if you ever need to check what
  it did;
- optional flags: `ViewMerge.exe --pi http://<pi-ip>:8091` (auto-sync on
  startup), `--port`, `--inbox`.

Windows may show a one-time "Windows protected your PC" notice for this
unsigned app - click *More info* → *Run anyway*.

To run it from source instead of the exe: `python viewmerge_app.py` - on the
first run it installs its dependencies (pillow, customtkinter, numpy,
imageio-ffmpeg) into a local `venv` folder by itself, no manual `pip` needed.

Rebuild the exe any time with:
```
py -m pip install numpy imageio-ffmpeg
py -m PyInstaller --onefile --noconsole --clean --name ViewMerge --collect-all customtkinter --collect-all imageio_ffmpeg --hidden-import PIL._tkinter_finder --icon viewmerge.ico viewmerge_app.py
```
(numpy + imageio-ffmpeg: the app can build the flipbook itself when the
Pi's `pc_builds_media` is on - see the config table.)

### Editing the Pi's settings from the app (no keyboard at the Pi)

The **Pi settings** button (header, next to the Pi button - works on
Windows *and* macOS) opens the Pi's `config.json` for remote editing:

- it loads the Pi's current values, grouped into sections (GIF output,
  capture, storage & sync, Pi access) with hints for every field,
  including the alignment settings (`align_views`, `align_max_shift`,
  `align_crop`);
- every value is validated as you save - the app checks first, the Pi
  validates again field by field and refuses anything out of range,
  unknown or malformed (bad `pc_url`, negative `keep_runs`, non-numeric
  pins, ...) with a clear message;
- saving writes the Pi's `config.json` **and keeps the file's comment
  block** - nothing is lost;
- changes apply to the Pi's **next picture** - the camera daemon re-reads
  `config.json` before every shot, no restart needed. Only `serve_port`,
  `shots_dir`, `button_pin` and `led_pin` need a daemon/server restart to
  take effect; the dialog tells you which fields those were after saving;
- changing `serve_port` makes the app follow the Pi to its new address
  automatically;
- the Pi only accepts these edits while `allow_remote_config` is true (the
  default). To lock them, run the Pi server with `--config-off`, or edit
  `config.json` on the Pi itself.

### macOS

PyInstaller can't cross-compile, so the Mac app must be built **on a Mac**
(any Mac works - the script handles the rest). Copy these files over:
`build_mac.sh`, `viewmerge_app.py`, `discovery.py`, `make_icon.py`,
`viewmerge.png` - then run:

```
bash build_mac.sh
```

It creates a venv, installs the dependencies, generates the icon and builds
`dist/ViewMerge/ViewMerge.app`. Drag it into your Applications folder to
install, then double-click to run. On macOS the settings live in
`~/Library/Application Support/ViewMerge` (a packaged app must not be
written into); the runs themselves live in the library folder
(default `~/Pictures/ViewMerge`, changeable with the **Folder** button).

The script looks for a Python with working **tkinter** on its own (Homebrew,
python.org, system) and uses the first one it finds. If none of the installed
Pythons has tkinter, the build stops immediately with fix instructions
instead of failing obscurely later: `brew install python-tk@3.XX` (matching
your `python3 --version`) or the installer from python.org - then run the
script again.

Two-finger **trackpad scrolling** works in the gallery and the Pi settings
dialog: current Tk on macOS delivers trackpad gestures as an event type
(`TouchpadScroll`) that customtkinter 6.0 ignores - a known upstream bug -
and the app bridges it itself, on any Tk 9.

Two one-time macOS prompts to expect:
- **Firewall:** first launch asks whether the app may accept incoming
  network connections - click **Allow** (that's the port the Pi pushes runs
  to). Auto-pairing works exactly like on Windows.
- **Gatekeeper:** if you copy the app to *another* Mac, right-click →
  **Open** → **Open** the first time.

### Linux / Steam Deck

The app is plain Python + Tkinter, so it runs on any Linux desktop - the
**Steam Deck included**, in Desktop Mode. The Windows `.exe` and the macOS
`.app` do **not** run there (both are platform-locked builds of this same
code); on Linux you run the source, or build a native binary.

**Run from source (what to do on a Steam Deck):**

1. Switch to **Desktop Mode** (power button → *Switch to Desktop*).
2. Copy `viewmerge_app.py` and `discovery.py` into a folder (e.g.
   `~/viewmerge`).
3. Check that Python has Tk support: `python3 -c "import tkinter"`. If it
   errors, install the Tk package for your distro:

   | Distro | Command |
   |---|---|
   | SteamOS (Deck) | enable *Settings → Developer → Developer Mode*, then `sudo pacman -S tk` |
   | Debian / Ubuntu | `sudo apt install python3-tk` |
   | Fedora | `sudo dnf install python3-tkinter` |
   | Arch | `sudo pacman -S tk` |

   (On the Deck, pacman-installed packages can be removed by SteamOS
   updates - if the app suddenly stops finding Tk, run the command again.)
4. `python3 viewmerge_app.py` - the first run installs pillow +
   customtkinter into a local `venv` folder by itself (needs internet
   once). Settings are saved next to the script; runs go to
   `~/Pictures/ViewMerge` by default (changeable with the **Folder**
   button).
5. Auto-pairing with the Pi works exactly like on Windows/macOS (both on
   the same Wi-Fi, done) - SteamOS has no firewall prompt to answer.
   Two-finger touchpad scrolling in the gallery works out of the box.

**Build a standalone binary instead - one command, nothing to install by hand:**

From inside the repo:

```
bash build_linux.sh
```

Or from a fresh Linux machine / the Deck itself - it downloads the repo,
installs Tk if missing, builds, and drops `./ViewMerge` in the folder you
ran it from:

```
curl -fsSL https://raw.githubusercontent.com/eliasavva/ViewMerge/main/build_linux.sh | sh
```

Either way the script does everything: installs Tk (and Python, if
missing) through the system package manager - on the Deck that's
`sudo pacman -S tk`, so Developer Mode must be enabled and it will ask
for your password once - then sets up an isolated venv and produces a
single `dist/ViewMerge` executable. PyInstaller can't cross-compile, so
build it **on the machine you'll run it on**. Put the binary in a folder
you can write to: settings and `viewmerge.log` are saved next to it. If
you build inside a Distrobox container, the container's glibc must not be
newer than the host's or the binary won't start on the host - building
directly on the machine avoids the question.

### Alternative - headless / browser gallery

`desktop_receiver.py` does the same receiving + sync but shows the gallery
in a web browser (handy for a PC with no display, or to view from a phone
on the same network):
```
python desktop_receiver.py        # then open the URL it prints
```

### Notes
- The PC and Pi must be on the same network. Allow the app/Python through
  the Windows firewall, or:
  `netsh advfirewall firewall add rule name="ViewMerge" dir=in action=allow protocol=TCP localport=8080`
- PC was off during a shot? Catch up with **Sync from Pi** in the app (or
  `--pi http://<pi-ip>:8091`), or resend one run by hand:
  `python3 delivery.py http://192.168.1.25:8080 shots/<run_folder>`
- Set `"pc_url": null` on the Pi to go back to Pi-only storage.
- With `pc_builds_media` on (the default), the Pi sends **just the photos**
  and the app builds the flipbook a moment later - the card appears
  photo-only first, then the GIF/MP4 show up in place. Runs from older Pis
  (no `_meta.json`) are built with the Pi's live settings, falling back to
  the app's defaults; a failed build retries automatically on the next sync.
- **Full resolution:** nothing is resized anywhere in the delivery chain -
  the app stores the exact bytes the Pi uploaded, so photos are saved at
  the cameras' native resolution (verified byte-identical with SHA-256).
  The only place resolution is ever changed is the GIF builder, and only
  if you set `gif_width`/`max_gif_width` (default: `null` = native).

---

## Raspberry Pi camera setup

**What goes where:** the Pi needs these 8 files - `viewmerge.py`,
`capture4.py`, `camera_daemon.py`, `config.py`, `config.json`,
`delivery.py`, `pi_server.py`, `discovery.py`. The PC only needs
`ViewMerge.exe` (or `viewmerge_app.py` + Python to run from source).

### 1. Install dependencies

```
sudo apt update
sudo apt install python3-picamera2 python3-gpiozero python3-pil
```

### 2. Synchronized quad camera HAT (one CSI cable, four lenses)

Confirmed hardware: the **Arducam B0388** kit - a CamArray HAT with four
**IMX519** 16 MP autofocus camera modules. The HAT combines its four
lenses into a single 2×2 composite frame
(4656 × 3496 - each lens sees 2328 × 1748, ~4 MP per view) and presents
itself as **one** camera on the Pi's single CSI port, so a Pi 4B (2 GB -
confirmed working) is all you need - no mux board.

**Sync detail** (per Arducam's spec for the 4-channel mode): the lenses
are synchronised *in pairs* - views 1-2 capture at exactly the same
instant and views 3-4 likewise, but the second pair comes one frame
behind the first (a fraction of a second at the composite frame rate).
For point-and-shoot subjects that's invisible; for fast motion, expect a
slight step between views 2 and 3.

Enable the HAT (Raspberry Pi OS Bookworm or Trixie on a Pi 4 - both are
officially supported, per Arducam's IMX519 wiki at docs.arducam.com):

```
sudo nano /boot/firmware/config.txt
# Find the line  camera_auto_detect=1  and update it to:
camera_auto_detect=0
# Find the line: [all], add this under it:
dtoverlay=imx519
# Save, then reboot.
```

(`camera_auto_detect=0` matters: left at `1` it competes with the manual
overlay and the camera disappears. Keep **exactly one** camera-enabling
statement in `config.txt` - a leftover `dtoverlay=` line for another
camera does the same.) If the stock camera stack still doesn't see it,
install Arducam's libcamera/libcamera-apps packages with their
`install_pivariety_pkgs.sh` script (link in their quick start). Then
check: `rpicam-still --list-cameras` - it should list exactly one camera
(`imx519`).

**Trixie note:** trixie is officially supported and the `imx519` overlay
is confirmed to detect and capture on a Pi 4B running it. The B0388's
motorized-focus modules get autofocus through Arducam's custom libcamera
stack, whose trixie support is still settling - if autofocus misbehaves
on trixie (or the camera isn't seen at all), reflashing with the
**Bookworm** image is the safe fallback; the kit's quick start is written
against Bookworm.

`capture4.py` captures that composite frame and splits it into the four
quadrants - top-left, top-right, bottom-left, bottom-right become views
1-4 of the GIF. The four lenses are assumed to be mounted in a line
(see the check below), so the default ping-pong order (1→2→3→4→3→2)
sweeps the viewpoint back and forth across the line. They are stored as
`cam0.jpg` … `cam3.jpg` in the run folder.

The B0388 modules have **autofocus**. The capture code switches the
lens to continuous autofocus when the camera opens (the same mode
rpicam-vid's live preview uses) and, before every shot, waits for the
lens to report it is locked - the Pi's console prints
`autofocus: locked in ...`. picamera2 on its own never runs autofocus,
which is why stills used to come out soft while video looked sharp.
If a lock does not land within `capture_warmup` (default `0.7` s) and
the lens is still scanning, the code allows one more round; if it
never locks, the lens is held at the position of the last successful
lock for that shot. Raise `capture_warmup` if shots come out soft or
wrongly exposed - e.g. `"capture_warmup": 1.5` in `config.json`.

**Manual focus & exposure** (`focus_distance`, `shutter_speed`,
`aperture`, `iso`): a `focus_distance` (default `1.7` m) locks the
motorised lens at that distance and skips the autofocus cycle above -
set it to `null` to bring autofocus back. A `shutter_speed` (default
`100` = 1/100 s) pins the exposure; because libcamera's `AeEnable`
drives exposure time **and** gain together, there is no "shutter fixed,
ISO varies by scene" mode - so with the default settings (`shutter_speed:
100`, `iso: "auto"`) the ISO falls back to a fixed `1000` (analogue gain
10; ISO is roughly 100 × gain on these sensors). Set `shutter_speed:
null` for full auto exposure, or pin both (`shutter_speed: 100`,
`iso: 1000`) for the same manual shot. `aperture` is ignored on the
B0388: its M12 lenses have a fixed aperture (no iris), so the f-number
stays wherever the lens is - the console says so once per run.

`camera_daemon.py` keeps the camera open between shots by default
(`keep_camera_warm: true`), so a button press captures straight away
with no re-initialisation. Every shot still runs a fresh autofocus
cycle, so warm and cold shots should be equally sharp; if they aren't,
raise `capture_warmup` (the daemon re-reads the config before every
shot - no restart needed). Set `keep_camera_warm: false` to go back to
re-opening the camera per shot.

The daemon also listens for a remote shutter: the app's **Take picture**
button (or `curl -X POST http://<pi-ip>:8091/capture`) triggers exactly
the same warm-camera shot as the physical button - handy for testing
focus settings from your PC.

**One-time check - view order:** the code assumes the four quadrants of
the composite frame map to a straight line of lenses (top-left,
top-right, bottom-left, bottom-right = views 1-4), so the ping-pong GIF
sweeps the viewpoint smoothly from one end to the other. Verify this
with a test shot aimed at something with clear depth:

```
python3 capture4.py --no-gif
```

then open `cam0.jpg` … `cam3.jpg` from the new run folder. The subject
should slide steadily in one direction from cam0 to cam3. If it jumps
around or doubles back, reorder the `QUADRANTS` tuple at the top of
`capture4.py` to match what you see (it's just the four quadrant names -
each one becomes the next GIF view in turn) and re-run to confirm.

### 3. Shutter button wiring

```
 GPIO 17 (pin 11) ----o o---- GND (pin 39)
                  (button, no resistor needed)

 Optional LED: GPIO 27 (pin 13) --[220-330R]--|>|-- GND
```

### 4. Run it

```
mkdir -p ~/viewmerge
# copy into ~/viewmerge:  viewmerge.py  capture4.py  camera_daemon.py
#                         config.py  config.json  delivery.py
#                         pi_server.py  discovery.py
cd ~/viewmerge
pip install imageio-ffmpeg   # for the flipbook.mp4 output (config: "mp4")
python3 camera_daemon.py --led 27
```

Press the button → the 4 lens views + `<timestamp>_flipbook.gif` (+ the
matching `.mp4` when the `mp4` setting is on) are stored under
`shots/<timestamp>/`.
The MP4 needs `pip install imageio-ffmpeg` on the Pi once; without it the
GIF is still made and a warning is printed. (Only needed when the Pi builds
the flipbook - with `pc_builds_media` on and `pc_url` set, the PC app does
the encoding instead.) By default **everything is kept** on the Pi; if you
ever want to cap its storage, add `--keep N` (e.g. `--keep 200` keeps the
newest 200 runs and auto-deletes older ones).

### 5. Make it a boot service (optional)

Create `/etc/systemd/system/viewmerge.service`:

```ini
[Unit]
Description=ViewMerge 4-lens camera
After=multi-user.target

[Service]
Type=simple
WorkingDirectory=/home/YOUR-USER/viewmerge
ExecStart=/usr/bin/python3 /home/YOUR-USER/viewmerge/camera_daemon.py --led 27
Restart=on-failure
User=YOUR-USER

[Install]
WantedBy=multi-user.target
```

Replace `YOUR-USER`, then:

```
sudo systemctl daemon-reload
sudo systemctl enable --now viewmerge
journalctl -u viewmerge -f      # watch it live
```

The Pi is now a camera: any button press anywhere stores a GIF.

---

## USB webcam version (any OS)

```
pip install opencv-python
python capture_usb4.py            # capture up to 4 webcams + make GIF
python capture_usb4.py --list     # see which camera indices exist
```

---

## Storage notes

- Every run lands in `shots/<date>_<time>/` with the 4 JPEGs + the GIF.
- GIFs are stored at the **camera's native resolution** by default. Heads-up:
  full-res GIFs get big (megabytes per frame) and some viewers choke on huge
  ones - add `-W 1280` (or `-W 640`) when you want a smaller, shareable file.
- Heavy capture? Point `--shots-dir` at a USB drive to spare the SD card.
- GIF pacing: `-d 0.2` fast, `-d 1.5` slow. GIF frames clamp at ~20 ms.
