#!/bin/sh
# Sourced by scripts/control. Only an explicit enable or deployment clears this
# marker. A transient stop (including the one used by upgrades) does not set it.
inactive="/data/backup/plugins/$PLUGIN_NAME/owner/inactive"
unit_dir=/etc/systemd/system
service="$PLUGIN_NAME.service"
restore="$PLUGIN_NAME-restore.service"
if [ "$PLUGIN_NAME" = motrix ]; then
    service=motrix-web-proxy.service
fi

_from_plugincenter() {
    context="$(dirname "$0")/plugincenter-boot.sh"
    [ -r "$context" ] && /bin/sh "$context" "$PPID" "$1"
}

_stop_unit() {
    systemctl stop "$1" && return 0
    # Repeated uninstall hooks can encounter an already unloaded unit.
    unit_state="$(systemctl show -p ActiveState --value "$1")" || return 1
    [ "$unit_state" = inactive ]
}

_stop() {
    stop_rc=0
    # Stop the proxy before stopping the container it depends on.
    if [ -f "$unit_dir/$service" ] || systemctl is-active --quiet "$service" 2>/dev/null; then
        _stop_unit "$service" || stop_rc=1
    fi
    if [ "$PLUGIN_NAME" = motrix ]; then
        # Only admin cleanup continues past a failed proxy stop.
        [ "$stop_rc" = 0 ] || [ "${1:-}" = cleanup ] || return 1
        if ! "$DOCKER" stop "$NAME" >/dev/null; then
            # An empty successful query confirms there is nothing left to stop.
            running="$("$DOCKER" ps -q --filter "name=^/${NAME}$")" || return 1
            [ -z "$running" ] || return 1
        fi
    elif [ "$stop_rc" = 0 ] && [ -f "$LOGDIR/server.pid" ]; then
        kill "$(cat "$LOGDIR/server.pid")" 2>/dev/null || true
        rm -f "$LOGDIR/server.pid" || return 1
    fi
    return "$stop_rc"
}

_disable_units() {
    # Report failures after attempting both units and the final reload.
    unit_rc=0
    for unit in "$service" "$restore"; do
        [ -f "$unit_dir/$unit" ] || continue
        if [ "$unit" = "$restore" ]; then
            _stop_unit "$unit" || unit_rc=1
        fi
        systemctl disable "$unit" || unit_rc=1
        if [ "$1" = uninstall ]; then
            rm -f "$unit_dir/$unit" || unit_rc=1
        fi
    done
    if [ "$1" = uninstall ]; then
        systemctl daemon-reload || unit_rc=1
    fi
    return "$unit_rc"
}

_disable() {
    disable_rc=0
    if _from_plugincenter update; then
        # A market refresh must leave the owner's choice and recovery unit unchanged.
        _stop || return 1
    else
        mkdir -p "$inactive" || return 1
        if [ "$(id -u)" = 0 ]; then
            _stop cleanup || disable_rc=1
            _disable_units "$1" || disable_rc=1
        else
            _stop || return 1
        fi
    fi
    if [ "${2:-}" = postuninstall ] && [ "$PLUGIN_NAME" != motrix ]; then
        rm -rf "$LOGDIR" || disable_rc=1
    fi
    return "$disable_rc"
}

_enable() {
    if [ ! -d "$inactive" ]; then
        _start
        return $?
    fi
    if [ "$(id -u)" = 0 ]; then
        for unit in "$service" "$restore"; do
            [ ! -f "$unit_dir/$unit" ] || systemctl enable "$unit" || return 1
        done
    fi
    rmdir "$inactive" || return 1
    if ! _start; then
        mkdir -p "$inactive"
        return 1
    fi
}

case "$1" in
    enable)
        if _from_plugincenter boot; then exit 0; fi
        _enable; exit $? ;;
    disable|stop)
        if [ "${PLUG_ACTION:-}" = uninstall ]; then
            _disable uninstall
        elif [ "$1" = disable ]; then
            _disable disable
        else
            _stop
        fi
        exit $? ;;
    preuninstall) _disable disable; exit $? ;;
    postuninstall) _disable uninstall postuninstall; exit $? ;;
    start|restart|postupgrade)
        [ ! -d "$inactive" ] || exit 1 ;;
esac
