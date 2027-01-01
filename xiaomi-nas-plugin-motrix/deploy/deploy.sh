#!/bin/sh
# Run as root on the Xiaomi NAS after extracting this package.
set -eu

UID_NUM="${1:?Usage: sh deploy.sh <NAS_UID> <NAS_IP>}"
NAS_IP="${2:?Usage: sh deploy.sh <NAS_UID> <NAS_IP>}"
# Offline callers must supply the same IPv4 literal as the shared deployer.
python3 - "$NAS_IP" <<'PY'
import ipaddress
import sys

try:
    ipaddress.IPv4Address(sys.argv[1])
except ipaddress.AddressValueError:
    raise SystemExit('Motrix requires the NAS IPv4 address')
PY
PLUGIN=motrix
USER_NAME="u${UID_NUM}"
DOCKER=/data/docker/docker
IMAGE=ghcr.io/agalwood/motrix-server:2.0.0-beta.40
CONTAINER=motrix-server
PORT=8080
ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
BOOT_REGISTRATION="$ROOT/deploy/boot_registration.py"
[ -f "$BOOT_REGISTRATION" ] || BOOT_REGISTRATION="$ROOT/../nas-recovery/boot_registration.py"
[ -f "$BOOT_REGISTRATION" ] || { echo 'Package missing boot_registration.py' >&2; exit 1; }
BOOT_HELPER="$(dirname "$BOOT_REGISTRATION")/plugincenter-boot.sh"
[ -f "$BOOT_HELPER" ] || { echo 'Package missing plugincenter-boot.sh' >&2; exit 1; }
HOME_DIR="/home/${USER_NAME}/plugin/${PLUGIN}"
BACKUP_DIR="/data/backup/plugins/${PLUGIN}"
WWW_DIR="/data/plugin/www/${USER_NAME}"
LIST_FILE="/data/plugin/${USER_NAME}.list"
STATE_DIR=/data/motrix-server/data
DATA_ROOT="/nas/pool0/${USER_NAME}/data"
DOWNLOAD_DIR="${DATA_ROOT}/motrix-downloads"
STAMP="$(date +%Y%m%d-%H%M%S)"

if [ "$(id -u)" != 0 ]; then echo 'Must run as root' >&2; exit 1; fi
if [ ! -x "$DOCKER" ]; then echo "Docker missing: $DOCKER" >&2; exit 1; fi
if [ ! -f "$ROOT/INFO" ]; then echo 'Package missing INFO' >&2; exit 1; fi
if ! "$DOCKER" image inspect "$IMAGE" >/dev/null 2>&1; then
  echo "Image missing: $IMAGE (pull it first)" >&2; exit 1
fi
if [ -f "$LIST_FILE" ]; then cp -a "$LIST_FILE" "${LIST_FILE}.bak-${STAMP}"; fi
for f in /etc/config/plugin /data/etc/upper/config/plugin; do
  if [ -f "$f" ]; then cp -a "$f" "${f}.bak-${STAMP}"; fi
done

echo '==> Prepare persistent directories'
if [ ! -d "$DATA_ROOT" ] || [ -L "$DATA_ROOT" ]; then
  echo "NAS data root is missing or is a symlink: $DATA_ROOT" >&2; exit 1
fi
mkdir -p "$STATE_DIR" "$DOWNLOAD_DIR"
OWNER="$(id -u "$USER_NAME"):$(id -g "$USER_NAME")"
chown "$OWNER" "$STATE_DIR" "$DOWNLOAD_DIR"
chmod 700 "$STATE_DIR"
chmod 750 "$DOWNLOAD_DIR"

echo '==> Start Motrix Server container'
create_container() {
  "$DOCKER" run -d \
    --name "$CONTAINER" --init --restart unless-stopped --stop-timeout 120 \
    --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m,mode=1777 \
    --security-opt no-new-privileges:true --user "$OWNER" \
    -e "MOTRIX_PUBLIC_URL=http://${NAS_IP}:${PORT}" \
    -e "MOTRIX_DEFAULT_SAVE_DIR=${DOWNLOAD_DIR}" \
    -e "MOTRIX_ALLOWED_SAVE_DIRS=${DATA_ROOT}" \
    -p "127.0.0.1:${PORT}:8080" \
    -v "${STATE_DIR}:/data" \
    -v "${DATA_ROOT}:${DATA_ROOT}" \
    "$IMAGE" >/dev/null
}
OLD_CONTAINER=
if "$DOCKER" container inspect "$CONTAINER" >/dev/null 2>&1; then
  CURRENT_IMAGE="$("$DOCKER" inspect -f '{{.Config.Image}}' "$CONTAINER")"
  if [ "$CURRENT_IMAGE" != "$IMAGE" ]; then
    echo "Existing $CONTAINER uses $CURRENT_IMAGE; refusing to replace it" >&2; exit 1
  fi
  if "$DOCKER" inspect "$CONTAINER" | python3 -c '
