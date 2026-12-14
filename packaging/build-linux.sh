#!/usr/bin/env bash
# Builds the GraftSnip Linux AppImage (x86_64). Build on Ubuntu 22.04 so the glibc requirement stays low.
#   packaging/build-linux.sh
# Needs: python3.12+ with venv (PySide6 and PyAV wheels), tesseract-ocr, libxcb-cursor0, curl, file.
# Output: packaging/out/GraftSnip-<version>-linux-x86_64.AppImage
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(dirname "$here")"
work="$here/work-linux"
PYTHON="${PYTHON:-python3}"
lib=/usr/lib/x86_64-linux-gnu

# 1. A separate build environment.
[ -x "$here/.buildvenv-linux/bin/python" ] || "$PYTHON" -m venv "$here/.buildvenv-linux"
py="$here/.buildvenv-linux/bin/python"
"$py" -m pip install --quiet --disable-pip-version-check -r "$root/requirements.txt" pyinstaller
version="$("$py" -c "import sys; sys.path.insert(0, '$root'); from graftsnip.settings import __version__; print(__version__)")"
echo "GraftSnip $version"

# 2. Freeze the app into one folder.
rm -rf "$work"; mkdir -p "$work"
"$py" -m PyInstaller --noconfirm --clean --name graftsnip \
    --add-data "$root/graftsnip/assets:graftsnip/assets" \
    --add-binary "$lib/libxcb-cursor.so.0:." \
    --distpath "$work/dist" --workpath "$work/build" --specpath "$work" \
    "$root/GraftSnip.pyw"

# 3. AppDir: the frozen app, a copy of Tesseract for text recognition, and the desktop entry.
app="$work/GraftSnip.AppDir"
mkdir -p "$app/usr/lib" "$app/usr/share/graftsnip/tesseract/"{bin,lib,tessdata}
cp -r "$work/dist/graftsnip" "$app/usr/lib/graftsnip"
tess="$app/usr/share/graftsnip/tesseract"
cp "$(command -v tesseract)" "$tess/bin/"
ldd "$tess/bin/tesseract" | awk '/=> \//{print $3}' \
    | grep -Ev '/(libc|libm|libdl|libpthread|librt|libresolv|libutil|libnsl)\.so' | while read -r so; do cp -L "$so" "$tess/lib/"; done
cp /usr/share/tesseract-ocr/*/tessdata/eng.traineddata "$tess/tessdata/"
cp /usr/share/tesseract-ocr/*/tessdata/osd.traineddata "$tess/tessdata/" 2>/dev/null || true
cp -r /usr/share/tesseract-ocr/*/tessdata/configs "$tess/tessdata/"  # the "tsv" output format is a config file

QT_QPA_PLATFORM=offscreen "$py" "$root/GraftSnip.pyw" --write-icon "$app/graftsnip.png"
cat > "$app/graftsnip.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=GraftSnip
Comment=Snip, annotate and share screenshots
Exec=graftsnip
Icon=graftsnip
Categories=Graphics;Utility;
Terminal=false
StartupWMClass=graftsnip
EOF
cat > "$app/AppRun" <<'EOF'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
export GRAFTSNIP_TESSERACT_DIR="$HERE/usr/share/graftsnip/tesseract"
exec "$HERE/usr/lib/graftsnip/graftsnip" "$@"
EOF
chmod +x "$app/AppRun"

# 4. Pack it.
tool="$here/appimagetool-x86_64.AppImage"
[ -x "$tool" ] || { curl -fsSL -o "$tool" https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage; chmod +x "$tool"; }
mkdir -p "$here/out"
out="$here/out/GraftSnip-$version-linux-x86_64.AppImage"
ARCH=x86_64 "$tool" --appimage-extract-and-run --no-appstream "$app" "$out"
ls -l "$out"