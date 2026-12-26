#!/bin/sh
# pcbackup 服务控制脚本（start/stop/status/restart）
PLUGIN_NAME="pcbackup"
SERVICE="$PLUGIN_NAME.service"
UNIT="/etc/systemd/system/$SERVICE"
PORT="${PLUG_PORT:-9303}"
PIDFILE="/tmp/pcbackup/server.pid"
LOGDIR="/tmp/pcbackup"
HTTPD="${PLUG_HTTPD:-$(dirname "$0")/httpd.py}"

start() {
  mkdir -p "$LOGDIR"
  if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "already running"; return 0
  fi
  PLUG_PORT="$PORT" nohup /usr/bin/python3 "$HTTPD" >>"$LOGDIR/server.log" 2>&1 &
  echo $! > "$PIDFILE"
  echo "started"
}

stop() {
  [ -f "$PIDFILE" ] && { kill "$(cat "$PIDFILE")" 2>/dev/null; rm -f "$PIDFILE"; }
  echo "stopped"
}

status() {
  if systemctl is-active --quiet "$SERVICE" 2>/dev/null ||
     { [ ! -f "$UNIT" ] && [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }; then
    echo "running"; exit 0
  else
    echo "stopped"; exit 1
  fi
}

restart() { stop; sleep 1; start; }

case "$1" in
  status) status ;;
  start|stop|restart)
    if [ "$1" != stop ] && [ -d "/data/backup/plugins/$PLUGIN_NAME/owner/inactive" ]; then
      echo "$PLUGIN_NAME is disabled" >&2
      exit 1
    fi
    if [ -f "$UNIT" ] || systemctl is-active --quiet "$SERVICE" 2>/dev/null; then
      exec systemctl "$1" "$SERVICE"
    fi
    "$1" ;;
  *) echo "Usage: $0 {start|stop|status|restart}"; exit 1 ;;
esac