import json, sys
container = json.load(sys.stdin)[0]
root, default, port = sys.argv[1:]
mounts = container["Mounts"]
env = set(container["Config"]["Env"])
bindings = container["HostConfig"].get("PortBindings") or {}
web = bindings.get("8080/tcp") or []
local_port = (len(web) == 1 and web[0].get("HostIp") == "127.0.0.1"
              and web[0].get("HostPort") == port)
matches = (any(m["Source"] == root and m["Destination"] == root for m in mounts)
           and f"MOTRIX_DEFAULT_SAVE_DIR={default}" in env
           and f"MOTRIX_ALLOWED_SAVE_DIRS={root}" in env
           and local_port)
sys.exit(0 if matches else 1)
' "$DATA_ROOT" "$DOWNLOAD_DIR" "$PORT"; then
    "$DOCKER" start "$CONTAINER" >/dev/null
  else
    echo '==> Update Motrix container data mount and local-only port'
    "$DOCKER" stop "$CONTAINER" >/dev/null
    OLD_CONTAINER="${CONTAINER}-before-local-port-${STAMP}"
    "$DOCKER" rename "$CONTAINER" "$OLD_CONTAINER"
    if ! create_container; then
      "$DOCKER" rm -f "$CONTAINER" >/dev/null 2>&1 || true
      "$DOCKER" rename "$OLD_CONTAINER" "$CONTAINER"
      "$DOCKER" start "$CONTAINER" >/dev/null
      echo 'New Motrix container failed; restored previous container' >&2
      exit 1
    fi
  fi
else
  create_container
fi

echo '==> Install Motrix outbound network helper'
# The Web proxy unit runs this copy as root before it starts; never leave it half-written.
mkdir -p "$BACKUP_DIR"
chmod 755 "$BACKUP_DIR"
(
  staged_helper="$(mktemp "$BACKUP_DIR/.ensure-egress.sh.XXXXXX")"
  trap 'rm -f "$staged_helper"' EXIT
  trap 'exit 1' HUP INT TERM
  cp "$ROOT/deploy/ensure-egress.sh" "$staged_helper"
  chmod 755 "$staged_helper"
  mv -f "$staged_helper" "$BACKUP_DIR/ensure-egress.sh"
)

echo '==> Install Xiaomi plugin entry'
WS_TICKET_FILE="$BACKUP_DIR/ws-ticket"
if [ ! -s "$WS_TICKET_FILE" ]; then
  python3 - "$WS_TICKET_FILE" <<'PY'
import pathlib, secrets, sys
path = pathlib.Path(sys.argv[1])
path.write_text(secrets.token_hex(32), encoding='ascii')
path.chmod(0o600)
PY
fi
PLUGIN_GID="$(id -g "$USER_NAME")"
python3 - "$HOME_DIR" "$BACKUP_DIR" "$ROOT" "$LIST_FILE" "$BOOT_REGISTRATION" "$UID_NUM" "$USER_NAME" "$PLUGIN_GID" <<'PYSNAPSHOT'
import fcntl, json, os, re, runpy, shutil, stat, subprocess, sys, tempfile, time
from pathlib import Path

home, backup, package, list_path, boot_registration = map(Path, sys.argv[1:6])
uid, user, gid = sys.argv[6:]
deploy = package / 'deploy'
current = backup / 'motrix'
previous = backup / '.motrix-previous'
previous_home = home.with_name('.motrix-repair-previous')
staging = backup / '.motrix-staging'
staged_snapshot = staging / 'motrix'

def remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)

def copy(source, destination):
    subprocess.run(['cp', '-a', str(source), str(destination)], check=True)

def publish(source, destination, retained):
    if destination.exists() or destination.is_symlink():
        remove(retained)
        destination.rename(retained)
    try:
        source.rename(destination)
    except OSError:
        if retained.exists() or retained.is_symlink():
            retained.rename(destination)
        raise

