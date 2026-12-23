#!/bin/sh
# Build ViewMerge for Linux in ONE command - run it on the Linux machine you
# want the binary for (PyInstaller cannot cross-compile). Two ways to run it:
#
#   bash build_linux.sh                        (from inside the repo)
#   curl -fsSL https://raw.githubusercontent.com/eliasavva/ViewMerge/main/build_linux.sh | sh
#       (from anywhere - the script downloads the repo itself)
#
# Either way it does everything: installs Tk (and Python, if missing) through
# the system package manager, sets up an isolated venv, and builds
# dist/ViewMerge - a single standalone executable. In "downloaded" mode the
# finished binary is also copied into the folder you ran the command from.
#
# On a Steam Deck: Desktop Mode + Developer Mode enabled is the only setup;
# this script handles the rest (it will ask for your password once).
set -e

REPO="eliasavva/ViewMerge"
BRANCH="main"          # default branch of the repo to download in "anywhere" mode

# --- 0. work inside the repo, or fetch it ---------------------------------
# Running as a file -> go to the script's folder. Piped via curl/sh -> $0 is
# not a file, so we stay put and check whether the repo is here anyway.
cd "$(dirname "$0")" 2>/dev/null || true

STANDALONE=0
if [ ! -f viewmerge_app.py ]; then
    ORIG_PWD=$(pwd)
    BUILD_DIR=$(mktemp -d)
    echo "-- no repo files here; downloading $REPO ($BRANCH) ..."
    URL="https://codeload.github.com/$REPO/tar.gz/refs/heads/$BRANCH"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$URL" -o "$BUILD_DIR/repo.tar.gz"
    elif command -v wget >/dev/null 2>&1; then
        wget -q "$URL" -O "$BUILD_DIR/repo.tar.gz"
    else
        echo "ERROR: need curl or wget to download the repo (install one, or"
        echo "       run this script from inside a copy of the repo instead)."
        exit 1
    fi
    tar -xzf "$BUILD_DIR/repo.tar.gz" -C "$BUILD_DIR"
    cd "$BUILD_DIR"/ViewMerge-* 2>/dev/null || {
        echo "ERROR: the download did not contain the $REPO repo."
        exit 1
    }
    STANDALONE=1
fi

echo "== ViewMerge Linux build =="

# --- 1. a Python WITH Tk support, installing it if necessary ---------------
# tkinter is a C extension tied to the system Tcl/Tk - distros split it into
# separate packages (python3-tk, tk, ...). If nothing usable is found, ask
# the package manager for it and look again.
have_tk() { "$1" -c "import tkinter" >/dev/null 2>&1; }

PY=""
for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1 && have_tk "$c"; then
        PY="$c"
        break
    fi
done

if [ -z "$PY" ]; then
    echo "-- no Python with Tk support yet; installing it via the package manager"

    SUDO=""
    if [ "$(id -u)" != "0" ]; then
        if command -v sudo >/dev/null 2>&1; then
            SUDO="sudo"
        else
            echo "ERROR: not root and sudo is not available - install Tk"
            echo "       manually and re-run (see the message below)."
        fi
    fi

    HAVE_PY=0
    for c in python3 python; do
        if command -v "$c" >/dev/null 2>&1; then HAVE_PY=1; fi
    done

    if command -v pacman >/dev/null 2>&1; then
        # Arch / SteamOS (Deck: needs Developer Mode enabled for sudo+pacman)
        PKGS="tk"
        if [ "$HAVE_PY" = 0 ]; then PKGS="python $PKGS"; fi
        $SUDO pacman -S --needed --noconfirm $PKGS || true
    elif command -v apt-get >/dev/null 2>&1; then
        # Debian / Ubuntu (python3-venv: venv is split out there too)
        PKGS="python3-tk python3-venv"
        if [ "$HAVE_PY" = 0 ]; then PKGS="python3 $PKGS"; fi
        $SUDO apt-get install -y $PKGS || {
            $SUDO apt-get update && $SUDO apt-get install -y $PKGS || true
        }
    elif command -v dnf >/dev/null 2>&1; then
        PKGS="python3-tkinter"
        if [ "$HAVE_PY" = 0 ]; then PKGS="python3 $PKGS"; fi
        $SUDO dnf install -y $PKGS || true
    else
        echo "-- no known package manager (pacman / apt-get / dnf) found"
    fi

    for c in python3 python; do
        if command -v "$c" >/dev/null 2>&1 && have_tk "$c"; then
            PY="$c"
            break
        fi
    done
