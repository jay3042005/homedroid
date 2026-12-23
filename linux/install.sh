#!/bin/sh
# Installs Homedroid for Linux from this checkout.
#
#   sudo sh linux/install.sh            # into / , then: systemctl enable --now homedroid
#   sh linux/install.sh "$pkgdir"       # into a package root (the PKGBUILD does this)
#
# Copies the Python daemon, the systemd unit and the app's own assets (dashboard, module catalog,
# helper scripts). It installs no packages and enables nothing: that stays your choice.
set -eu

DEST=${1:-}
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/.." && pwd)
ASSETS=$REPO/app/src/main/assets

install -d "$DEST/usr/lib/homedroid/hdlinux" "$DEST/usr/bin" "$DEST/usr/lib/systemd/system" \
    "$DEST/usr/share/homedroid/assets/vendor" "$DEST/usr/share/homedroid/assets/module-icons" \
    "$DEST/usr/share/homedroid/assets/guides" "$DEST/usr/share/licenses/homedroid-linux"

install -m 644 "$HERE"/hdlinux/*.py "$DEST/usr/lib/homedroid/hdlinux/"
install -m 755 "$HERE/homedroidd" "$DEST/usr/bin/homedroidd"
install -m 644 "$HERE/systemd/homedroid.service" "$DEST/usr/lib/systemd/system/homedroid.service"
install -m 644 "$HERE/systemd/homedroid.slice" "$DEST/usr/lib/systemd/system/homedroid.slice"

for f in dashboard.html favicon.svg apps.json resources.json media-stack.sh audiobookshelf-bootstrap.cjs direct-share.html direct-share.js; do
    install -m 644 "$ASSETS/$f" "$DEST/usr/share/homedroid/assets/$f"
done
install -m 644 "$ASSETS"/vendor/* "$DEST/usr/share/homedroid/assets/vendor/"
install -d "$DEST/usr/share/homedroid/assets/shims"
install -m 644 "$ASSETS"/shims/apk "$ASSETS"/shims/wget "$DEST/usr/share/homedroid/assets/shims/"
install -m 644 "$ASSETS"/module-icons/*.png "$DEST/usr/share/homedroid/assets/module-icons/"
install -m 644 "$ASSETS"/guides/*.png "$DEST/usr/share/homedroid/assets/guides/"
install -m 644 "$REPO/LICENSE" "$DEST/usr/share/licenses/homedroid-linux/LICENSE"

if [ -z "$DEST" ]; then
    systemctl daemon-reload 2>/dev/null || true
    echo "Installed. Start it with: systemctl enable --now homedroid"
    echo "The dashboard password is in /var/lib/homedroid/password after the first start."
fi