def prepare_home(candidate):
    existing = home if home.is_dir() else previous_home
    if existing.is_dir() and not existing.is_symlink():
        copy(existing, candidate)
    else:
        candidate.mkdir()

    for name in ('src', 'scripts'):
        directory = candidate / name
        if directory.is_symlink() or not directory.is_dir():
            remove(directory)
            directory.mkdir()
    for name in ('src/ui', 'src/files', 'licenses', 'INFO'):
        remove(candidate / name)
        copy(package / name, candidate / name)
    ticket = (backup / 'ws-ticket').read_text(encoding='ascii').strip()
    patched = subprocess.run([sys.executable, str(deploy / 'patch-web-assets.py'),
                              str(candidate / 'src/ui'), uid, ticket])
    if patched.returncode != 0:
        raise SystemExit('Motrix deployment: asset validation failed')
    (candidate / 'src/ui/motrix.cgi').chmod(0o755)
    owner = f'{user}:{user}'
    subprocess.run(['chown', owner, str(candidate), str(candidate / 'INFO'), str(candidate / 'src')], check=True)
    subprocess.run(['chown', '-R', owner, str(candidate / 'src/ui'), str(candidate / 'src/files'),
                    str(candidate / 'licenses'), str(candidate / 'scripts')], check=True)
    subprocess.run([sys.executable, '-I', '-B', str(boot_registration), str(candidate), 'motrix', gid,
                    '--scripts-from', str(package / 'scripts')], check=True)