fi

if [ -z "$PY" ]; then
    echo "ERROR: still no Python with Tk support on this machine."
    echo "Install it manually, then run this script again:"
    echo "  Debian/Ubuntu:     sudo apt install python3-tk python3-venv"
    echo "  Fedora:            sudo dnf install python3-tkinter"
    echo "  Arch / Steam Deck: sudo pacman -S tk"
    echo "  (Deck: Settings -> Developer -> Enable Developer Mode first;"
    echo "   pacman packages there may be removed by SteamOS updates)"
    exit 1
fi
echo "-- using $PY  ($("$PY" --version 2>&1))"

# --- 2. isolated venv + dependencies ----------------------------------------
# (recreate the venv if an earlier run built it from a Python without Tk)
if [ -x .venv/bin/python ] && ! have_tk .venv/bin/python; then
    echo "-- existing .venv has no Tk support; recreating it"
    rm -rf .venv
fi
if [ ! -x .venv/bin/python ]; then
    "$PY" -m venv .venv || {
        echo "ERROR: could not create the venv. On Debian/Ubuntu:"
        echo "       sudo apt install python3-venv"
        exit 1
    }
fi
.venv/bin/pip install --quiet --upgrade pip
# numpy: view alignment; imageio-ffmpeg: the MP4 next to every GIF
.venv/bin/pip install --quiet pillow customtkinter numpy imageio-ffmpeg pyinstaller

# tkinter must be importable, or the built app cannot start at all
if ! .venv/bin/python -c "import tkinter" 2>/dev/null; then
    echo "ERROR: this Python has no Tk support - the built app would not run."
    echo "Fix:   install your distro's tk package (see above), then re-run."
    exit 1
fi

# --- 3. app icon -------------------------------------------------------------
# Linux builds use a .png icon (the .ico is Windows-only, .icns macOS-only).
if [ ! -f viewmerge.png ] && [ -f make_icon.py ]; then
    .venv/bin/python make_icon.py
fi
ICON_FLAG=""
[ -f viewmerge.png ] && ICON_FLAG="--icon viewmerge.png"
[ -z "$ICON_FLAG" ] && echo "-- no icon found; building without one"

# --- 4. build the single-file binary ------------------------------------------
# PIL._tkinter_finder: Pillow loads it in a way PyInstaller cannot see;
# without it every CTkImage/ImageTk call fails inside the packaged app
.venv/bin/pyinstaller --noconfirm --clean --onefile --windowed \
    --collect-all customtkinter --collect-all imageio_ffmpeg \
    --hidden-import PIL._tkinter_finder $ICON_FLAG \
    --name ViewMerge viewmerge_app.py

echo
echo "Done!"
if [ "$STANDALONE" = 1 ]; then
    cp dist/ViewMerge "$ORIG_PWD/ViewMerge"
    rm -rf "$BUILD_DIR"
    echo "  App:  $ORIG_PWD/ViewMerge"
    echo "  Run:  ./ViewMerge"
else
    echo "  App:  dist/ViewMerge"
    echo "  Run:  ./dist/ViewMerge"
fi
echo "Tip: settings and viewmerge.log are saved next to the binary - keep it"
echo "     in a folder you can write to, e.g. ~/ViewMerge/."
