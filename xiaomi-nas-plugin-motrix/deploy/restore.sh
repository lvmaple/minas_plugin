#!/bin/sh
set -eu
# All plugins share .list and nginx configuration. Serialize only boot recovery.
if [ "${MINAS_PLUGIN_RESTORE_LOCKED:-0}" != 1 ]; then
    exec python3 - "$0" "$@" <<'PYLOCK'
import fcntl, os, subprocess, sys
os.makedirs("/run/lock", exist_ok=True)
with open("/run/lock/minas-plugin-restore.lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    result = subprocess.run(["/bin/sh", *sys.argv[1:]],
                            env=dict(os.environ, MINAS_PLUGIN_RESTORE_LOCKED="1"))
    sys.exit(result.returncode)
PYLOCK
fi
UID_NUM="${1:?Usage: sh restore.sh <NAS_UID>}"
USER_NAME="u${UID_NUM}"
BACKUP=/data/backup/plugins/motrix
[ ! -d "$BACKUP/owner/inactive" ] || exit 0
HOME_DIR="/home/${USER_NAME}/plugin/motrix"
LIST_FILE="/data/plugin/${USER_NAME}.list"
RECOVERY_BUNDLE="$(python3 - "$HOME_DIR" "$BACKUP" "$LIST_FILE" <<'PYHOME'
from pathlib import Path
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

home, backup, list_path = map(Path, sys.argv[1:])
required = ('INFO', 'scripts/control', 'src/files/web_proxy.py', 'src/ui/config',
            'src/ui/icon.png', 'src/ui/index.html', 'src/ui/motrix.cgi')

def complete(path):
    if not all((path / name).is_file() for name in required):
        return False
    try:
        return all(isinstance(json.loads((path / name).read_text(encoding='utf-8')), dict)
                   for name in ('INFO', 'src/ui/config'))
    except (OSError, ValueError):
        return False

