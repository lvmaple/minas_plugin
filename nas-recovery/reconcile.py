#!/usr/bin/env python3
"""Reconcile owner-enabled plugins after the system storage pool is ready."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from typing import FrozenSet, NamedTuple, Optional


PLUGINS = {
    'sysmon': 'sysmon.service',
    'pcbackup': 'pcbackup.service',
    'dockerctl': 'dockerctl.service',
    'motrix': 'motrix-web-proxy.service',
}
DOCKER_DEPENDENTS = frozenset({'dockerctl', 'motrix'})
POOL = Path('/nas/mnt/pa0')
PLUGIN_HOME_ROOT = Path('/home')
PLUGIN_BACKUPS = Path('/data/backup/plugins')
CONFIG = Path('/data/backup/plugins/startup/config.json')
STATE = Path('/run/minas-plugin-startup')
LOG = CONFIG.with_name('recovery.log')
BASELINE = CONFIG.with_name('docker-baseline.json')
RESTART_ACTION = 'docker-restart'
MOTRIX_EGRESS_ACTION = 'motrix-egress-refresh'
CONTAINER_ID = re.compile(r'[0-9a-f]{64}')
SYSTEMCTL = '/usr/bin/systemctl'
DOCKER = '/data/docker/docker'
SOCKET = 'unix:///var/run/docker.sock'
STARTUP_WINDOW = 600  # Neither a periodic restart policy nor an uninstall recovery.
RESUME_WINDOW = 30  # A restarted daemon has this long to prove it reopened the pool.
POOL_WAIT = 60  # Bound the cold-boot wait in docker.service's ExecCondition.
DATABASES = {'metadata.db', 'metadata_v2.db', 'containerdmeta.db', 'snapshots.db', 'cache.db'}


def read_config(path):
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('recovery configuration must be a JSON object')
    uid, plugins = data.get('uid'), data.get('plugins')
    if not isinstance(uid, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', uid):
        raise ValueError('uid must be a nonzero NAS user number')
    if (not isinstance(plugins, list) or not plugins
            or any(not isinstance(p, str) or p not in PLUGINS for p in plugins)
            or len(plugins) != len(set(plugins))):
        raise ValueError('plugins must be a unique, nonempty list of supported plugin IDs')
    return uid, frozenset(plugins)


def pool_mount(mountinfo, here, pool_id, data_id):
    """Use mount IDs: Btrfs major:minor can differ from stat(2)'s st_dev."""
    if not pool_id or data_id != pool_id:
        return False
    for line in mountinfo.splitlines():
        mount, sep, filesystem = line.partition(' - ')
        a, b = mount.split(), filesystem.split()
        if (sep and len(a) >= 6 and len(b) >= 3 and a[0] == pool_id and a[4] == here.as_posix()):
            return b[0] == 'btrfs' and 'rw' in a[5].split(',') and 'rw' in b[2].split(',')
    return False


def fd_mount_id(fd):
    for line in Path(f'/proc/self/fdinfo/{fd}').read_text(encoding='ascii').splitlines():
        if line.startswith('mnt_id:'):
            return line.split(':', 1)[1].strip()
    return None


def mount_id(path):
    fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return fd_mount_id(fd)
    finally:
        os.close(fd)


