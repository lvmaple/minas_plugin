#!/usr/bin/env python3
"""Opt in to one shared startup reconciler without running it during install."""

import argparse
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import sys
import tempfile


ROOT = Path('/data/backup/plugins/startup')
DOCKER_WAIT = Path('/etc/systemd/system/docker.service.d/50-minas-pool.conf')
DOCKER_EVENT = Path('/etc/syshotplug/docker/45.minas-plugin-startup')
DOCKER_HOOK = '''#!/bin/sh
[ "${ACTION:-}" = up ] || exit 0
exec /usr/bin/python3 -I -B /data/backup/plugins/startup/reconcile.py --apply --source docker
'''
# Pool events may run their hooks one after another: stay behind the firmware's
# plugin boot (40.plugin) and ahead of owner hooks near 98/99 that may never exit.
EVENT = Path('/etc/syshotplug/pool/45.minas-plugin-startup')
PLUGINS = ('sysmon', 'pcbackup', 'dockerctl', 'motrix')
HOOK = '''#!/bin/sh
[ "${ACTION:-}" = mounted ] || exit 0
/usr/bin/python3 -I -B /data/backup/plugins/startup/reconcile.py --apply --source pool \
    </dev/null >/dev/null 2>&1 &
exit 0
'''


def secure_dir(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    s = path.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o022:
        raise ValueError('installation directory is not root-controlled')


def validate_destination(path):
    if os.path.lexists(path):
        s = path.lstat()
        if not stat.S_ISREG(s.st_mode) or s.st_uid != 0 or s.st_nlink != 1 or s.st_mode & 0o022:
            raise ValueError(f'refusing unsafe destination: {path.name}')


def atomic_write(path, data, mode):
    validate_destination(path)
    fd, name = tempfile.mkstemp(prefix='.startup-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            os.fchmod(out.fileno(), mode)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


def install(uid, plugins, event, source, *, docker_wait=False):
    for parent in reversed(ROOT.parents):
        secure_dir(parent)
    secure_dir(ROOT, create=True)
    links = [(EVENT, str(ROOT / 'pool-event.sh'))] if event else []
    if docker_wait:
        links.append((DOCKER_EVENT, str(ROOT / 'docker-event.sh')))
    for link, target in links:
        secure_dir(link.parent)
        if os.path.lexists(link) and (not link.is_symlink() or os.readlink(link) != target):
            raise ValueError(f'event name is occupied by another entry: {link}')
    body = source.read_bytes()
    compile(body, 'reconcile.py', 'exec')
    config = (json.dumps({'uid': uid, 'plugins': list(plugins)}) + '\n').encode()
    files = ((ROOT / 'reconcile.py', body, 0o600),
             (ROOT / 'pool-event.sh', HOOK.encode('ascii'), 0o700),
             (ROOT / 'config.json', config, 0o600))
    if docker_wait:
        secure_dir(DOCKER_WAIT.parent, create=True)
        condition = (f'[Service]\nExecCondition=/usr/bin/python3 -I -B '
                     f'{ROOT}/reconcile.py --wait-docker-pool\n').encode()
        files += ((DOCKER_WAIT, condition, 0o644),
                  (ROOT / 'docker-event.sh', DOCKER_HOOK.encode('ascii'), 0o700))
    for path, _, _ in files:
        validate_destination(path)
    for path, data, mode in files:
        atomic_write(path, data, mode)
    for link, target in links:
        if not os.path.lexists(link):
            os.symlink(target, link)


def check_registrations(uid, plugins, check, home_root=Path('/home'), data_root=Path('/data/plugin')):
    import pwd  # NAS-only account lookup; importing the installer for tests is portable.

    user = f'u{uid}'
    try:
        account = pwd.getpwnam(user)
    except KeyError as exc:
        raise ValueError('plugin user does not exist on this NAS') from exc
    groups = os.getgrouplist(user, account.pw_gid)
    entries = json.loads((data_root / f'{user}.list').read_text(encoding='utf-8'))
    if not isinstance(entries, dict):
        raise ValueError('plugin list is not a JSON object')
    check_files = runpy.run_path(str(Path(__file__).with_name('reconcile.py')))['check_plugin_files']
    for plugin in plugins:
        home = home_root / user / 'plugin' / plugin
        entry = entries.get(plugin)
        if (not isinstance(entry, dict) or entry.get('install') is not True
                or entry.get('enable') is not True):
            raise ValueError(f'{plugin}: install and enable the plugin, or omit it from --plugins')
        resource = entry.get('resource')
        if not isinstance(resource, dict) or resource.get('mpk') != str(home / 'INFO'):
            raise ValueError(f'{plugin}: registration does not point to the supported install layout')
        try:
            check_files(home, plugin)
            check(home, plugin, account.pw_gid, uid=account.pw_uid, groups=groups)
        except (OSError, ValueError) as exc:
            raise ValueError(f'{plugin}: {exc}; redeploy the local plugin before enabling recovery') from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--uid', required=True, help='NAS plugin user number, without u')
    parser.add_argument('--plugins', nargs='+', choices=PLUGINS, default=PLUGINS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--pool-event', action='store_true', help='register the firmware pool event if supported')
    mode.add_argument('--check-only', action='store_true', help='check existing packages and registration without installing')
    parser.add_argument('--docker-wait', action='store_true',
                        help='gate Docker on the configured Btrfs pool before its first write')
    args = parser.parse_args(argv)
    if args.docker_wait and not (args.pool_event or args.check_only):
        parser.error('--docker-wait requires --pool-event or --check-only')
    if not re.fullmatch(r'[1-9][0-9]{0,19}', args.uid):
        parser.error('--uid must be a nonzero NAS user number')
    if len(args.plugins) != len(set(args.plugins)):
        parser.error('--plugins must not contain duplicates')
    try:
        if os.geteuid() != 0:
            raise ValueError('root is required')
        here = Path(__file__).resolve().parent
        check = runpy.run_path(str(here / 'boot_registration.py'))['check']
        check_registrations(args.uid, args.plugins, check)
        if args.docker_wait:
            nas = runpy.run_path(str(here / 'reconcile.py'))['Nas']()
            root = nas.configured_root()
            if root is None or not nas.mounted_pool(root):
                raise ValueError('verify the configured Docker data root on the writable Btrfs pool first')
        if args.check_only:
            print('Selected plugins meet the local cold-boot registration checks.')
            return 0
        install(args.uid, args.plugins, args.pool_event, here / 'reconcile.py', docker_wait=args.docker_wait)
        if args.docker_wait:
            if subprocess.run(['/usr/bin/systemctl', 'daemon-reload']).returncode:
                raise OSError('Docker condition written but systemd reload failed')
    except (OSError, ValueError, SyntaxError) as exc:
        print(f'Recovery install not completed: {exc}', file=sys.stderr)
        return 1
    print('Shared recovery installed; no services were started or restarted.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
