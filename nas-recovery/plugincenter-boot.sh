#!/bin/sh
# The firmware reuses manual lifecycle hooks during boot and market updates.
pid=${1:-}
expected=${2:-boot}
while :; do
    case "$pid" in ''|*[!0-9]*) exit 1 ;; esac
    [ "$pid" -gt 1 ] || exit 1
    proc="/proc/$pid"
    if tr '\000' '\n' 2>/dev/null < "$proc/cmdline" | (
        IFS= read -r executable && [ "${executable##*/}" = plugincenter ] || exit 1
        IFS= read -r action || exit 1
        if [ "$expected" = update ] && [ "$action" = -u ]; then
            IFS= read -r user && [ -n "$user" ] && IFS= read -r action || exit 1
        fi
        [ "$action" = "$expected" ]
    ); then
        exit 0
    fi
    parent=$(awk '$1 == "PPid:" { print $2; exit }' "$proc/status" 2>/dev/null) || exit 1
    [ "$parent" != "$pid" ] || exit 1
    pid=$parent
done
