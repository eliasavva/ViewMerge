#!/bin/sh
# Build ViewMerge for macOS - run this ON a Mac (PyInstaller cannot
# cross-compile). Produces dist/ViewMerge/ViewMerge.app.
set -e
cd "$(dirname "$0")"

echo "== ViewMerge macOS build =="

# --- 1. Find a Python WITH Tk support ------------------------------------
# macOS can have several pythons (PATH, Homebrew, python.org); tkinter only
# works in the ones installed with it - find one automatically.
have_tk() { "$1" -c "import tkinter" >/dev/null 2>&1; }

PY=""
PYNUM=""
for c in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 \
         /Library/Frameworks/Python.framework/Versions/*/bin/python3; do
    command -v "$c" >/dev/null 2>&1 || continue
    have_tk "$c" || continue
    num="$("$c" -c 'import sys; print("%02d%02d" % sys.version_info[:2])' \
           2>/dev/null)" || continue
    # keep the NEWEST python that has Tk - the code also runs on 3.9, but
    # newer interpreters get current library wheels and fewer surprises
    if [ -z "$PYNUM" ] || [ "$num" -gt "$PYNUM" ]; then
        PYNUM="$num"
        PY="$c"
    fi
done

if [ -z "$PY" ]; then
    echo "ERROR: no Python with Tk support found on this Mac."
    echo "Fix it one of these ways, then run this script again:"
    echo "  brew install python-tk@3.XX  (XX = your python version, see:"
    echo "                                 python3 --version)"
    echo "  or install Python from https://www.python.org/downloads/macos/"
    echo "     (the python.org installer always includes Tk)"
    exit 1
fi
echo "-- using $PY  ($("$PY" --version 2>&1))"

# --- 2. isolated venv + dependencies ------------------------------------
# (recreate the venv if an earlier run built it from a Python without Tk)
if [ -x .venv/bin/python ] && ! have_tk .venv/bin/python; then
    echo "-- existing .venv has no Tk support; recreating it"
    rm -rf .venv
fi
if [ ! -x .venv/bin/python ]; then
    "$PY" -m venv .venv
fi
.venv/bin/pip install --quiet --upgrade pip
# numpy: view alignment; imageio-ffmpeg: the MP4 next to every GIF
.venv/bin/pip install --quiet pillow customtkinter numpy imageio-ffmpeg pyinstaller

# tkinter must be importable, or the built app cannot start at all
if ! .venv/bin/python -c "import tkinter" 2>/dev/null; then
    echo "ERROR: this Python has no Tk support - the built app would not run."
    echo "Fix:   brew install python-tk"
    echo "   or reinstall Python from https://www.python.org/downloads/macos/"
    exit 1
fi

# --- 3. app icon (.icns) -------------------------------------------------
if [ ! -f viewmerge.icns ]; then
    if [ ! -f viewmerge.png ] && [ -f make_icon.py ]; then
        .venv/bin/python make_icon.py
    fi
    if [ -f viewmerge.png ]; then
        echo "-- building viewmerge.icns from viewmerge.png"
        rm -rf viewmerge.iconset
        mkdir viewmerge.iconset
        for s in 16 32 128 256 512; do
            sips -z $s $s viewmerge.png \
                --out "viewmerge.iconset/icon_${s}x${s}.png" >/dev/null
            sips -z $((s * 2)) $((s * 2)) viewmerge.png \
                --out "viewmerge.iconset/icon_${s}x${s}@2x.png" >/dev/null
        done
        iconutil -c icns viewmerge.iconset -o viewmerge.icns
        rm -rf viewmerge.iconset
    else
        echo "-- no icon found; building without one"
    fi
fi

# --- 4. build the .app ----------------------------------------------------
ICON_FLAG=""
[ -f viewmerge.icns ] && ICON_FLAG="--icon viewmerge.icns"

# PIL._tkinter_finder: Pillow loads it in a way PyInstaller cannot see;
# without it every CTkImage/ImageTk call fails inside the packaged app
.venv/bin/pyinstaller --noconfirm --clean --windowed \
    --collect-all customtkinter --collect-all imageio_ffmpeg \
    --hidden-import PIL._tkinter_finder $ICON_FLAG \
    --osx-bundle-identifier com.viewmerge.app \
    --name ViewMerge viewmerge_app.py

# ad-hoc code signature (stops some macOS versions calling it "damaged")
codesign --force --sign - dist/ViewMerge/ViewMerge.app 2>/dev/null || true

echo
echo "Done!"
echo "  App:  dist/ViewMerge/ViewMerge.app"
echo "  Run:  open dist/ViewMerge"
echo "Tip: drag ViewMerge.app into your Applications folder to install it."
