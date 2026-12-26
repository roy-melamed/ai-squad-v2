#!/bin/sh
# Write a systemd service for this copy of the squad, run by the user who calls this.
# It stays switched off: nothing starts now or at boot.
# usage: ops/install-service.sh NAME SETTINGS
set -eu
umask 022
[ $# = 2 ] || { echo "usage: $0 NAME SETTINGS" >&2; exit 2; }
name=$1
settings=$(realpath -e "$2")
app=$(realpath "$(dirname "$0")/..")
user=$(id -un)
unit=/etc/systemd/system/$name.service

case $name in *[!a-z0-9-]* | "" | -*) echo "the name may hold a-z, 0-9 and -" >&2; exit 2 ;; esac
case $settings$app in *[!A-Za-z0-9/._-]*) echo "the paths may hold only letters, digits and / . _ -" >&2; exit 2 ;; esac
[ "$user" != root ] || { echo "run this as the squad's own user, not as root" >&2; exit 2; }
if systemctl cat "$name.service" >/dev/null 2>&1; then
    echo "there is a service called $name already. Nothing was changed." >&2
    exit 1
fi

work=$(mktemp -d)
trap 'rm -r "$work"' EXIT
sed -e 1d -e "s|@NAME@|$name|; s|@USER@|$user|; s|@APP@|$app|; s|@SETTINGS@|$settings|" \
    "$app/ops/squad.service" > "$work/$name.service"
systemd-analyze verify "$work/$name.service"
sudo install -m 644 "$work/$name.service" "$unit"
sudo systemctl daemon-reload
echo "written: $unit"
echo "switched off: start it with: sudo systemctl enable --now $name"
