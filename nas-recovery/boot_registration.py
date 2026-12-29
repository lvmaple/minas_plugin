#!/usr/bin/env python3
"""Prepare or check cold-boot metadata for this repository's local plugin packages."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time


PLUGINS = ('sysmon', 'pcbackup', 'dockerctl', 'motrix')


def write_json(path, data):
    """Replace one JSON document without exposing a partially written version."""
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        previous = path.stat()
    except FileNotFoundError:
        previous = None
    fd, name = tempfile.mkstemp(prefix=f'.{path.name}-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            if previous is not None and hasattr(os, 'fchown'):
                current = os.fstat(stream.fileno())
                if (current.st_uid, current.st_gid) != (previous.st_uid, previous.st_gid):
                    os.fchown(stream.fileno(), previous.st_uid, previous.st_gid)
            os.chmod(name, stat.S_IMODE(previous.st_mode) if previous else 0o644)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def read_json(path):
    try:
        with path.open(encoding='utf-8') as stream:
            data = json.load(stream)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f'{path} must contain a JSON object')
    return data


def registration_entry(home, plugin):
    info, _ = metadata(home, plugin)
    for field in ('version', 'changelog'):
        if not isinstance(info.get(field), str) or not info[field].strip():
            raise ValueError(f'INFO.{field} must be a nonempty string')
    with (home / 'src/ui/config').open(encoding='utf-8') as stream:
        frontend = json.load(stream)
    if not isinstance(frontend, dict):
        raise ValueError('src/ui/config must contain a JSON object')
    icon = f'/icon/{plugin}.icon'
    return {
        'resource': {'mpk': str(home / 'INFO'), 'icon': icon, 'preview': []},
        'status': 'running', 'install': True, 'upgrade': False, 'enable': True,
        'changetime': int(time.time()), 'icon': icon, 'progress': '100',
        'frontend': frontend, 'info': info,
    }


def _copy(source, target):
    subprocess.run(['cp', '-a', '--', source, target], check=True)


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


@contextmanager
def restore_lock(path):
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def replace_paths():
    """Undo completed same-filesystem renames if publication raises an error."""
    undo = []

    def move(source, target):
        os.replace(source, target)
        undo.append((target, source))

    try:
        yield move
    except BaseException:
        for source, target in reversed(undo):
            os.replace(source, target)
        raise


def _check_standard(home, plugin):
    entry = registration_entry(home, plugin)
    for name in ('scripts/control', 'src/files/server.sh', 'src/files/httpd.py', f'src/ui/{plugin}.cgi'):
        if not (home / name).is_file():
            raise ValueError(f'{home / name} is missing')
    abstract = entry['info'].get('abstract')
    if abstract and (abstract != source_abstract(home / 'src') or not (home / 'scripts/plugincenter-boot.sh').is_file()):
        raise ValueError(f'{home} does not match its cold-boot metadata')
    return entry


def _set_tmp(path, gid):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchown(fd, os.geteuid(), gid)
        os.fchmod(fd, 0o770)
    finally:
        os.close(fd)


def _disabled(entry):
    return isinstance(entry, dict) and (entry.get('enable') is False or entry.get('install') is False)


def _matches(entry, actual):
    return isinstance(entry, dict) and all(entry.get(key) == actual[key] for key in ('resource', 'info', 'frontend'))


def enable_on_deploy(backup, gid):
    """Only this subdirectory is writable by the plugin group, never the restore scripts."""
    owner = backup / 'owner'
    owner.mkdir(mode=0o770, exist_ok=True)
    directory(owner)
    os.chown(owner, os.geteuid(), gid, follow_symlinks=False)
    owner.chmod(0o770)
    try:
        (owner / 'inactive').rmdir()
    except FileNotFoundError:
        pass


def install_standard(source, home, pending, registry, lock, plugin, user, gid):
    """Prepare the package and backup before switching the files used by a live plugin."""
    home.parent.mkdir(parents=True, exist_ok=True)
    with restore_lock(lock), tempfile.TemporaryDirectory(prefix=f'.{plugin}-', dir=home.parent) as staging:
        staging = Path(staging)
        installed = os.path.lexists(home)
        if installed:
            directory(home)
        for name in ('etc', 'var', 'tmp'):
            if os.path.lexists(home / name):
                directory(home / name)
        data = read_json(registry)
        candidate = staging / 'home'
        candidate.mkdir()
        for name in ('src', 'scripts'):
            current = home / name
            if os.path.lexists(current):
                directory(current)
                _copy(current, candidate / name)
            else:
                (candidate / name).mkdir()
        content = source if plugin == 'sysmon' else source / 'src'
        for name in ('files', 'ui'):
            target = candidate / 'src' / name
            _remove(target)
            _copy(content / name, target)
        _copy(source / 'INFO', candidate / 'INFO')
        for path in (candidate / 'src/files/server.sh', candidate / f'src/ui/{plugin}.cgi'):
            path.chmod(stat.S_IMODE(path.stat().st_mode) | 0o111)
        subprocess.run(['chown', '-R', f'{user}:{gid}', candidate], check=True)
        prepare(candidate, plugin, gid, scripts_from=source / 'scripts')
        entry = _check_standard(candidate, plugin)
        entry['resource']['mpk'] = str(home / 'INFO')
        data[plugin] = entry

        snapshot = pending / 'home'
        _copy(candidate, snapshot)
        if installed:
            for current in home.iterdir():
                if current.name in ('src', 'scripts', 'INFO'):
                    continue
                target = snapshot / current.name
                _remove(target)
                _copy(current, target)
        _set_tmp(snapshot / 'tmp', gid)
        write_json(pending / 'list-entry.json', {plugin: entry})
        _copy(Path(__file__), pending / 'boot_registration.py')

        with replace_paths() as move:
            if installed:
                # INFO marks a complete plugin. Publish it after sources and scripts.
                for name in ('INFO', 'src', 'scripts'):
                    if os.path.lexists(home / name):
                        move(home / name, staging / name)
                for name in ('src', 'scripts', 'etc', 'var', 'tmp', 'INFO'):
                    if not os.path.lexists(home / name):
                        move(candidate / name, home / name)
                _set_tmp(home / 'tmp', gid)
            else:
                move(candidate, home)
            enable_on_deploy(pending.parent, gid)
            # Publish the shared registry last so a failed write leaves its old contents intact.
            write_json(registry, data)


def _nginx_location(plugin, uid, port):
    options = {
        'pcbackup': '''  client_max_body_size 256m;
  proxy_request_buffering off;
  proxy_read_timeout 3600s;
  proxy_send_timeout 3600s;
  add_header Access-Control-Allow-Origin "*" always;''',
        'dockerctl': '''  client_max_body_size 16m;
  proxy_read_timeout 330s;
  proxy_send_timeout 330s;''',
        'sysmon': '  add_header Access-Control-Allow-Origin "*" always;',
    }
    return f"""
