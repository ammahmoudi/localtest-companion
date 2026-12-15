#!/usr/bin/env bash
set -euo pipefail
umask 022

# Run from desktop/ after a native release build.
version=$(sed -n 's/^version = "\([^"]*\)"$/\1/p' Cargo.toml)
archive=${1:-dist/localtest-desktop_${version}_amd64.deb}
glibc=$(readelf --version-info target/release/localtest-desktop | sed -n 's/.*Name: GLIBC_\([0-9.]*\).*/\1/p' | sort -V | tail -n 1)
: "${version:?missing Cargo package version}" "${glibc:?cannot determine the executable’s glibc requirement}"
root=$(mktemp -d)
trap 'rm -rf -- "$root"' EXIT
chmod 0755 "$root"

install -Dm755 target/release/localtest-desktop "$root/usr/bin/localtest-desktop"
install -Dm644 ../LICENSE "$root/usr/share/doc/localtest-desktop/copyright"
install -Dm644 assets/fluent/LICENSE "$root/usr/share/doc/localtest-desktop/fluent-icons-license"
for license in assets/licenses/*.txt; do
    install -Dm644 "$license" "$root/usr/share/doc/localtest-desktop/${license##*/}"
done
install -Dm644 README.md "$root/usr/share/doc/localtest-desktop/README.md"
# The desktop icon uses the original (dark) Fluent outline against its own tile.
mkdir -p "$root/usr/share/icons/hicolor/scalable/apps" "$root/usr/share/applications" "$root/DEBIAN"
sed 's/#ffffff/#0f6cbd/g' assets/fluent/link.svg > "$root/usr/share/icons/hicolor/scalable/apps/localtest-desktop.svg"
cat > "$root/usr/share/applications/localtest-desktop.desktop" <<'DESKTOP'
[Desktop Entry]
Name=Localtest Companion
Comment=Manage Localtest projects and browser sharing
Exec=localtest-desktop
Icon=localtest-desktop
Terminal=false
Type=Application
Categories=Development;
DESKTOP
cat > "$root/DEBIAN/control" <<CONTROL
Package: localtest-desktop
Version: $version
Section: devel
Priority: optional
Architecture: amd64
Maintainer: Localtest Companion <noreply@github.com>
Depends: libc6 (>= $glibc), libgl1, libegl1, libx11-6, libxcursor1, libxrandr2, libxi6, libxkbcommon-x11-0, libwayland-client0
Recommends: openssh-client
Description: Localtest graphical console for Coder projects and browser sharing
CONTROL
mkdir -p -- "$(dirname -- "$archive")"
dpkg-deb --root-owner-group --build "$root" "$archive"
