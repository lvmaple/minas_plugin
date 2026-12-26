#!/bin/sh
# 手工维护入口，已安装的服务由 systemd 管理。
PLUGIN_NAME="sysmon"
SERVICE="$PLUGIN_NAME.service"
UNIT="/etc/systemd/system/$SERVICE"
PORT="${PLUG_PORT:-9301}"
PIDFILE="/tmp/${PLUGIN_NAME}/server.pid"
LOGFILE="/tmp/${PLUGIN_NAME}/server.log"
BASE_DIR="$(cd "$(dirname "$0")" && pwd)"
HTTPD="${BASE_DIR}/httpd.py"

start() {
  mkdir -p "/tmp/${PLUGIN_NAME}"
  if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "already running"
    return 0
  fi
  PLUG_PORT="$PORT" nohup python3 "$HTTPD" >>"$LOGFILE" 2>&1 &
  echo $! > "$PIDFILE"
  echo "started"
}

stop() {
  if [ -f "$PIDFILE" ]; then
    kill "$(cat "$PIDFILE")" 2>/dev/null
    rm -f "$PIDFILE"
  fi
  echo "stopped"
}

status() {
  if systemctl is-active --quiet "$SERVICE" 2>/dev/null ||
     { [ ! -f "$UNIT" ] && [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }; then
    echo "running"
    return 0
  fi
  echo "stopped"
  return 1
}

restart() {
  stop
  start
}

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
  *)
    echo "Usage: $0 {start|stop|status|restart}"
    exit 1
    ;;
esac
