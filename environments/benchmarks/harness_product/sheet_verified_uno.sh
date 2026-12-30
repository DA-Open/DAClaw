#!/usr/bin/env bash
# Isolated grading side only. Usage: bash sheet_verified_uno.sh BANK WORK LO_ROOT prepare|controls|grade [...]
set -eu
bank=$(realpath "$1")
work=$(realpath "$2")
root=$(realpath "$3")
script=$(realpath "$(dirname "$0")/sheet_verified_sample.py")
shift 3
case "$1" in prepare|controls|grade) ;; *) echo "expected prepare, controls or grade" >&2; exit 2 ;; esac
mkdir -p "$work/profile"
cd "$work/profile"
exec env -i PATH="$root/release/opt/libreoffice26.8/program:/usr/bin:/bin:/usr/sbin:/sbin" \
    LD_LIBRARY_PATH="$root/release/usr/lib/x86_64-linux-gnu" \
    HOME="$work/profile" TMPDIR="$work/profile" LANG=C.UTF-8 \
    PYTHONPATH="$work/lib" PYTHONDONTWRITEBYTECODE=1 \
    SSB_RECALC_IN_IMAGE=1 SSB_UNO_PROFILE="$work/profile/lo" \
    unshare -Urn -- sh -c 'ip link set lo up && exec "$@"' sh \
    "$root/venv/bin/python" -B "$script" "$@" --data "$bank" --work "$work/verified"