def publish_home(candidate, parked):
    if not home.is_dir() or home.is_symlink():
        publish(candidate, home, previous_home)
        return

    # Move only package-managed files. Running processes keep their runtime directories.
    for name in ('etc', 'var', 'tmp'):
        prepared, installed = candidate / name, home / name
        if not prepared.is_dir():
            continue
        if not installed.exists():
            prepared.rename(installed)
        elif name == 'tmp':
            expected = prepared.stat()
            fd = os.open(installed, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                actual = os.fstat(fd)
                if (actual.st_uid, actual.st_gid) != (expected.st_uid, expected.st_gid):
                    os.fchown(fd, expected.st_uid, expected.st_gid)
                if stat.S_IMODE(actual.st_mode) != stat.S_IMODE(expected.st_mode):
                    os.fchmod(fd, stat.S_IMODE(expected.st_mode))
            finally:
                os.close(fd)

    managed = ('src', 'scripts', 'licenses', 'INFO')
    parked.mkdir()
    removed, published = [], []
    try:
        # INFO is removed first and published last, so restore detects an interrupted switch.
        for name in reversed(managed):
            path = home / name
            if path.exists() or path.is_symlink():
                path.rename(parked / name)
                removed.append(name)
        for name in managed:
            (candidate / name).rename(home / name)
            published.append(name)
    except OSError:
        for name in reversed(published):
            (home / name).rename(candidate / name)
        for name in reversed(removed):
            (parked / name).rename(home / name)
        raise

backup_stat = backup.lstat()
if not stat.S_ISDIR(backup_stat.st_mode) or backup_stat.st_uid != os.geteuid() or backup_stat.st_mode & 0o022:
    raise SystemExit(f'{backup} must be an administrator-owned directory that others cannot write')

os.makedirs('/run/lock', exist_ok=True)
with open('/run/lock/minas-plugin-restore.lock', 'a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    home.parent.mkdir(parents=True, exist_ok=True)
    remove(staging)
    with tempfile.TemporaryDirectory(prefix='.motrix-deploy-', dir=home.parent) as work:
        candidate = Path(work) / 'home'
        prepare_home(candidate)

        # Preserve file ownership and permissions without merging in stale files.
        staging.mkdir(mode=0o700)
        try:
            staged_snapshot.mkdir(mode=0o700)
            staged_snapshot.chmod(0o700)
            copy(candidate, staged_snapshot / 'home')
            info = json.loads((candidate / 'INFO').read_text(encoding='utf-8'))
            frontend = json.loads((candidate / 'src/ui/config').read_text(encoding='utf-8'))
            if not isinstance(info, dict) or not isinstance(frontend, dict):
                raise SystemExit('Motrix deployment: INFO and src/ui/config must be JSON objects')
            timestamp = int(time.time())
            info['timestamp'] = timestamp
            entry = {
                'resource': {'mpk': f'{home}/INFO', 'icon': '/icon/motrix.icon', 'preview': []},
                'status': 'running', 'install': True, 'upgrade': False, 'enable': True,
                'changetime': timestamp, 'icon': '/icon/motrix.icon', 'progress': '100',
                'frontend': frontend, 'info': info,
            }
            entry_file = staging / 'list-entry.json'
            entry_file.write_text(json.dumps({'motrix': entry}, ensure_ascii=False, indent=1), encoding='utf-8')
            shutil.copyfile(entry_file, staged_snapshot / entry_file.name)
            listing = json.loads(list_path.read_text(encoding='utf-8')) if list_path.is_file() else {}
            listing['motrix'] = entry
            registration = runpy.run_path(str(boot_registration))
            list_path.parent.mkdir(parents=True, exist_ok=True)

            for name in ('install-web-proxy.sh', 'motrix-nginx.conf.tmpl'):
                shutil.copyfile(deploy / name, staged_snapshot / name)
            shutil.copyfile(boot_registration, staging / 'boot_registration.py')
            (staging / 'boot_registration.py').chmod(0o600)
            shutil.copyfile(deploy / 'restore.sh', staging / 'restore.sh')
            (staging / 'restore.sh').chmod(0o755)

            # The fallback-aware restore script can repair an interrupted managed-file switch.
            for name in ('boot_registration.py', 'restore.sh'):
                (staging / name).replace(backup / name)
            publish(staged_snapshot, current, previous)
            try:
                publish_home(candidate, Path(work) / 'old-files')
            except OSError:
                current.rename(staged_snapshot)
                if previous.exists() or previous.is_symlink():
                    previous.rename(current)
                raise
            entry_file.replace(backup / entry_file.name)
            registration['enable_on_deploy'](backup, int(gid))
            registration['write_json'](list_path, listing)
            remove(previous)
            remove(previous_home)
            print('Plugin registered in', list_path)
        finally:
            shutil.rmtree(staging)
    for orphan in home.parent.glob('.motrix-*'):
        if re.fullmatch(r'\.motrix-(?:deploy|repair)-[a-z0-9_]{8}', orphan.name):
            try:
                metadata = orphan.lstat()
            except FileNotFoundError:
                continue
            if (stat.S_ISDIR(metadata.st_mode) and metadata.st_uid == os.geteuid()
                    and stat.S_IMODE(metadata.st_mode) == 0o700):
                shutil.rmtree(orphan)
PYSNAPSHOT
mkdir -p "$WWW_DIR" /data/plugin/www/icon
ln -sfn "$HOME_DIR/src/ui" "$WWW_DIR/$PLUGIN"
cp "$HOME_DIR/src/ui/icon.png" "/data/plugin/www/icon/${PLUGIN}.icon"
chown "${USER_NAME}:${USER_NAME}" "/data/plugin/www/icon/${PLUGIN}.icon"

for f in /etc/config/plugin /data/etc/upper/config/plugin; do
  if [ -f "$f" ]; then
    python3 - "$f" "$USER_NAME" "$PORT" <<'PY'
import json, sys
path, user, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
with open(path, encoding='utf-8') as f: data = json.load(f)
data.setdefault('ports', {})['motrix'] = {user: port}
with open(path, 'w', encoding='utf-8') as f: json.dump(data, f, ensure_ascii=False, indent=1)
PY
  fi
done

cat > /etc/systemd/system/motrix-restore.service <<UNIT
[Unit]
Description=Restore Xiaomi NAS Motrix plugin entry
Requires=docker.service
After=network.target docker.service
ConditionPathExists=$BACKUP_DIR/restore.sh
ConditionPathIsDirectory=!$BACKUP_DIR/owner/inactive

[Service]
Type=oneshot
TimeoutStartSec=180
Restart=on-failure
RestartSec=5
ExecStart=/bin/sh $BACKUP_DIR/restore.sh $UID_NUM

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable motrix-restore.service >/dev/null

echo '==> Install same-origin Web UI bridge'
MOTRIX_NGINX_TEMPLATE="$BACKUP_DIR/motrix/motrix-nginx.conf.tmpl" \
  /bin/sh "$BACKUP_DIR/motrix/install-web-proxy.sh" "$UID_NUM" "$NAS_IP"

echo '==> Wait for health'
i=0
while [ "$i" -lt 60 ]; do
  if curl -fsS --max-time 2 http://127.0.0.1:8080/healthz; then
    if [ -n "$OLD_CONTAINER" ]; then "$DOCKER" rm "$OLD_CONTAINER" >/dev/null; fi
    echo; echo "Motrix ready through NAS plugin (local service: http://127.0.0.1:${PORT}/)"
    exit 0
  fi
  sleep 2
  i=$((i+1))
done
"$DOCKER" logs --tail 50 "$CONTAINER" >&2
if [ -n "$OLD_CONTAINER" ]; then
  "$DOCKER" rm -f "$CONTAINER" >/dev/null 2>&1 || true
  "$DOCKER" rename "$OLD_CONTAINER" "$CONTAINER"
  "$DOCKER" start "$CONTAINER" >/dev/null
  /bin/sh "$BACKUP_DIR/ensure-egress.sh"
  echo 'Previous Motrix container restored' >&2
fi
echo 'Motrix did not become healthy' >&2
exit 1
