#!/bin/sh
# The platform invokes the same enable hook for boot and manual actions.
pid=${1:-}
while :; do
    case "$pid" in ''|*[!0-9]*) exit 1 ;; esac
    [ "$pid" -gt 1 ] || exit 1
    proc="/proc/$pid"
    if tr '\000' '\n' 2>/dev/null < "$proc/cmdline" | (
        IFS= read -r executable && IFS= read -r action &&
        [ "${executable##*/}" = plugincenter ] && [ "$action" = boot ]
    ); then
        exit 0
    fi
    parent=$(awk '$1 == "PPid:" { print $2; exit }' "$proc/status" 2>/dev/null) || exit 1
    [ "$parent" != "$pid" ] || exit 1
    pid=$parent
done
