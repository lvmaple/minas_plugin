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

_stop() {
    # Stop the proxy before stopping the container it depends on.
    if [ -f "$unit_dir/$service" ] || systemctl is-active --quiet "$service" 2>/dev/null; then
        systemctl stop "$service" || return 1
    fi
    if [ "$PLUGIN_NAME" = motrix ]; then
        "$DOCKER" stop "$NAME" >/dev/null || return 1
    elif [ -f "$LOGDIR/server.pid" ]; then
        kill "$(cat "$LOGDIR/server.pid")" 2>/dev/null || true
        rm -f "$LOGDIR/server.pid"
    fi
}

_disable() {
    # A market refresh also calls disable, preuninstall and postuninstall.
    # Stop normally, but leave the owner's choice and recovery unit unchanged.
    if _from_plugincenter update; then
        _stop
        return $?
    fi
    # A plugin-user hook can record intent even when systemd requires an admin.
    mkdir -p "$inactive" || return 1
    _stop || return 1
    [ "$(id -u)" = 0 ] || return 0
    for unit in "$service" "$restore"; do
        [ -f "$unit_dir/$unit" ] || continue
        if [ "$unit" = "$restore" ]; then
            systemctl stop "$unit" || return 1
        fi
        systemctl disable "$unit" || return 1
        if [ "$1" = uninstall ]; then
            rm -f "$unit_dir/$unit" || return 1
        fi
    done
    if [ "$1" = uninstall ]; then
        systemctl daemon-reload || return 1
    fi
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
    postuninstall)
        _disable uninstall || exit 1
        if [ "$PLUGIN_NAME" != motrix ]; then rm -rf "$LOGDIR"; fi
        exit 0 ;;
    start|restart|postupgrade)
        [ ! -d "$inactive" ] || exit 1 ;;
esac