def recovery_sources():
    for bundle in (backup / 'motrix', backup / '.motrix-previous'):
        if not bundle.is_dir() or bundle.is_symlink():
            continue
        metadata = bundle.lstat()
        # Only the administrator's private bundle can supply paired registration and helpers.
        if ((bundle / 'home').is_dir() and metadata.st_uid == os.geteuid()
                and stat.S_IMODE(metadata.st_mode) == 0o700):
            source, settings = bundle / 'home', bundle
        else:
            source, settings = bundle, backup
        try:
            entry = json.loads((settings / 'list-entry.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        registration = entry.get('motrix') if isinstance(entry, dict) else None
        if (isinstance(registration, dict) and all(isinstance(registration.get(key, {}), dict)
                                                   for key in ('info', 'frontend')) and complete(source)):
            yield source, settings

def repair(snapshot):
    home.parent.mkdir(parents=True, exist_ok=True)
    previous = home.with_name('.motrix-repair-previous')
    with tempfile.TemporaryDirectory(prefix='.motrix-repair-', dir=home.parent) as staging:
        candidate = Path(staging) / 'home'
        # Retain the snapshot's ownership, including the root-owned verifier tmp directory.
        subprocess.run(['cp', '-a', str(snapshot), str(candidate)], check=True)
        if not complete(candidate):
            raise SystemExit('Motrix restore: copied plugin is incomplete')

        if not home.exists() and previous.is_dir():
            previous.rename(home)
        if not home.exists():
            candidate.rename(home)
            return

        for name in ('etc', 'var', 'tmp'):
            original, restored = home / name, candidate / name
            if not (restored.exists() or restored.is_symlink()):
                continue
            if not (original.exists() or original.is_symlink()):
                restored.rename(original)
            elif (name == 'tmp' and original.is_dir() and not original.is_symlink()
                  and restored.is_dir() and not restored.is_symlink()):
                expected = restored.stat()
                if expected.st_uid == os.geteuid() and stat.S_IMODE(expected.st_mode) == 0o770:
                    fd = os.open(original, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        actual = os.fstat(fd)
                        if (actual.st_uid, actual.st_gid) != (expected.st_uid, expected.st_gid):
                            os.fchown(fd, expected.st_uid, expected.st_gid)
                        if stat.S_IMODE(actual.st_mode) != 0o770:
                            os.fchmod(fd, 0o770)
                    finally:
                        os.close(fd)

        managed = tuple(name for name in ('src', 'scripts', 'licenses', 'INFO') if (candidate / name).exists())
        parked = Path(staging) / 'old-files'
        parked.mkdir()
        removed, published = [], []
        try:
            # Leave INFO absent until the other managed files are in place.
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

if list_path.is_file():
    registered = json.loads(list_path.read_text(encoding='utf-8')).get('motrix')
    if isinstance(registered, dict) and (registered.get('enable') is False or registered.get('install') is False):
        sys.exit(0)

sources = list(recovery_sources())
selected = sources[0] if sources else None
if complete(home):
    info = (home / 'INFO').read_bytes()
    matching = next(((source, bundle) for source, bundle in sources if (source / 'INFO').read_bytes() == info), None)
    if matching:
        selected = matching
        snapshot = selected[0]
        if not all((home / path.relative_to(snapshot)).is_file()
                   for path in (snapshot / 'src').rglob('*') if path.is_file()):
            repair(snapshot)
elif selected:
    repair(selected[0])
else:
    raise SystemExit('Motrix restore: recovery snapshot is missing or incomplete')

for orphan in home.parent.glob('.motrix-*'):
    if re.fullmatch(r'\.motrix-(?:deploy|repair)-[a-z0-9_]{8}', orphan.name):
        try:
            metadata = orphan.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISDIR(metadata.st_mode) and metadata.st_uid == os.geteuid()
                and stat.S_IMODE(metadata.st_mode) == 0o700):
            shutil.rmtree(orphan)
print(selected[1] if selected else backup)
PYHOME
)"
[ -n "$RECOVERY_BUNDLE" ] || exit 0
mkdir -p "/data/plugin/www/${USER_NAME}" /data/plugin/www/icon
ln -sfn "$HOME_DIR/src/ui" "/data/plugin/www/${USER_NAME}/motrix"
cp "$HOME_DIR/src/ui/icon.png" /data/plugin/www/icon/motrix.icon
chown "${USER_NAME}:${USER_NAME}" /data/plugin/www/icon/motrix.icon
REGISTERED="$(python3 - "$LIST_FILE" "$RECOVERY_BUNDLE/list-entry.json" "$HOME_DIR" "$BACKUP/boot_registration.py" <<'PY'
import json
from pathlib import Path
import runpy
import sys

path, entry_path, home, boot_registration = map(Path, sys.argv[1:])
listing = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
live_entry = listing.get('motrix')
if isinstance(live_entry, dict) and (live_entry.get('enable') is False or live_entry.get('install') is False):
    sys.exit(0)
saved = json.loads(entry_path.read_text(encoding='utf-8'))
entry = saved.get('motrix', {})
if isinstance(entry, dict) and isinstance(entry.get('info'), dict):
    info_path = home / 'INFO'
    info = json.loads(info_path.read_text(encoding='utf-8'))
    registered = entry['info']
    if {key: value for key, value in registered.items() if key != 'timestamp'} != {
            key: value for key, value in info.items() if key != 'timestamp'}:
        entry['changetime'] = int(info_path.stat().st_mtime)
        info['timestamp'] = entry['changetime']
        entry['info'] = info
    entry['frontend'] = json.loads((home / 'src/ui/config').read_text(encoding='utf-8'))
listing.update(saved)
runpy.run_path(str(boot_registration))['write_json'](path, listing)
print('1')
PY
)"
[ "$REGISTERED" = 1 ] || exit 0
/data/docker/docker start motrix-server >/dev/null
PROXY_BUNDLE="$RECOVERY_BUNDLE"
if [ ! -f "$PROXY_BUNDLE/install-web-proxy.sh" ] || [ ! -f "$PROXY_BUNDLE/motrix-nginx.conf.tmpl" ]; then
  PROXY_BUNDLE="$BACKUP"
fi
if [ -f "$PROXY_BUNDLE/install-web-proxy.sh" ]; then
  NAS_IP="${2:-}"
  if [ -z "$NAS_IP" ]; then
    # systemd 只传 UID；本机默认路由出口地址即 WebDAV/客户端可达地址
    NAS_IP="$(ip route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n1)"
  fi
  if [ -z "$NAS_IP" ]; then
    NAS_IP="$(hostname -I 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/ && $i !~ /^127\./) {print $i; exit}}')"
  fi
  if [ -z "$NAS_IP" ]; then
    NAS_IP="$(ip -4 addr show scope global 2>/dev/null | awk '/inet / {sub(/\/.*/, "", $2); print $2; exit}')"
  fi
  if [ -z "$NAS_IP" ]; then
    echo 'Motrix restore: cannot determine NAS IPv4 address; proxy restoration failed and can be retried' >&2
    exit 1
  fi
  MOTRIX_SKIP_SERVICE_START=1 MOTRIX_NGINX_TEMPLATE="$PROXY_BUNDLE/motrix-nginx.conf.tmpl" \
    /bin/sh "$PROXY_BUNDLE/install-web-proxy.sh" "$UID_NUM" "$NAS_IP"
  # Queue the restart after this unit so even a running proxy refreshes the outbound rule.
  systemctl --no-block restart motrix-web-proxy.service
fi