@contextmanager
def pool_directory(path, mount, *, dir_fd=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        if fd_mount_id(fd) != mount:
            raise ValueError('container directory is outside the verified pool mount')
        yield fd
    finally:
        os.close(fd)


def load_json(stream):
    content = stream.read(8 * 1024 * 1024 + 1)
    if len(content) <= 8 * 1024 * 1024:
        data = json.loads(content)
        if isinstance(data, dict):
            return data
    raise ValueError('expected a bounded JSON object')


def read_json(path):
    # A missing, unreadable or concurrently replaced list is not authorization to start.
    try:
        with path.open('rb') as src:
            return load_json(src)
    except (OSError, ValueError):
        return {}


def parse_container_ids(items):
    if not isinstance(items, list) or any(not isinstance(i, str) or not CONTAINER_ID.fullmatch(i) for i in items):
        return None
    ids = frozenset(items)
    return ids if len(ids) == len(items) else None


def eligible(entries, selected):
    return [p for p in PLUGINS if p in selected and isinstance(entries.get(p), dict)
            and entries[p].get('install') is True and entries[p].get('enable') is True]


def plugin_backend(home, plugin):
    filename = 'web_proxy.py' if plugin == 'motrix' else 'httpd.py'
    return home / 'src' / 'files' / filename


def check_plugin_files(home, plugin):
    source, scripts = home / 'src', home / 'scripts'
    files, ui = source / 'files', source / 'ui'
    for path in (home, source, files, ui, scripts):
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise ValueError(f'{path} must be a real directory')
    for path, mode in ((home / 'INFO', os.R_OK), (plugin_backend(home, plugin), os.R_OK),
                       (ui / f'{plugin}.cgi', os.X_OK), (scripts / 'control', os.X_OK)):
        if not stat.S_ISREG(path.lstat().st_mode) or not os.access(path, mode):
            access = 'execute' if mode == os.X_OK else 'read'
            raise ValueError(f'{path.relative_to(home)} must be a regular file with {access} access')


def unit_enabled(unit):
    return (unit.get('LoadState'), unit.get('UnitFileState')) == ('loaded', 'enabled')


def can_start(unit):
    # A process that ran and was stopped this boot is not a missing startup.
    return (unit_enabled(unit) and unit.get('ActiveState') == 'inactive'
            and unit.get('ExecMainStartTimestampMonotonic') == '0')


def unit_matches_plugin(unit, uid, plugin):
    home = PLUGIN_HOME_ROOT / f'u{uid}' / 'plugin' / plugin
    commands = re.findall(r'\bargv\[\]=(.*?)\s+;', unit.get('ExecStart', ''))
    return len(commands) == 1 and commands[0].split(maxsplit=2)[1:2] == [str(plugin_backend(home, plugin))]


class DockerSnapshot(NamedTuple):
    pid: str
    total: int
    running: int
    on_pool: Optional[bool]
    ids: Optional[FrozenSet[str]]


class Nas:
    def command(self, *args, timeout=6):
        try:
            p = subprocess.run(args, capture_output=True, text=True, errors='replace',
                               timeout=timeout, check=False)
            return p.stdout.strip() if p.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            return None

    def registration(self, uid):
        return read_json(Path(f'/data/plugin/u{uid}.list'))

    def installed_files(self, uid, plugin, entry):
        if (PLUGIN_BACKUPS / plugin / 'owner/inactive').exists():
            return False
        home = PLUGIN_HOME_ROOT / f'u{uid}' / 'plugin' / plugin
        info = home / 'INFO'
        resource = entry.get('resource')
        if not isinstance(resource, dict) or resource.get('mpk') != str(info):
            return False
        try:
            check_plugin_files(home, plugin)
        except (OSError, ValueError):
            return False
        metadata = read_json(info)
        return metadata.get('plugin') == plugin and metadata.get('system') is False

    def backup_state_exists(self):
        return Path('/data/backup/plugins/pcbackup/state').is_dir()

    def mounted_pool(self, path=POOL):
        try:
            here, target = mount_id(POOL), mount_id(path)
            info = Path('/proc/self/mountinfo').read_text(encoding='utf-8', errors='replace')
            return here if pool_mount(info, POOL, here, target) else None
        except OSError:
            return None

    def unit(self, name):
        keys = ('LoadState', 'UnitFileState', 'ActiveState', 'MainPID',
                'ExecMainStartTimestampMonotonic', 'ExecStart')
        text = self.command(SYSTEMCTL, 'show', name, *(val for key in keys for val in ('-p', key)))
        return dict(line.split('=', 1) for line in (text or '').splitlines() if '=' in line)

    def configured_root(self):
        uci = next((p for p in ('/sbin/uci', '/usr/sbin/uci', '/usr/bin/uci', '/bin/uci')
                    if os.path.isfile(p)), None)
        if not uci:
            return None
        text = self.command(uci, '-q', 'get', 'mi_docker.globals.data_root')
        if not text or not text.startswith('/'):
            return None
        path = Path(text)
        try:
            if path.resolve() == path and POOL in path.parents:
                return path
        except OSError:
            pass
        return None

    def docker_info(self):
        text = self.command(DOCKER, '-H', SOCKET, 'info', '--format',
                            '{{.DockerRootDir}}\t{{.Containers}}\t{{.ContainersRunning}}')
        args = (text or '').split('\t')
        if len(args) == 3 and args[1].isascii() and args[1].isdecimal() and args[2].isascii() and args[2].isdecimal():
            return Path(args[0]), int(args[1]), int(args[2])
        return None

    def docker_ids(self):
        text = self.command(DOCKER, '-H', SOCKET, 'ps', '--all', '--no-trunc', '--format', '{{.ID}}')
        return parse_container_ids(text.splitlines()) if text is not None else None

    def docker_storage(self, root, pid):
        if not pid.isascii() or not pid.isdecimal() or int(pid) < 2:
            return None
        try:
            expected = root.stat().st_dev
            # Do not infer "tmpfs" just because a database is on a different device.
            transient = None
            nas_root = Path('/nas')
            fallback_id = mount_id(nas_root)
            for line in Path('/proc/self/mountinfo').read_text().splitlines():
                left, sep, right = line.partition(' - ')
                a, b = left.split(), right.split()
                if sep and len(a) >= 5 and b and a[0] == fallback_id and a[4] == str(nas_root) and b[0] == 'tmpfs':
                    transient = nas_root.stat().st_dev
                    break
            found = set()
            for fd in Path(f'/proc/{pid}/fd').iterdir():
                try:
                    target = Path(os.readlink(fd))
                    if root not in target.parents or target.name not in DATABASES:
                        continue
                    s = fd.stat()
                    if stat.S_ISREG(s.st_mode):
                        # Before the pool mount, root.stat() also points to tmpfs.
                        found.add(False if s.st_dev == transient else True if s.st_dev == expected else None)
                except FileNotFoundError:  # An unrelated descriptor may close during enumeration.
                    continue
            return found.pop() if len(found) == 1 else None
        except OSError:
            return None

    def on_disk_container_ids(self, root, mount):
        ids = set()
        try:
            with pool_directory(root, mount) as data, pool_directory('containers', mount, dir_fd=data) as containers:
                for container_id in os.listdir(containers):
                    if not CONTAINER_ID.fullmatch(container_id):
                        continue
                    with pool_directory(container_id, mount, dir_fd=containers) as container:
                        fd = os.open('config.v2.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=container)
                        with os.fdopen(fd, 'rb') as stream:
                            if not stat.S_ISREG(os.fstat(fd).st_mode) or fd_mount_id(fd) != mount:
                                return None
                            if load_json(stream).get('ID') != container_id:
                                return None
                    ids.add(container_id)
        except (OSError, ValueError):
            return None
        return frozenset(ids)

    def first_docker_disk_ready(self, root, mount):
        if self.on_disk_container_ids(root, mount) is not None:
            return True
        # Docker creates containers/ itself on a pristine data root.
        try:
            with pool_directory(root, mount) as data:
                return not os.listdir(data)
        except (OSError, ValueError):
            return False

    def docker_baseline(self, root):
        return read_baseline(BASELINE, root)

    def uptime(self):
        return float(Path('/proc/uptime').read_text(encoding='ascii').split()[0])

    def service(self, action, name):
        return self.command(SYSTEMCTL, action, name, timeout=50) is not None

    def load_pool_condition(self):
        # RP05 loads the first Docker unit before the /etc overlay is visible.
        if self.command(SYSTEMCTL, 'daemon-reload', timeout=12) is None:
            return False
        condition = self.command(SYSTEMCTL, 'show', 'docker.service', '-p', 'ExecCondition', '--value')
        return f'/usr/bin/python3 -I -B {CONFIG.parent}/reconcile.py --wait-docker-pool' in (condition or '')

    def queue_docker_restart(self):
        return self.command(SYSTEMCTL, '--no-block', 'try-restart', 'docker.service') is not None

    def motrix_available(self):
        return self.command(DOCKER, '-H', SOCKET, 'inspect', '--type', 'container',
                            '--format', '{{.State.Status}}', 'motrix-server') == 'running'


def snapshot(nas, root, mount, *, with_ids=False):
    """Only trust a consistent configured root, daemon process and mounted pool."""
    if nas.configured_root() != root or nas.mounted_pool(root) != mount:
        return None
    unit = nas.unit('docker.service')
    if not unit_enabled(unit) or unit.get('ActiveState') != 'active':
        return None
    pid = unit.get('MainPID', '')
    info = nas.docker_info()
    if not info or info[0] != root or not 0 <= info[2] <= info[1]:
        return None
    on_pool = nas.docker_storage(root, pid)
    total, running = info[1:]
    ids = None
    if with_ids or (on_pool is False and total == 0):
        ids = nas.docker_ids()
        if ids is None or len(ids) != total:
            return None
    if nas.mounted_pool(root) != mount:
        return None
    current = nas.unit('docker.service')
    if (not unit_enabled(current) or current.get('ActiveState') != 'active'
            or current.get('MainPID') != pid):
        return None
    return DockerSnapshot(pid, total, running, on_pool, ids)


def settled_snapshot(nas, root, mount):
    """Two equal reads: restart policies keep changing the running count in between."""
    observed = snapshot(nas, root, mount, with_ids=True)
    again = snapshot(nas, root, mount, with_ids=True) if observed else None
    if again and again._replace(running=0) == observed._replace(running=0):
        return observed
    return None


def verified_pool_snapshot(nas, root, mount):
    observed = settled_snapshot(nas, root, mount)
    if (observed and observed.on_pool is True and observed.ids
            and observed.ids == nas.on_disk_container_ids(root, mount)):
        return observed
    return None


def verify_reopened_pool(nas, root, mount, expected, report, *, previous_pid=None, wait=0):
    """A restarted daemon gets time to answer; a stable answer is final."""
    deadline = time.monotonic() + wait
    while True:
        after = settled_snapshot(nas, root, mount) if expected else None
        if after is not None or not expected or time.monotonic() >= deadline:
            break
        time.sleep(1)
    reopened = bool(after and after.on_pool is True and after.ids == expected
                    and after.pid != previous_pid
                    and after.ids == nas.on_disk_container_ids(root, mount))
    report('docker', 'pool_reopened' if reopened else 'restart_not_verified')
    return reopened


def pool_data_loaded(nas, root, mount, observed):
    return observed.on_pool is True and (
        observed.total != 0 or nas.on_disk_container_ids(root, mount) == frozenset())


def early_docker(nas, uid, selected, claim, report, attempted):
    """Handle the firmware's first Docker up event before its central container is created."""
    if attempted(RESTART_ACTION) or not 0 <= nas.uptime() <= STARTUP_WINDOW:
        return
    root = nas.configured_root()
    if root is None or nas.mounted_pool(root) is not None:
        return
    if not nas.docker_baseline(root):
        report('docker', 'pre_mount_baseline_missing')
        return
    # An early empty daemon has no user workloads. Never queue a restart if
    # its database is elsewhere or if even one stopped container is present.
    observed = snapshot(nas, root, None)
    if not observed or observed.on_pool is not False or observed.ids != frozenset():
        report('docker', 'early_storage_not_verified_empty')
        return
    if not nas.load_pool_condition():
        report('docker', 'pool_condition_unavailable')
        return
    entries = nas.registration(uid)
    if not any(nas.installed_files(uid, p, entries[p]) and unit_enabled(nas.unit(PLUGINS[p]))
               for p in eligible(entries, selected & DOCKER_DEPENDENTS)):
        report('docker', 'early_dependents_not_ready')
        return
    if snapshot(nas, root, None) != observed or nas.docker_ids() != frozenset():
        report('docker', 'early_state_changed')
        return
    if claim(RESTART_ACTION):
        # Do not block the service's own post-start callback. The mounted
        # handler subsequently verifies disk and API IDs against the baseline.
        queued = nas.queue_docker_restart()
        report('docker', 'empty_tmpfs_deferred' if queued else 'restart_failed')


def wait_docker_pool(nas):
    """Run before dockerd_prepare.sh. Never touch the socket or create the data root."""
    started = time.monotonic()
    while True:
        root = nas.configured_root()
        if root is not None and nas.mounted_pool(root):
            print(f'Docker data root on writable Btrfs after {time.monotonic() - started:.1f}s')
            return 0
        if time.monotonic() - started >= POOL_WAIT:
            # Exit 1 skips this start. A later pool event can request the first start.
            print('Docker start deferred: data pool not ready', file=sys.stderr)
            return 1
        time.sleep(1)


def reconcile_docker(nas, apply, claim, report, *, still_needed, attempted):
    root = nas.configured_root()
    mount = nas.mounted_pool(root) if root is not None else None
    if not mount:
        report('docker', 'pool_or_data_root_not_ready')
        return None
    unit = nas.unit('docker.service')
    # The mounted callback may race the original start now waiting for this pool.
    # Join that start without consuming another start/restart attempt.
    if apply and unit.get('ActiveState') == 'activating':
        deadline = time.monotonic() + RESUME_WINDOW
        while unit.get('ActiveState') == 'activating' and time.monotonic() < deadline:
            time.sleep(1)
            unit = nas.unit('docker.service')
    if not unit_enabled(unit):
        report('docker', 'service_not_enabled')
        return None
    if attempted(RESTART_ACTION):
        if verify_reopened_pool(nas, root, mount, nas.docker_baseline(root), report):
            return root, mount
        return None
    if can_start(unit) and not attempted('docker') and nas.first_docker_disk_ready(root, mount):
        if not apply:
            report('docker', 'would_start_after_mount')
        elif (still_needed() and nas.configured_root() == root and nas.mounted_pool(root) == mount
              and can_start(nas.unit('docker.service'))
              and nas.uptime() <= STARTUP_WINDOW and claim('docker')):
            report('docker', 'start_ok' if nas.service('start', 'docker.service') else 'start_failed')
    observed = snapshot(nas, root, mount)
    if observed is None:
        report('docker', 'waiting_for_daemon')
        return None
    if observed.on_pool is True:
        if not pool_data_loaded(nas, root, mount, observed):
            report('docker', 'original_containers_not_loaded')
            return None
        if not apply:
            report('docker', 'pool_ready')
        return root, mount
    if (observed.on_pool is not False or observed.ids != frozenset()
            or not 0 <= nas.uptime() <= STARTUP_WINDOW):
        report('docker', 'storage_unverified_or_restart_unsafe')
        return None
    expected = nas.docker_baseline(root)
    if not expected or nas.on_disk_container_ids(root, mount) != expected:
        report('docker', 'container_baseline_missing_or_mismatched')
        return None
    if attempted('docker'):
        if not apply:
            report('docker', 'action_already_attempted')
        return None
    if not apply:
        report('docker', 'would_reopen_pool')
        return None
    # Read the container list again after the final systemd query.
    if (nas.on_disk_container_ids(root, mount) != expected or not still_needed()
            or snapshot(nas, root, mount) != observed or nas.docker_ids() != observed.ids
            or not 0 <= nas.uptime() <= STARTUP_WINDOW
            or not claim('docker') or not claim(RESTART_ACTION)):
        report('docker', 'restart_skipped')
        return None
    # A concurrent stop must leave Docker inactive. Log after sending the request.
    requested = nas.service('try-restart', 'docker.service')
    report('docker', 'reopening_pool')
    if not requested:
        report('docker', 'restart_failed')
        return None
    # systemd reports the restart before the new daemon necessarily answers.
    if verify_reopened_pool(nas, root, mount, expected, report, previous_pid=observed.pid, wait=RESUME_WINDOW):
        return root, mount
    return None


def reconcile(nas, uid, selected, apply, claim, report, *, attempted):
    if not 0 <= nas.uptime() <= STARTUP_WINDOW:
        if not apply:
            report('startup', 'outside_startup_window')
        return
    entries = nas.registration(uid)
    plugins = eligible(entries, selected)
    ready = {plugin for plugin in plugins if nas.installed_files(uid, plugin, entries[plugin])}
    for plugin in plugins:
        if plugin not in ready:
            report(plugin, 'installed_files_missing')
    docker_dependents = ready & DOCKER_DEPENDENTS

    def still_installed(plugin):
        entries = nas.registration(uid)
        return plugin in eligible(entries, selected) and nas.installed_files(uid, plugin, entries[plugin])

    def plugin_unit(plugin):
        unit = nas.unit(PLUGINS[plugin])
        return unit if unit_matches_plugin(unit, uid, plugin) else {}

    def docker_still_needed():
        entries = nas.registration(uid)
        for plugin in eligible(entries, docker_dependents):
            if not nas.installed_files(uid, plugin, entries[plugin]):
                continue
            unit = plugin_unit(plugin)
            active_or_starting = unit.get('ActiveState') in ('active', 'activating')
            if unit_enabled(unit) and (active_or_starting or (can_start(unit) and not attempted(plugin))):
                return True
        return False

    # Bring up services independent of Docker even if the data pool is absent.
    docker_ready = None
    dockerctl_start_requested = False
    for plugin in PLUGINS:
        if plugin == 'dockerctl' and docker_dependents and docker_still_needed():
            docker_ready = reconcile_docker(nas, apply, claim, report,
                                            still_needed=docker_still_needed, attempted=attempted)
        if plugin not in ready:
            continue
        if plugin == 'pcbackup' and (not nas.mounted_pool() or not nas.backup_state_exists()):
            report(plugin, 'waiting_for_backup_storage')
            continue
        if plugin == 'motrix' and docker_ready and dockerctl_start_requested:
            root, mount = docker_ready
            if attempted(RESTART_ACTION):
                ready_now = verify_reopened_pool(nas, root, mount, nas.docker_baseline(root), report)
            else:
                observed = snapshot(nas, root, mount)
                ready_now = observed is not None and pool_data_loaded(nas, root, mount, observed)
            if not ready_now:
                docker_ready = None
        if plugin in DOCKER_DEPENDENTS and not docker_ready:
            report(plugin, 'waiting_for_docker_storage')
            continue
        # Leave a stopped container stopped; Docker controls its restart policy.
        if plugin == 'motrix' and not nas.motrix_available():
            report(plugin, 'waiting_for_existing_motrix_container')
            continue
        unit = PLUGINS[plugin]
        state = plugin_unit(plugin)
        active = state.get('ActiveState')
        after_correction = plugin == 'motrix' and attempted(RESTART_ACTION)
        if active in ('active', 'activating'):
            if (not after_correction or active != 'active' or not unit_enabled(state)
                    or attempted(MOTRIX_EGRESS_ACTION)):
                continue
            if not apply:
                report(plugin, 'would_refresh_egress')
                continue
            if not still_installed(plugin) or not nas.motrix_available():
                continue
            state = plugin_unit(plugin)
            if (unit_enabled(state) and state.get('ActiveState') == 'active'
                    and nas.uptime() <= STARTUP_WINDOW and claim(MOTRIX_EGRESS_ACTION)):
                refreshed = nas.service('try-restart', unit)
                report(plugin, 'egress_refresh_ok' if refreshed else 'egress_refresh_failed')
            continue
        if not can_start(state):
            report(plugin, 'service_not_available_for_start')
            continue
        if attempted(plugin):
            if not apply:
                report(plugin, 'action_already_attempted')
            continue
        if not apply:
            report(plugin, 'would_start')
            continue
        if not still_installed(plugin) or not can_start(plugin_unit(plugin)):
            continue
        if plugin == 'pcbackup' and (not nas.mounted_pool() or not nas.backup_state_exists()):
            report(plugin, 'waiting_for_backup_storage')
            continue
        if nas.uptime() <= STARTUP_WINDOW and claim(plugin):
            dockerctl_start_requested = plugin == 'dockerctl'
            started = nas.service('start', unit)
            if started and after_correction:
                # A normal start already runs the proxy's egress pre-start hook.
                claim(MOTRIX_EGRESS_ACTION)
            report(plugin, 'start_ok' if started else 'start_failed')


@contextmanager
def state_lock(path):
    import fcntl  # Local development can import this module on Windows.

    path.mkdir(mode=0o700, exist_ok=True)
    s = path.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != 0 or stat.S_IMODE(s.st_mode) != 0o700:
        raise ValueError('unsafe recovery lock directory')
    fd = os.open(path / 'lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def mark(path):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return False
    os.close(fd)
    return True


def validate_directories(directories):
    for directory in directories:
        s = directory.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o022:
            raise ValueError('unsafe recovery directory')


def validate_private_file(s):
    if not stat.S_ISREG(s.st_mode) or s.st_uid != 0 or s.st_nlink != 1 or s.st_mode & 0o077:
        raise ValueError('unsafe recovery file')


def validate_apply_files(config):
    validate_directories(set(config.absolute().parents) | set(LOG.parents))
    for path in (config, LOG, LOG.with_suffix('.log.1')):
        if path != config and not os.path.lexists(path):
            continue
        validate_private_file(path.lstat())


def read_baseline(path, root):
    try:
        validate_directories(path.parents)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            validate_private_file(os.fstat(fd))
            data = load_json(stream)
        if data.get('data_root') == str(root):
            return parse_container_ids(data.get('container_ids')) or None
    except (OSError, ValueError):
        pass
    return None


def record_baseline(nas, path):
    root = nas.configured_root()
    mount = nas.mounted_pool(root) if root is not None else None
    observed = verified_pool_snapshot(nas, root, mount) if mount else None
    if not observed:
        raise ValueError('Docker must be on the verified pool with matching nonempty API and disk container IDs')
    validate_directories(path.parents)
    if os.path.lexists(path):
        validate_private_file(path.lstat())
    fd, name = tempfile.mkstemp(prefix='.docker-baseline-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump({'data_root': str(root), 'container_ids': sorted(observed.ids)}, stream)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


def main(argv=None):
    import logging

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=CONFIG)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--wait-docker-pool', action='store_true',
                      help='docker.service preflight, only check the configured storage mount')
    mode.add_argument('--apply', action='store_true', help='perform the safe actions, not a dry run')
    mode.add_argument('--record-docker-baseline', action='store_true',
                      help='record the matching container IDs of a healthy Docker on the pool')
    parser.add_argument('--source', choices=('check', 'pool', 'periodic', 'docker'), default='check')
    args = parser.parse_args(argv)
    if args.wait_docker_pool:
        return wait_docker_pool(Nas())

    def action_path(action):
        return STATE / f'action-{action}'

    def attempted(action):
        return os.path.lexists(action_path(action))

    try:
        if args.apply or args.record_docker_baseline:
            if os.geteuid() != 0:
                raise ValueError('root is required for state changes')
            validate_apply_files(args.config)
        uid, plugins = read_config(args.config)
        nas = Nas()
        if args.record_docker_baseline:
            with state_lock(STATE) as locked:
                if not locked:
                    print('Docker baseline not recorded: startup reconciliation is busy', file=sys.stderr)
                    return 1
                if 0 <= nas.uptime() <= STARTUP_WINDOW and attempted(RESTART_ACTION):
                    print('Docker baseline not recorded: a correction was attempted in this startup window',
                          file=sys.stderr)
                    return 1
                try:
                    record_baseline(nas, BASELINE)
                except ValueError as exc:
                    print(f'Docker baseline not recorded: {exc}', file=sys.stderr)
                    return 1
            print('Docker container baseline recorded; no services were changed.')
            return 0
        if not args.apply:
            reconcile(nas, uid, plugins, False, lambda _: False, lambda p, e: print(f'{p}: {e}'),
                      attempted=attempted)
            return 0
        if not 0 <= nas.uptime() <= STARTUP_WINDOW:
            return 0
        with state_lock(STATE) as locked:
            if not locked:
                return 0
            # Keep a bounded persistent trace, but do not emit healthy heartbeat logs.
            handler = RotatingFileHandler(LOG, maxBytes=128 * 1024, backupCount=1,
                                          encoding='utf-8', delay=True)
            old_umask = os.umask(0o077)
            log = logging.getLogger('minas-startup')
            try:
                log.setLevel(logging.INFO)
                log.addHandler(handler)
                boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()

                def report(plugin, event):
                    if mark(STATE / f'event-{plugin}-{event}'):
                        log.info('%s boot=%s uptime=%.1f source=%s %s: %s',
                                 datetime.now(timezone.utc).isoformat(timespec='seconds'),
                                 boot, nas.uptime(), args.source, plugin, event)

                if args.source == 'docker':
                    early_docker(nas, uid, plugins, lambda p: mark(action_path(p)), report, attempted)
                else:
                    reconcile(nas, uid, plugins, True, lambda p: mark(action_path(p)), report,
                              attempted=attempted)
            finally:
                log.removeHandler(handler)
                handler.close()
                os.umask(old_umask)
        return 0
    except (OSError, ValueError, AttributeError) as exc:
        print(f'Recovery not applied: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