# === {plugin} (auto-added) ===
location ~ ^/plugin/u?{uid}/{plugin}/api/ {{
  rewrite ^/plugin/u?{uid}/{plugin}/(api/.*)$ /$1 break;
  proxy_pass http://127.0.0.1:{port};
  proxy_set_header Host $host;
  proxy_set_header X-Real-IP $remote_addr;
  proxy_set_header X-Forwarded-Proto https;
  proxy_http_version 1.1;
{options[plugin]}
  add_header Cache-Control "no-store";
}}
# === /{plugin} ===
""".encode('utf-8')


def ensure_nginx_route(path, plugin, uid, port, *, restoring=False):
    """Install and activate a route while the caller holds the shared restore lock."""
    original = path.read_bytes()
    changed = f'{plugin}/api/'.encode() not in original
    if restoring and not changed:
        return
    try:
        if changed:
            lines = original.splitlines(keepends=True)
            index = next((i for i, line in enumerate(lines) if b'location /plugin' in line), len(lines))
            lines.insert(index, _nginx_location(plugin, uid, port))
            path.write_bytes(b''.join(lines))
        # A rule left by a failed older deployment may never have been loaded.
        subprocess.run(['nginx', '-t'], check=True)
        if restoring and subprocess.run(['systemctl', 'is-active', '--quiet', 'nginx']).returncode:
            # At boot Nginx can still be down. Its first start reads the tested file.
            return
        subprocess.run(['nginx', '-s', 'reload'], check=True)
    except (OSError, subprocess.CalledProcessError):
        if changed:
            path.write_bytes(original)
        raise


def publish_standard(home, pending, registry, lock, plugin):
    """Promote a complete recovery snapshot after the deployed service passes health checks."""
    backup = pending.parent
    saved = backup / plugin
    previous = backup / f'.{plugin}-previous'
    with restore_lock(lock):
        entry = read_json(pending / 'list-entry.json')[plugin]
        actual = registration_entry(home, plugin)
        if not _matches(entry, actual):
            raise ValueError(f'{plugin} has changed since deployment; recovery snapshot was not promoted')
        data = read_json(registry)
        registered = data.get(plugin)
        with replace_paths() as move:
            if os.path.lexists(saved):
                if os.path.lexists(previous):
                    move(previous, pending / 'older')
                move(saved, previous)
            move(pending / 'home', saved)
            for name in ('boot_registration.py', 'list-entry.json'):
                if os.path.lexists(backup / name):
                    move(backup / name, pending / f'old-{name}')
                move(pending / name, backup / name)
            if not _disabled(registered) and not _matches(registered, entry):
                data[plugin] = entry
                write_json(registry, data)


def restore_standard(home, backup, registry, plugin):
    """Restore files and registration while the caller holds the existing restore lock."""
    if (backup / 'owner/inactive').exists():
        return False
    data = read_json(registry)
    registered = data.get(plugin, {})
    if _disabled(registered):
        return False
    try:
        entry = _check_standard(home, plugin)
    except (FileNotFoundError, ValueError):
        for saved in (backup / plugin, backup / f'.{plugin}-previous'):
            try:
                entry = _check_standard(saved, plugin)
            except (FileNotFoundError, ValueError):
                continue
            break
        else:
            raise ValueError(f'{plugin} has no usable recovery snapshot')
        entry['resource']['mpk'] = str(home / 'INFO')
        home.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f'.{plugin}-restore-', dir=home.parent) as staging:
            staging = Path(staging)
            _copy(saved, staging / 'home')
            with replace_paths() as move:
                if os.path.lexists(home):
                    directory(home)
                    if os.path.lexists(home / 'INFO'):
                        move(home / 'INFO', staging / 'INFO')
                    for name in ('src', 'scripts', 'etc', 'var', 'tmp'):
                        if name in ('src', 'scripts') and os.path.lexists(home / name):
                            move(home / name, staging / name)
                        if not os.path.lexists(home / name) and os.path.lexists(staging / 'home' / name):
                            move(staging / 'home' / name, home / name)
                    move(staging / 'home/INFO', home / 'INFO')
                else:
                    move(staging / 'home', home)
                data[plugin] = entry
                write_json(registry, data)
        return True
    if _matches(registered, entry):
        return True
    data[plugin] = entry
    write_json(registry, data)
    return True


def directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f'{path.name} must be a real directory')
    return info


def metadata(home, plugin):
    directory(home)
    path = home / 'INFO'
    info_stat = path.lstat()
    if not stat.S_ISREG(info_stat.st_mode) or info_stat.st_nlink != 1:
        raise ValueError('INFO must be a standalone regular file')
    with path.open(encoding='utf-8') as stream:
        info = json.load(stream)
    if not isinstance(info, dict) or info.get('plugin') != plugin or info.get('system') is not False:
        raise ValueError('INFO is not the expected local plugin metadata')
    return info, info_stat


def _raise(error):
    raise error


def source_abstract(src):
    """Hash the newline-terminated list of file hashes in C path order."""
    directory(src)
    files = []
    for root, dirs, names in os.walk(src, onerror=_raise):
        for name in dirs:
            directory(Path(root) / name)
        for name in names:
            path = Path(root) / name
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError('src must only contain regular files and directories')
            files.append(path)
    if not files:
        raise ValueError('src is empty')
    result = hashlib.sha256()
    for path in sorted(files, key=os.fsencode):
        content = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(256 * 1024), b''):
                content.update(chunk)
        result.update(content.hexdigest().encode('ascii') + b'\n')
    return result.hexdigest()


def install_scripts(home, plugin, source, uid, gid):
    scripts = [(source / 'control', 0o755),
               (Path(__file__).with_name('plugincenter-boot.sh'), 0o644),
               (Path(__file__).with_name('plugin-lifecycle.sh'), 0o644)]
    if plugin == 'dockerctl':
        scripts.append((source / 'skopeo-container', 0o755))
    contents = [(path.name, path.read_bytes(), mode) for path, mode in scripts]

    # Resolve the install directories once and replace each leaf without opening its old target.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent_fd = os.open(home.parent, flags)
    try:
        home_fd = os.open(home.name, flags, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    try:
        scripts_fd = os.open('scripts', flags, dir_fd=home_fd)
        try:
            for filename, data, mode in contents:
                name = f'.{filename}-{secrets.token_hex(8)}'
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=scripts_fd)
                try:
                    with os.fdopen(fd, 'wb') as stream:
                        stream.write(data)
                        os.fchown(stream.fileno(), uid, gid)
                        os.fchmod(stream.fileno(), mode)
                    os.replace(name, filename, src_dir_fd=scripts_fd, dst_dir_fd=scripts_fd)
                finally:
                    try:
                        os.unlink(name, dir_fd=scripts_fd)
                    except FileNotFoundError:
                        pass
        finally:
            os.close(scripts_fd)
    finally:
        os.close(home_fd)


def prepare(home, plugin, gid, scripts_from=None):
    """Called by a normal deployment after copying and transforming package files."""
    info, info_stat = metadata(home, plugin)
    abstract = source_abstract(home / 'src')
    if info.get('abstract') not in (None, '', abstract):
        raise ValueError('existing INFO.abstract does not match src; deploy a clean local package')
    for name in ('tmp', 'etc', 'var'):
        path = home / name
        try:
            path.mkdir(mode=0o770)
            created = True
        except FileExistsError:
            created = False
        directory(path)
        if created or name == 'tmp':
            os.chown(path, os.geteuid(), gid, follow_symlinks=False)
            path.chmod(0o770)
    if scripts_from is not None:
        install_scripts(home, plugin, scripts_from, info_stat.st_uid, gid)
    if info.get('abstract') == abstract:
        return
    info['abstract'] = abstract
    fd, name = tempfile.mkstemp(prefix='.INFO-', dir=home)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            os.fchown(stream.fileno(), info_stat.st_uid, info_stat.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(info_stat.st_mode))
            json.dump(info, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        os.replace(name, home / 'INFO')
    finally:
        if os.path.exists(name):
            os.unlink(name)


def read_boot_helper(path):
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            return stat.S_ISREG(os.fstat(fd).st_mode) and bool(os.read(fd, 1))
        finally:
            os.close(fd)
    except OSError:
        return False


def boot_helper_readable(path, uid, gid, groups):
    if uid is None or uid == os.geteuid():
        return read_boot_helper(path)
    # Check access with the plugin's credentials without executing the helper.
    pid = os.fork()
    if pid == 0:
        readable = False
        try:
            os.setgroups(groups)
            os.setgid(gid)
            os.setuid(uid)
            readable = read_boot_helper(path)
        finally:
            os._exit(0 if readable else 1)
    _, status = os.waitpid(pid, 0)
    return os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0


def check(home, plugin, gid, *, uid=None, groups=()):
    """Check the installed cold-boot requirements without changing them."""
    info, _ = metadata(home, plugin)
    for name in ('etc', 'var'):
        directory(home / name)
    tmp = directory(home / 'tmp')
    if (tmp.st_uid, tmp.st_gid, stat.S_IMODE(tmp.st_mode)) != (os.geteuid(), gid, 0o770):
        raise ValueError('tmp must be owned by the administrator and writable by the plugin group')
    if info.get('abstract') != source_abstract(home / 'src'):
        raise ValueError('INFO.abstract is absent or does not match installed src')
    helper = home / 'scripts/plugincenter-boot.sh'
    if not boot_helper_readable(helper, uid, gid, groups):
        raise ValueError('scripts/plugincenter-boot.sh is missing, empty, or unreadable by the plugin user')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('home', type=Path)
    parser.add_argument('plugin', choices=PLUGINS)
    parser.add_argument('gid', type=int)
    parser.add_argument('--scripts-from', type=Path, help='install lifecycle scripts from this package directory')
    args = parser.parse_args(argv)
    try:
        prepare(args.home, args.plugin, args.gid, args.scripts_from)
    except (OSError, ValueError) as exc:
        print(f'{args.plugin}: cold-boot metadata not prepared: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
