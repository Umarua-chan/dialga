#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

out="${1:-$PWD}"
mkdir -p "$out"
app="$out/Dialga.app"
archive="$out/Dialga-1.0.0.zip"
for path in "$app" "$archive"; do
    if [[ -e "$path" || -L "$path" ]]; then
        printf '目标已存在，请指定空输出目录。%s\n' "$path" >&2
        exit 1
    fi
done

swift build -c release --product Dialga -Xswiftc -DDIALGA_APP
bin="$(swift build -c release --show-bin-path)/Dialga"
stage="$(mktemp -d "$out/.dialga.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
contents="$stage/Dialga.app/Contents"
mkdir -p "$contents/MacOS" "$contents/Resources/Fonts"
cp "$bin" "$contents/MacOS/Dialga"
strip -S "$contents/MacOS/Dialga"
cp -R "$(dirname "$bin")/Dialga_Dialga.bundle/en.lproj" "$contents/Resources/"
cp Info.plist "$contents/"
icons="$stage/Dialga.iconset"
mkdir "$icons"
for size in 16 32 128 256 512; do
    sips -z "$size" "$size" Dialga.png --out "$icons/icon_${size}x${size}.png" >/dev/null
    pixels=$((size * 2))
    sips -z "$pixels" "$pixels" Dialga.png --out "$icons/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$icons" -o "$contents/Resources/Dialga.icns"
cp collector.py LICENSE THIRD_PARTY.md "$contents/Resources/"
cp Fonts/SpaceGrotesk-{Regular.ttf,OFL.txt} "$contents/Resources/Fonts/"
plutil -lint "$contents/Info.plist"
codesign --force --sign - "$stage/Dialga.app"
codesign --verify --strict --deep "$stage/Dialga.app"
ditto -c -k --keepParent --norsrc "$stage/Dialga.app" "$stage/archive.zip"
mv -n "$stage/Dialga.app" "$app"
mv -n "$stage/archive.zip" "$archive"
printf '%s\n' "$app" "$archive"
