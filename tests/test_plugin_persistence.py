"""Run real restore/control scripts against a temporary NAS filesystem, never a NAS."""
import configparser
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
DEPLOY = {'pcbackup': 'deploy.sh', 'dockerctl': 'deploy.sh', 'sysmon': 'deploy2.sh'}
BOOT_REGISTRATION = REPO / 'nas-recovery' / 'boot_registration.py'
BOOT_HELPER = BOOT_REGISTRATION.with_name('plugincenter-boot.sh')
LIFECYCLE = BOOT_REGISTRATION.with_name('plugin-lifecycle.sh')


def heredoc(source, tag):
    return re.search(r"<<'" + tag + r"'\n(.*?)\n" + tag + r"(?:\n|$)", source, re.S).group(1)


@unittest.skipIf(os.name == 'nt', 'real shell fixtures require Linux or WSL')
class PluginPersistenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='plugin-persistence-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.assertEqual(self.root.parent, Path(tempfile.gettempdir()))
        for name in ('etc/systemd/system', 'etc/nginx/conf.d/luci', 'data/plugin/www/icon',
                     'home/u1234/plugin', 'run/lock', 'tmp', 'bin'):
            (self.root / name).mkdir(parents=True)
        bootstrap = self.root / 'bootstrap'
        bootstrap.mkdir()
        for source in (BOOT_REGISTRATION, BOOT_HELPER):
            (bootstrap / source.name).write_bytes(source.read_bytes().replace(b'\r\n', b'\n'))
        (bootstrap / LIFECYCLE.name).write_text(self.rewrite(LIFECYCLE.read_text(encoding='utf-8')))
        self.packaged_boot_registration = bootstrap / BOOT_REGISTRATION.name
        self.log = self.root / 'commands'
        self.list_file = self.root / 'data/plugin/u1234.list'
        self.list_file.write_text('{"official": {"keep": true}}')
        self.nginx = self.root / 'etc/nginx/conf.d/luci/plugincenter.conf'
        self.nginx.write_text('server {\n location /plugin { }\n}\n')
        self.stub('systemctl', '''printf '%s\\n' "$*" >> "$TEST_COMMANDS"
if [ "${TEST_RESTORING:-0}" = 1 ]; then
  case " $* " in
    *" start "*|*" restart "*) case " $* " in *" --no-block "*) ;; *) exit 9;; esac;;
  esac
fi
exit 0''')
        for command in ('chown', 'nginx', 'sleep'):
            self.stub(command, 'exit 0')
        self.stub('curl', '[ "$1" = -fsS ] || exit 2\nexit "${TEST_HEALTH_STATUS:-0}"')
        self.stub('id', 'case "$1" in\n'
                  '  -u) printf "%s\\n" "${TEST_PLUGIN_EUID:-0}" ;;\n'
                  f'  -g) printf "%s\\n" {os.getgid()} ;;\n'
                  '  *) exit 2 ;;\nesac')
        self.stub('python3', 'exec "' + sys.executable + '" "$@"')
        docker = self.root / 'data/docker/docker'
        docker.parent.mkdir()
        docker.write_text('#!/bin/sh\nprintf "%s\\n" "docker $*" >> "$TEST_COMMANDS"\nexit 0\n')
        docker.chmod(0o755)
        self.env = dict(os.environ, PATH=str(self.root / 'bin') + os.pathsep + os.environ['PATH'],
                        TEST_COMMANDS=str(self.log))
        self.scripts = {}
        self.install_stages = {}
        for plugin in (*DEPLOY, 'motrix'):
            self.prepare_plugin(plugin)

    def rewrite(self, source):
        # One pass prevents rewriting the /tmp prefix inside replacement paths.
        return re.sub(r'(?<![\w./-])/(data|home|etc|run|tmp)/', lambda m: str(self.root) + m.group(), source)

    def stub(self, command, body):
        path = self.root / 'bin' / command
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o755)

    def home(self, plugin='pcbackup'):
        return self.root / 'home/u1234/plugin' / plugin

    def backup(self, plugin='pcbackup'):
        return self.root / 'data/backup/plugins' / plugin

    @property
    def state(self):
        return self.backup() / 'state'

    def prepare_plugin(self, plugin):
        package = REPO / ('xiaomi-nas-plugin-' + plugin)
        home = self.home(plugin)
        for name in ('src/ui', 'src/files', 'scripts', 'etc'):
            (home / name).mkdir(parents=True)
        shutil.copyfile(package / 'INFO', home / 'INFO')
        (home / 'src/ui/icon.png').write_bytes(b'icon')
        for name in ('src/files/server.sh', 'src/ui/' + plugin + '.cgi', 'scripts/skopeo-container'):
            (home / name).write_text('#!/bin/sh\nexit 0\n')
        control = package / 'scripts/control'
        (home / 'scripts/control').write_text(self.rewrite(control.read_text(encoding='utf-8')))
        if plugin in DEPLOY:
            (home / 'src/files/httpd.py').write_text('# fixture\n')
        backup = self.backup(plugin)
        backup.mkdir(parents=True)
        (backup / 'list-entry.json').write_text(json.dumps({plugin: {'restored': True}}))
        if plugin in DEPLOY:
            source = (package / 'deploy' / DEPLOY[plugin]).read_text(encoding='utf-8')
            # Install through the real deployment stage, including any generated control script.
            staging = self.root / 'packages' / plugin
            staging.mkdir(parents=True)
            shutil.copyfile(home / 'INFO', staging / 'INFO')
            shutil.copytree(home / 'scripts', staging / 'scripts')
            content = staging if plugin == 'sysmon' else staging / 'src'
            ui = package / ('ui' if plugin == 'sysmon' else 'src/ui')
            shutil.copyfile(ui / 'config', home / 'src/ui/config')
            for directory in ('files', 'ui'):
                shutil.copytree(home / 'src' / directory, content / directory)
            stage = source[source.index('echo "==> [2/7]'):source.index('echo "==> [3/7]')]
            health = next(line for line in source.splitlines() if line.startswith('curl '))
            snapshot = source[source.index('echo "  ② 发布'):source.index('\nPYPUBLISH\n') + len('\nPYPUBLISH\n')]
            self.install_stages[plugin] = self.rewrite(stage + health + '\n' + snapshot)
            out = self.install_stage(plugin, registry=staging / 'u1234.list')
            self.assertEqual(out.returncode, 0, out.stderr)
            restore = heredoc(source, 'RST').replace('__DEPLOY_UID__', '1234').replace('__NAS_UID__', '1234')
            block = re.search(r'cat > "\$RESTORE_UNIT" <<UNIT\n.*?\nUNIT', source, re.S).group()
            unit = self.root / 'etc/systemd/system' / (plugin + '-restore.service')
            env = dict(self.env, RESTORE_UNIT=str(unit), PLUGIN=plugin, BACKUP_DIR=str(backup))
            out = subprocess.run(['sh'], input=block, env=env, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
        else:
            source = (package / 'deploy/deploy.sh').read_text(encoding='utf-8')
            staging = self.root / 'packages/motrix'
            (staging / 'deploy').mkdir(parents=True)
            (staging / 'licenses').mkdir()
            (home / 'src/files/web_proxy.py').write_text('# fixture\n')
            (home / 'src/ui/index.html').write_text('<!doctype html>')
            (home / 'src/ui/config').write_text('{}')
            shutil.copytree(home / 'src', staging / 'src')
            shutil.copytree(home / 'scripts', staging / 'scripts')
            shutil.copyfile(home / 'INFO', staging / 'INFO')
            (staging / 'deploy/patch-web-assets.py').write_text(
                'from pathlib import Path\nimport sys\n'
                '(Path(sys.argv[1]) / "patched.js").write_bytes(b"patched by deployment")\n')
            for name in ('ensure-egress.sh', 'restore.sh', 'install-web-proxy.sh', 'motrix-nginx.conf.tmpl'):
                shutil.copyfile(package / 'deploy' / name, staging / 'deploy' / name)
            installer = (package / 'deploy/install-web-proxy.sh').read_text(encoding='utf-8')
            (staging / 'deploy/install-web-proxy.sh').write_text(self.rewrite(installer))
            stage_start = source.index("echo '==> Install Motrix outbound network helper'")
            stage = source[stage_start:source.index('\ncat > /etc/systemd/system/motrix-restore.service', stage_start)]
            install_list = staging / 'u1234.list'
            shutil.copyfile(self.list_file, install_list)
            env = dict(self.env, ROOT=str(staging), HOME_DIR=str(home), BACKUP_DIR=str(backup),
                       WWW_DIR=str(self.root / 'data/plugin/www/u1234'), PLUGIN=plugin,
                       UID_NUM='1234', USER_NAME='u1234', BOOT_REGISTRATION=str(self.packaged_boot_registration),
                       BOOT_HELPER=str(self.packaged_boot_registration.with_name(BOOT_HELPER.name)),
                       LIST_FILE=str(install_list), PORT='8080')
            out = subprocess.run(['sh', '-eu'], input=self.rewrite(stage), env=env,
                                 capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            restore = (package / 'deploy/restore.sh').read_text(encoding='utf-8')
            # Exercise the real installer too; Docker and nginx are local command stubs.
            (backup / 'install-web-proxy.sh').write_text(self.rewrite(installer))
            shutil.copyfile(package / 'deploy/motrix-nginx.conf.tmpl', backup / 'motrix-nginx.conf.tmpl')
            (backup / 'ws-ticket').write_text('0' * 64)
            state = self.root / 'data/motrix-server/data'
            state.mkdir(parents=True)
            (state / 'operator-token').write_text('fixture-token')
        script = backup / 'restore.sh'
        script.write_text(self.rewrite(restore))
        self.scripts[plugin] = script

    def control(self, action='postinstall', **extra):
        env = dict(self.env, PLUG_HOME_DIR=str(self.home()), PLUG_SRC_DIR=str(self.home() / 'src'),
                   PLUG_USER='u1234', **extra)
        return subprocess.run(['sh', str(self.home() / 'scripts/control'), action],
                              env=env, capture_output=True, text=True, timeout=15)

    def restore(self, plugin):
        return subprocess.run(self.restore_command(plugin), env=dict(self.env, TEST_RESTORING='1'),
                              capture_output=True, text=True, timeout=15)

    def lifecycle(self, plugin, action, *, plugincenter_action=None, **extra):
        home = self.home(plugin)
        env = dict(self.env, PLUG_HOME_DIR=str(home), PLUG_SRC_DIR=str(home / 'src'),
                   PLUG_USER='u1234', **extra)
        command = ['sh', str(home / 'scripts/control'), action]
        if plugincenter_action is not None:
            args = plugincenter_action.split()
            # With "-u u1234 update", the Python stand-in takes u1234 as its script.
            script = args[1] if args[0] == '-u' else args[0]
            (self.root / script).write_text(
                'import subprocess, sys\n'
                'raise SystemExit(subprocess.call(sys.argv[-3:]))\n')
            command = [sys.executable, '-c',
                       'import os, sys; os.execv(sys.executable, ["/usr/bin/plugincenter", *sys.argv[1:]])',
                       *args, *command]
        return subprocess.run(command, cwd=self.root, env=env, capture_output=True, text=True, timeout=15)

    def test_pcbackup_manual_enable_from_disabled_install_without_environment(self):
        self.assertEqual(self.restore('pcbackup').returncode, 0)
        self.assertEqual(self.lifecycle('pcbackup', 'disable').returncode, 0)
        marker = self.backup() / 'owner/inactive'
        self.assertTrue(marker.is_dir())
        self.log.write_text('')
        env = {k: v for k, v in self.env.items() if not k.startswith('PLUG_')}
        result = subprocess.run(['scripts/control', 'enable'], cwd=self.home(), env=env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists())
        calls = self.log.read_text().splitlines()
        self.assertIn('enable pcbackup.service', calls)
        self.assertIn('enable pcbackup-restore.service', calls)
        self.assertIn('restart pcbackup.service', calls)

    def test_pcbackup_control_resolves_installed_paths_and_respects_explicit_source(self):
        home = self.home()
        unit = self.root / 'etc/systemd/system/pcbackup.service'
        env = {k: v for k, v in self.env.items() if not k.startswith('PLUG_')}
        custom = self.root / 'alternative'
        shutil.copytree(home / 'src', custom)
        for settings in ({}, {'PLUG_USER': 'u1234'}, {'PLUG_HOME_DIR': str(home)},
                         {'PLUG_SRC_DIR': str(custom)}):
            with self.subTest(settings=settings):
                unit.unlink(missing_ok=True)
                result = subprocess.run(['sh', str(home / 'scripts/control'), 'postinstall'],
                                        cwd=self.root, env=dict(env, **settings),
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                src = settings.get('PLUG_SRC_DIR', home / 'src')
                self.assertIn(f'ExecStart=/usr/bin/python3 {src}/files/httpd.py', unit.read_text())
                self.assertIn('Environment=PLUG_USER=u1234', unit.read_text())

    def test_pcbackup_manual_control_rejects_an_uninstalled_copy(self):
        other = self.root / 'packages/pcbackup'
        env = {k: v for k, v in self.env.items() if not k.startswith('PLUG_')}
        self.log.write_text('')
        result = subprocess.run(['sh', 'scripts/control', 'enable'], cwd=other, env=env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 2)
        self.assertIn('PLUG_HOME_DIR', result.stderr)
        self.assertEqual(self.log.read_text(), '')

    def test_sysmon_manual_upgrade_uses_installed_or_legacy_layout_without_environment(self):
        home = self.home('sysmon')
        unit = self.root / 'etc/systemd/system/sysmon.service'
        env = {k: v for k, v in self.env.items() if not k.startswith('PLUG_')}
        for layout in ('src', 'legacy'):
            with self.subTest(layout=layout):
                if layout == 'legacy':
                    (home / 'src/files').rename(home / 'files')
                files = home / 'src/files' if layout == 'src' else home / 'files'
                self.log.write_text('')
                result = subprocess.run(['sh', 'scripts/control', 'upgrade'], cwd=home,
                                        env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('restart sysmon.service', self.log.read_text().splitlines())
                self.assertIn(f'ExecStart=/usr/bin/python3 {files}/httpd.py', unit.read_text())

    def test_sysmon_manual_uninstall_stops_service_and_blocks_restore(self):
        self.assertEqual(self.restore('sysmon').returncode, 0)
        self.log.write_text('')
        out = self.lifecycle('sysmon', 'uninstall')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn('stop sysmon.service', self.log.read_text().splitlines())
        self.assertTrue((self.backup('sysmon') / 'owner/inactive').is_dir())
        for unit in ('sysmon.service', 'sysmon-restore.service'):
            self.assertFalse((self.root / 'etc/systemd/system' / unit).exists())
        self.assertNotEqual(self.lifecycle('sysmon', 'upgrade').returncode, 0)
        self.log.write_text('')
        self.assertEqual(self.restore('sysmon').returncode, 0)
        self.assertEqual(self.log.read_text(), '')

    def test_plugincenter_update_cleanup_preserves_the_existing_recovery_policy(self):
        for plugin in self.scripts:
            with self.subTest(plugin=plugin):
                self.assertEqual(self.restore(plugin).returncode, 0)
                restore_unit = self.root / 'etc/systemd/system' / f'{plugin}-restore.service'
                restore_unit.touch()
                self.log.write_text('')
                for action in ('disable', 'preuninstall', 'postuninstall'):
                    out = self.lifecycle(plugin, action, plugincenter_action='update', PLUG_ACTION='uninstall')
                    self.assertEqual(out.returncode, 0, out.stderr)
                    self.assertFalse((self.backup(plugin) / 'owner/inactive').exists(), action)
                service = 'motrix-web-proxy' if plugin == 'motrix' else plugin
                self.assertIn(f'stop {service}.service', self.log.read_text().splitlines())
                self.assertNotIn('disable ', self.log.read_text())
                self.assertTrue(restore_unit.is_file())
                shutil.rmtree(self.home(plugin))
                self.list_file.write_text('{}')
                out = self.restore(plugin)
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertIn(plugin, json.loads(self.list_file.read_text()))

    def test_plugincenter_update_stop_denial_does_not_set_or_clear_owner_disable(self):
        plugin = 'dockerctl'
        self.assertEqual(self.restore(plugin).returncode, 0)
        self.stub('systemctl', 'echo "access denied" >&2; exit 1')
        marker = self.backup(plugin) / 'owner/inactive'
        for caller, disabled in (('-u u1234 update', False), ('-u u1234 uninstall', True), ('update', True)):
            for action in ('disable', 'preuninstall', 'postuninstall'):
                out = self.lifecycle(plugin, action, plugincenter_action=caller,
                                     PLUG_ACTION='uninstall', TEST_PLUGIN_EUID='1234')
                self.assertNotEqual(out.returncode, 0)
                self.assertIn('access denied', out.stderr)
                self.assertEqual(marker.exists(), disabled, (caller, action))

    def test_uninstall_stops_before_removing_units_and_does_not_restore_user_removal(self):
        for plugin in self.scripts:
            with self.subTest(plugin=plugin):
                self.assertEqual(self.restore(plugin).returncode, 0)
                service = 'motrix-web-proxy' if plugin == 'motrix' else plugin
                units = self.root / 'etc/systemd/system'
                (units / f'{plugin}-restore.service').touch()
                saved = self.backup(plugin) / 'operator-data'
                saved.write_text('preserve')
                self.log.write_text('')
                for action in ('disable', 'postuninstall'):
                    out = self.lifecycle(plugin, action, PLUG_ACTION='uninstall')
                    self.assertEqual(out.returncode, 0, out.stderr)
                calls = self.log.read_text().splitlines()
                self.assertIn(f'stop {service}.service', calls)
                self.assertLess(calls.index(f'stop {service}.service'), calls.index(f'disable {service}.service'))
                self.assertIn(f'disable {plugin}-restore.service', calls)
                if plugin == 'motrix':
                    self.assertLess(calls.index(f'stop {service}.service'), calls.index('docker stop motrix-server'))
                self.assertFalse((units / f'{service}.service').exists())
                self.assertFalse((units / f'{plugin}-restore.service').exists())
                self.assertEqual(saved.read_text(), 'preserve')
                shutil.rmtree(self.home(plugin))
                self.list_file.write_text('{}')
                self.log.write_text('')
                out = self.restore(plugin)
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertEqual(self.log.read_text(), '')
                self.assertFalse(self.home(plugin).exists())
                self.assertNotIn(plugin, json.loads(self.list_file.read_text()))

    def fail_motrix_stop(self):
        self.assertEqual(self.restore('motrix').returncode, 0)
        (self.root / 'etc/systemd/system/motrix-restore.service').touch()
        docker = self.root / 'data/docker/docker'
        docker.write_text('''#!/bin/sh
echo "docker $*" >> "$TEST_COMMANDS"
case "$1" in
    stop) exit 1 ;;
    ps)
        case "$*" in *'name=^/motrix-server$'*) ;; *) exit 2 ;; esac
        case "$TEST_DOCKER_STATE" in
            missing) exit 0 ;;
            running) echo abc123; exit 0 ;;
        esac ;;
esac
exit 1
''')
        self.log.write_text('')

    def test_missing_motrix_container_is_already_stopped(self):
        self.fail_motrix_stop()
        marker = self.backup('motrix') / 'owner/inactive'
        for action in ('stop', 'disable', 'postuninstall'):
            out = self.lifecycle('motrix', action, TEST_DOCKER_STATE='missing')
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(marker.is_dir(), action != 'stop')
        for unit in ('motrix-web-proxy.service', 'motrix-restore.service'):
            self.assertFalse((self.root / 'etc/systemd/system' / unit).exists())
        self.assertIn('daemon-reload', self.log.read_text().splitlines())

    def test_motrix_failed_enable_rolls_back_only_a_newly_started_container(self):
        self.assertEqual(self.restore('motrix').returncode, 0)
        self.assertEqual(self.lifecycle('motrix', 'disable').returncode, 0)
        marker = self.backup('motrix') / 'owner/inactive'
        self.stub('systemctl', '''case "$1" in
  restart|is-active) exit "$TEST_PROXY_RC" ;;
esac
exit 0''')
        (self.root / 'data/docker/docker').write_text('''#!/bin/sh
echo "docker $*" >> "$TEST_COMMANDS"
case "$1" in
  inspect) if [ -f "$TEST_COMMANDS.running" ]; then echo true; else echo false; fi ;;
  start) touch "$TEST_COMMANDS.running" ;;
  stop) rm -f "$TEST_COMMANDS.running" ;;
  *) exit 1 ;;
esac
''')
        running = self.root / 'commands.running'
        self.assertNotEqual(self.lifecycle('motrix', 'enable', TEST_PROXY_RC='1').returncode, 0)
        self.assertTrue(marker.is_dir())
        self.assertFalse(running.exists())
        # An already running server may also have been started independently.
        running.touch()
        self.log.write_text('')
        self.assertNotEqual(self.lifecycle('motrix', 'enable', TEST_PROXY_RC='1').returncode, 0)
        self.assertTrue(marker.is_dir())
        self.assertTrue(running.exists())
        self.assertNotIn('docker stop', self.log.read_text())
        status = self.lifecycle('motrix', 'status', TEST_PROXY_RC='1')
        self.assertNotEqual(status.returncode, 0)
        self.assertNotEqual(status.stdout.strip(), 'running')
        self.assertEqual(self.lifecycle('motrix', 'enable', TEST_PROXY_RC='0').returncode, 0)
        self.assertFalse(marker.exists())
        self.assertEqual(self.lifecycle('motrix', 'status', TEST_PROXY_RC='0').stdout.strip(), 'running')
        running.unlink()
        self.assertNotEqual(self.lifecycle('motrix', 'status', TEST_PROXY_RC='0').returncode, 0)

    def test_motrix_stop_failure_is_reported_after_unit_cleanup(self):
        self.fail_motrix_stop()
        for action, state in (('disable', 'running'), ('postuninstall', 'offline')):
            with self.subTest(action=action):
                self.log.write_text('')
                out = self.lifecycle('motrix', action, TEST_DOCKER_STATE=state)
                self.assertNotEqual(out.returncode, 0)
                self.assertTrue((self.backup('motrix') / 'owner/inactive').is_dir())
                calls = self.log.read_text().splitlines()
                for unit in ('motrix-web-proxy.service', 'motrix-restore.service'):
                    self.assertIn('disable ' + unit, calls)
                    self.assertEqual((self.root / 'etc/systemd/system' / unit).exists(), action == 'disable')
                self.assertEqual('daemon-reload' in calls, action == 'postuninstall')

    def test_uninstall_continues_after_service_or_restore_stop_failure(self):
        for plugin, failed in (('sysmon', 'sysmon.service'), ('pcbackup', 'pcbackup-restore.service'),
                               ('motrix', 'motrix-web-proxy.service')):
            with self.subTest(plugin=plugin):
                self.assertEqual(self.restore(plugin).returncode, 0)
                units = self.root / 'etc/systemd/system'
                service = 'motrix-web-proxy' if plugin == 'motrix' else plugin
                (units / f'{plugin}-restore.service').touch()
                logdir = self.root / 'tmp' / plugin
                if plugin != 'motrix':
                    logdir.mkdir(exist_ok=True)
                self.stub('systemctl', '''echo "$*" >> "$TEST_COMMANDS"
if [ "$*" = "stop $TEST_FAILED_UNIT" ]; then exit 1; fi
if [ "$1" = show ]; then echo active; fi
exit 0''')
                self.log.write_text('')
                out = self.lifecycle(plugin, 'postuninstall', TEST_FAILED_UNIT=failed)
                self.assertNotEqual(out.returncode, 0)
                self.assertTrue((self.backup(plugin) / 'owner/inactive').is_dir())
                calls = self.log.read_text().splitlines()
                if plugin == 'motrix':
                    self.assertIn('docker stop motrix-server', calls)
                else:
                    self.assertFalse(logdir.exists())
                for unit in (f'{service}.service', f'{plugin}-restore.service'):
                    self.assertIn('stop ' + unit, calls)
                    self.assertIn('disable ' + unit, calls)
                    self.assertFalse((units / unit).exists())
                self.assertEqual(calls[-1], 'daemon-reload')

    def test_inactive_unit_does_not_block_uninstall(self):
        self.assertEqual(self.restore('dockerctl').returncode, 0)
        self.stub('systemctl', '''echo "$*" >> "$TEST_COMMANDS"
case "$1" in stop) exit 5 ;; show) echo inactive ;; esac
exit 0''')
        self.log.write_text('')
        out = self.lifecycle('dockerctl', 'disable', PLUG_ACTION='uninstall')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn('disable dockerctl-restore.service', self.log.read_text().splitlines())
        self.assertFalse((self.root / 'etc/systemd/system/dockerctl.service').exists())

    def test_owner_disable_survives_registration_loss_and_explicit_enable_reverses_it(self):
        for plugin in self.scripts:
            with self.subTest(plugin=plugin):
                service = 'motrix-web-proxy' if plugin == 'motrix' else plugin
                self.assertEqual(self.restore(plugin).returncode, 0)
                unit = self.root / 'etc/systemd/system' / f'{service}.service'
                self.log.write_text('')
                out = self.lifecycle(plugin, 'disable')
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertIn(f'disable {service}.service', self.log.read_text().splitlines())
                self.assertIn('ConditionPathExists=!' + str(self.backup(plugin) / 'owner/inactive'),
                              unit.read_text())
                self.list_file.write_text('{}')
                self.log.write_text('')
                self.assertEqual(self.enable_as_plugin_user(plugin, plugincenter_action='boot').returncode, 0)
                self.assertEqual(self.restore(plugin).returncode, 0)
                self.assertEqual(self.log.read_text(), '')
                out = self.lifecycle(plugin, 'enable')
                self.assertEqual(out.returncode, 0, out.stderr)
                commands = self.log.read_text().splitlines()
                self.assertIn(f'enable {service}.service', commands)
                if plugin == 'motrix':
                    self.assertIn('docker start motrix-server', commands)
                    self.assertIn('restart motrix-web-proxy.service', commands)
                self.assertEqual(self.restore(plugin).returncode, 0)
                self.assertIn(plugin, json.loads(self.list_file.read_text()))

    def test_plain_stop_is_temporary_and_postuninstall_alone_stops_services(self):
        for plugin in self.scripts:
            with self.subTest(plugin=plugin):
                self.assertEqual(self.restore(plugin).returncode, 0)
                self.assertEqual(self.lifecycle(plugin, 'stop').returncode, 0)
                self.assertEqual(self.restore(plugin).returncode, 0)
                self.assertFalse((self.backup(plugin) / 'owner/inactive').exists())
                self.log.write_text('')
                out = self.lifecycle(plugin, 'postuninstall')
                self.assertEqual(out.returncode, 0, out.stderr)
                service = 'motrix-web-proxy' if plugin == 'motrix' else plugin
                self.assertIn(f'stop {service}.service', self.log.read_text().splitlines())
                self.assertTrue((self.backup(plugin) / 'owner/inactive').exists())

    def test_plugin_user_disable_blocks_restore_and_coordinator_even_when_stop_is_denied(self):
        plugin = 'sysmon'
        self.assertEqual(self.restore(plugin).returncode, 0)
        unit = self.root / 'etc/systemd/system/sysmon.service'
        owner = self.backup(plugin) / 'owner'
        self.assertEqual((owner.stat().st_gid, stat.S_IMODE(owner.stat().st_mode)), (os.getgid(), 0o770))
        self.stub('systemctl', 'echo "$*" >> "$TEST_COMMANDS"; echo "access denied" >&2; exit 1')
        denied = self.lifecycle(plugin, 'disable', TEST_PLUGIN_EUID='1234')
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn('access denied', denied.stderr)
        self.assertTrue(unit.exists())
        self.assertTrue((owner / 'inactive').is_dir())
        self.log.write_text('')
        self.assertEqual(self.restore(plugin).returncode, 0)
        self.assertEqual(self.log.read_text(), '')
        entry = json.loads(self.list_file.read_text())[plugin]
        nas = runpy.run_path(str(BOOT_REGISTRATION.with_name('reconcile.py')))['Nas']()
        paths = {'PLUGIN_HOME_ROOT': self.root / 'home', 'PLUGIN_BACKUPS': self.root / 'data/backup/plugins'}
        with patch.dict(nas.installed_files.__func__.__globals__, paths):
            self.assertFalse(nas.installed_files('1234', plugin, entry))
            self.assertNotEqual(self.enable_as_plugin_user(plugin).returncode, 0)
            self.assertTrue((owner / 'inactive').is_dir())
            self.stub('systemctl', 'exit 0')
            self.assertEqual(self.enable_as_plugin_user(plugin).returncode, 0)
            self.assertTrue(nas.installed_files('1234', plugin, entry))

    def test_explicit_deploy_after_uninstall_restores_startup_without_discarding_state(self):
        self.state.mkdir()
        task = self.state / 'jobs.json'
        task.write_text('{"existing":{}}')
        self.assertEqual(self.lifecycle('pcbackup', 'preuninstall').returncode, 0)
        self.assertTrue((self.backup() / 'owner/inactive').exists())
        shutil.rmtree(self.home())
        installed = self.install_stage('pcbackup')
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertFalse((self.backup() / 'owner/inactive').exists())
        self.assertEqual(self.restore('pcbackup').returncode, 0)
        self.assertEqual(task.read_text(), '{"existing":{}}')

    def restore_command(self, plugin):
        return ['sh', str(self.scripts[plugin])] + (['1234', '192.0.2.10'] if plugin == 'motrix' else [])

    def install_stage(self, plugin, registry=None, **extra):
        env = dict(self.env, SRC_ROOT=str(self.root / 'packages' / plugin),
                   HOME_DIR=str(self.home(plugin)), BACKUP_DIR=str(self.backup(plugin)),
                   LIST_FILE=str(registry or self.list_file), PLUGIN=plugin, USER_NAME='u1234',
                   PORT={'sysmon': '9301', 'dockerctl': '9302', 'pcbackup': '9303'}[plugin],
                   BOOT_REGISTRATION=str(self.packaged_boot_registration), **extra)
        return subprocess.run(['sh', '-eu'], input=self.install_stages[plugin], env=env,
                              capture_output=True, text=True, timeout=15)

    def write_legacy(self):
        legacy = self.home() / 'etc'
        (legacy / 'jobs/old').mkdir(parents=True, exist_ok=True)
        (legacy / 'jobs.json').write_text('{"old": {"id": "old"}}')
        (legacy / 'jobs/old/pending-run.json').write_text('{"run_id":"before-upgrade"}')
        return legacy

    def test_standard_upgrade_stages_before_editing_live_and_only_backs_up_healthy_versions(self):
        self.stub('cp', '''case "${TEST_COPY_ERROR:-0}:$4" in
  1:*/.snapshot-*/home) mkdir "$4"; exit 1 ;;
esac
exec /bin/cp "$@"''')
        for plugin in DEPLOY:
            with self.subTest(plugin=plugin):
                home = self.home(plugin)
                saved = self.backup(plugin) / plugin
                old = (home / 'INFO').read_bytes()
                self.assertEqual((saved / 'INFO').read_bytes(), old)
                package_info = self.root / 'packages' / plugin / 'INFO'
                upcoming = dict(json.loads(old), version='9.8.7-test')
                upcoming.pop('abstract')
                package_info.write_text(json.dumps(upcoming), encoding='utf-8')
                (home / 'var').rmdir()
                (home / 'var').write_text('incompatible live layout')
                registry = self.list_file.read_bytes()
                invalid = self.install_stage(plugin)
                self.assertNotEqual(invalid.returncode, 0)
                self.assertEqual((home / 'INFO').read_bytes(), old)
                self.assertEqual(self.list_file.read_bytes(), registry)
                (home / 'var').unlink()
                (home / 'var').mkdir()
                (home / 'var/state').write_text('operator state')
                inode = (home / 'var').stat().st_ino
                failed_copy = self.install_stage(plugin, TEST_COPY_ERROR='1')
                self.assertNotEqual(failed_copy.returncode, 0)
                self.assertEqual((home / 'INFO').read_bytes(), old)
                self.assertEqual((saved / 'INFO').read_bytes(), old)
                self.assertEqual(self.list_file.read_bytes(), registry)
                unhealthy = self.install_stage(plugin, TEST_HEALTH_STATUS='22')
                self.assertNotEqual(unhealthy.returncode, 0)
                self.assertEqual((saved / 'INFO').read_bytes(), old)
                out = self.install_stage(plugin)
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertEqual((home / 'var').stat().st_ino, inode)
                self.assertEqual((home / 'var/state').read_text(), 'operator state')
                entry = json.loads(self.list_file.read_text())[plugin]
                self.assertEqual(entry['info']['version'], '9.8.7-test')
                self.assertEqual(entry['info'], json.loads((saved / 'INFO').read_text()))
                self.assertEqual(json.loads((self.backup(plugin) / 'list-entry.json').read_text())[plugin], entry)
                self.assertEqual(list(self.backup(plugin).glob('.snapshot-*')), [])

    def test_standard_restore_repairs_incomplete_live_tree_and_preserves_explicit_disable(self):
        for plugin in DEPLOY:
            with self.subTest(plugin=plugin):
                home = self.home(plugin)
                backend = home / 'src/files/httpd.py'
                backend.unlink()  # INFO and frontend remain valid.
                (home / 'var/operator-state').write_text('keep this state')
                out = self.restore(plugin)
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertTrue(backend.is_file())
                self.assertEqual((home / 'var/operator-state').read_text(), 'keep this state')
                data = json.loads(self.list_file.read_text())
                data[plugin]['enable'] = False
                self.list_file.write_text(json.dumps(data))
                self.log.write_text('')
                out = self.restore(plugin)
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertEqual(self.log.read_text(), '')
                self.assertEqual(json.loads(self.list_file.read_text()), data)

    def test_boot_restore_queues_start_without_waiting_for_its_own_success(self):
        for plugin in DEPLOY:
            with self.subTest(plugin=plugin):
                self.log.write_text('')
                out = self.restore(plugin)
                self.assertEqual(out.returncode, 0, out.stderr)
                commands = self.log.read_text().splitlines()
                synchronous = [c for c in commands if c.split()[0] in ('start', 'restart')]
                self.assertEqual(synchronous, [], 'restore waited for an ordered-after service')
                self.assertIn('--no-block start ' + plugin + '.service', commands)
                unit = configparser.ConfigParser()
                unit.read(self.root / 'etc/systemd/system' / (plugin + '-restore.service'))
                self.assertEqual(unit['Unit']['Before'], plugin + '.service')

    def test_control_restart_dispatches_to_each_installed_service(self):
        expected = {
            'pcbackup': ['restart pcbackup.service'],
            'sysmon': ['restart sysmon.service'],
            'dockerctl': ['stop dockerctl.service', 'start dockerctl.service'],
            'motrix': ['stop motrix-web-proxy.service', 'docker stop motrix-server',
                       'docker start motrix-server', 'restart motrix-web-proxy.service'],
        }
        for plugin, commands in expected.items():
            with self.subTest(plugin=plugin):
                self.assertEqual(self.restore(plugin).returncode, 0)
                self.log.write_text('')
                out = self.lifecycle(plugin, 'restart')
                self.assertEqual(out.returncode, 0, out.stderr)
                calls = [c for c in self.log.read_text().splitlines() if not c.startswith('docker inspect ')]
                self.assertEqual(calls, commands)
                self.assertFalse((self.backup(plugin) / 'owner/inactive').exists())

    def test_control_restart_rejects_disabled_plugins_without_side_effects(self):
        for plugin in self.scripts:
            with self.subTest(plugin=plugin):
                self.assertEqual(self.restore(plugin).returncode, 0)
                self.assertEqual(self.lifecycle(plugin, 'disable').returncode, 0)
                self.log.write_text('')
                self.assertNotEqual(self.lifecycle(plugin, 'restart').returncode, 0)
                self.assertTrue((self.backup(plugin) / 'owner/inactive').is_dir())
                self.assertEqual(self.log.read_text(), '')

    def test_control_restart_replaces_standalone_process(self):
        self.state.mkdir(exist_ok=True)
        self.stub('systemctl', 'exit 3')
        self.stub('nohup', 'exit 0')
        for plugin in DEPLOY:
            with self.subTest(plugin=plugin):
                unit = self.root / 'etc/systemd/system' / f'{plugin}.service'
                unit.unlink(missing_ok=True)
                pidfile = self.root / 'tmp' / plugin / 'server.pid'
                pidfile.parent.mkdir(exist_ok=True)
                with subprocess.Popen(['sleep', '30']) as old:
                    try:
                        pidfile.write_text(str(old.pid))
                        result = self.lifecycle(plugin, 'restart')
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertNotEqual(int(pidfile.read_text()), old.pid)
                        old.wait(timeout=2)
                    finally:
                        old.kill()

    def test_control_restart_reports_service_failure(self):
        for plugin in self.scripts:
            self.assertEqual(self.restore(plugin).returncode, 0)
        self.stub('systemctl', '''case "$1" in
  start|restart) exit 23 ;;
esac
exit 0''')
        for plugin in self.scripts:
            with self.subTest(plugin=plugin):
                self.assertNotEqual(self.lifecycle(plugin, 'restart').returncode, 0)
                self.assertFalse((self.backup(plugin) / 'owner/inactive').exists())

    def test_control_restart_does_not_start_motrix_after_failed_container_stop(self):
        self.fail_motrix_stop()
        out = self.lifecycle('motrix', 'restart', TEST_DOCKER_STATE='running')
        self.assertNotEqual(out.returncode, 0)
        calls = self.log.read_text().splitlines()
        self.assertIn('docker stop motrix-server', calls)
        self.assertNotIn('docker start motrix-server', calls)
        self.assertNotIn('restart motrix-web-proxy.service', calls)

    def test_dockerctl_restart_and_deploy_require_the_old_service_to_stop(self):
        self.assertEqual(self.restore('dockerctl').returncode, 0)
        self.stub('systemctl', '''echo "$*" >> "$TEST_COMMANDS"
case "$1" in
  stop) exit 1 ;;
  show) echo "$TEST_STOP_STATE" ;;
esac
exit 0''')
        config = self.root / 'etc/config/plugin'
        config.parent.mkdir()
        config.write_text('{}')
        self.stub('plugincenter', 'exit 1')
        for state in ('active', 'inactive'):
            self.env['TEST_STOP_STATE'] = state
            for action in ('restart', 'deploy'):
                with self.subTest(state=state, action=action):
                    self.log.write_text('')
                    result = (self.lifecycle('dockerctl', action) if action == 'restart'
                              else self.install_standard_package('dockerctl'))
                    calls = self.log.read_text().splitlines()
                    self.assertIn('stop dockerctl.service', calls)
                    if state == 'active':
                        self.assertNotEqual(result.returncode, 0)
                        self.assertNotIn('start dockerctl.service', calls)
                        self.assertNotIn('enable dockerctl.service', calls)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn('start dockerctl.service', calls)

    def test_failed_service_unit_write_stops_before_daemon_reload(self):
        self.stub('cat', 'exit 23')
        for plugin in ('pcbackup', 'dockerctl'):
            with self.subTest(plugin=plugin):
                self.log.write_text('')
                result = self.lifecycle(plugin, 'postinstall')
                self.assertEqual(result.returncode, 23, result.stderr)
                self.assertEqual(self.log.read_text(), '')

    def test_service_registration_errors_reach_install_upgrade_and_boot_restore(self):
        config = self.root / 'etc/config/plugin'
        config.parent.mkdir()
        config.write_text('{}')
        self.stub('plugincenter', 'exit 1')
        self.stub('systemctl', '''echo "$*" >> "$TEST_COMMANDS"
if [ "$*" = "$TEST_FAILED_COMMAND" ]; then exit 17; fi
exit 0''')
        for plugin in ('pcbackup', 'dockerctl'):
            actions = ['install', 'restore']
            if plugin == 'pcbackup':
                actions.append('postupgrade')
            for failure in ('daemon-reload', f'enable {plugin}.service'):
                self.env['TEST_FAILED_COMMAND'] = failure
                for action in actions:
                    with self.subTest(plugin=plugin, failure=failure, action=action):
                        self.log.write_text('')
                        if action == 'install':
                            result = self.install_standard_package(plugin)
                        elif action == 'restore':
                            result = self.restore(plugin)
                        else:
                            result = self.lifecycle(plugin, action)
                        self.assertEqual(result.returncode, 17, result.stderr)
                        # A later daemon-reload for the restore unit must not mask
                        # a failure already ignored by the main unit installer.
                        calls = self.log.read_text().splitlines()
                        self.assertEqual(calls.count(failure), 1)
                        self.assertEqual(calls[-1], failure)

    def test_deployment_installs_the_packaged_control_without_a_stale_generated_copy(self):
        for plugin in DEPLOY:
            with self.subTest(plugin=plugin):
                packaged = (REPO / ('xiaomi-nas-plugin-' + plugin) / 'scripts/control').read_text(encoding='utf-8')
                self.assertEqual((self.home(plugin) / 'scripts/control').read_text(), self.rewrite(packaged))

    def test_installed_sources_match_the_cold_boot_digest(self):
        # Independent reference for the firmware procedure reported in issue 10.
        verifier = '''
find "$1/src/" -type f | LC_ALL=C sort | while IFS= read -r path; do
  sha256sum "$path" | cut -d ' ' -f 1
done | sha256sum
'''
        for plugin in self.scripts:
            with self.subTest(plugin=plugin):
                home = self.home(plugin)
                reported = subprocess.check_output(['sh', '-c', verifier, 'verify', str(home)],
                                                   text=True, timeout=10).split()[0]
                info = json.loads((home / 'INFO').read_text(encoding='utf-8'))
                self.assertEqual(info['abstract'], reported)
                self.assertEqual((home / 'tmp').stat().st_mode & 0o777, 0o770)
                self.assertTrue((home / 'etc').is_dir())
                self.assertTrue((home / 'var').is_dir())
        self.assertTrue((self.home('motrix') / 'src/ui/patched.js').is_file())

    def test_recovery_preflight_rejects_changed_source_without_rewriting_registration(self):
        install = runpy.run_path(str(BOOT_REGISTRATION.with_name('install.py')))
        check = runpy.run_path(str(BOOT_REGISTRATION))['check']
        plugins = list(self.scripts)
        entries = {plugin: {'install': True, 'enable': True,
                            'resource': {'mpk': str(self.home(plugin) / 'INFO')}}
                   for plugin in plugins}
        self.list_file.write_text(json.dumps(entries))
        before_list = self.list_file.read_bytes()
        home = self.home('motrix')
        before_info = (home / 'INFO').read_bytes()
        args = ('1234', plugins, check, self.root / 'home', self.list_file.parent)
        with patch('pwd.getpwnam', return_value=SimpleNamespace(pw_gid=os.getgid(), pw_uid=os.getuid())):
            install['check_registrations'](*args)
            self.assertEqual(before_list, self.list_file.read_bytes())
            (home / 'src/ui/patched.js').write_bytes(b'changed after deployment')
            with self.assertRaisesRegex(ValueError, 'motrix: INFO.abstract'):
                install['check_registrations'](*args)
        self.assertEqual((home / 'INFO').read_bytes(), before_info)
        self.assertEqual(self.list_file.read_bytes(), before_list)

    def test_recovery_preflight_rejects_missing_backends_with_matching_digests(self):
        install = runpy.run_path(str(BOOT_REGISTRATION.with_name('install.py')))
        boot = runpy.run_path(str(BOOT_REGISTRATION))
        for plugin, backend in (('dockerctl', 'httpd.py'), ('motrix', 'web_proxy.py')):
            with self.subTest(plugin=plugin):
                home = self.home(plugin)
                (home / 'src/files' / backend).unlink()
                info_path = home / 'INFO'
                info = json.loads(info_path.read_text())
                info['abstract'] = boot['source_abstract'](home / 'src')
                info_path.write_text(json.dumps(info), encoding='utf-8')
                entries = {plugin: {'install': True, 'enable': True, 'resource': {'mpk': str(info_path)}}}
                self.list_file.write_text(json.dumps(entries))
                with patch('pwd.getpwnam', return_value=SimpleNamespace(pw_gid=os.getgid(), pw_uid=os.getuid())):
                    with self.assertRaisesRegex(ValueError, re.escape(backend)):
                        install['check_registrations']('1234', [plugin], boot['check'],
                                                       self.root / 'home', self.list_file.parent)

    def test_cold_boot_preflight_rejects_a_missing_boot_helper(self):
        home = self.home('motrix')
        entry = {'install': True, 'enable': True, 'resource': {'mpk': str(home / 'INFO')}}
        self.list_file.write_text(json.dumps({'motrix': entry}))
        install = runpy.run_path(str(BOOT_REGISTRATION.with_name('install.py')))
        check = runpy.run_path(str(BOOT_REGISTRATION))['check']
        recovery = runpy.run_path(str(BOOT_REGISTRATION.with_name('reconcile.py')))
        args = ('1234', ['motrix'], check, self.root / 'home', self.list_file.parent)

        with patch('pwd.getpwnam', return_value=SimpleNamespace(pw_gid=os.getgid(), pw_uid=os.getuid())):
            install['check_registrations'](*args)
            (home / 'scripts/plugincenter-boot.sh').unlink()
            with self.assertRaisesRegex(ValueError, 'plugincenter-boot.sh'):
                install['check_registrations'](*args)

        nas = recovery['Nas']()
        with patch.dict(nas.installed_files.__func__.__globals__, {'PLUGIN_HOME_ROOT': self.root / 'home'}):
            self.assertTrue(nas.installed_files('1234', 'motrix', entry))

    def test_boot_script_install_replaces_the_link_without_opening_its_referent(self):
        home = self.home('pcbackup')
        source = self.root / 'packages/pcbackup/scripts'
        previous = home / 'scripts/previous-helper'
        previous.write_bytes(b'fixture data')
        target = home / 'scripts/plugincenter-boot.sh'
        target.unlink()
        target.symlink_to(previous.name)

        out = subprocess.run([sys.executable, '-I', '-B', str(BOOT_REGISTRATION), str(home),
                              'pcbackup', str(os.getgid()), '--scripts-from', str(source)],
                             capture_output=True, text=True, timeout=5)

        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_bytes(), BOOT_HELPER.read_bytes())
        self.assertEqual(previous.read_bytes(), b'fixture data')

    def test_boot_script_install_requires_the_real_scripts_directory(self):
        home = self.home('pcbackup')
        scripts = home / 'scripts'
        previous = scripts.rename(home / 'previous-scripts')
        fixture = previous / 'plugincenter-boot.sh'
        fixture.write_bytes(b'fixture data')
        scripts.symlink_to(previous.name, target_is_directory=True)
        source = self.root / 'packages/pcbackup/scripts'

        out = subprocess.run([sys.executable, '-I', '-B', str(BOOT_REGISTRATION), str(home),
                              'pcbackup', str(os.getgid()), '--scripts-from', str(source)],
                             capture_output=True, text=True, timeout=5)

        self.assertNotEqual(out.returncode, 0)
        self.assertIn('scripts', out.stderr)
        self.assertEqual(fixture.read_bytes(), b'fixture data')

    def test_motrix_proxy_prepares_egress_as_root_before_the_unprivileged_proxy_starts(self):
        unit = self.root / 'etc/systemd/system/motrix-web-proxy.service'
        helper = self.backup('motrix') / 'ensure-egress.sh'
        self.assertEqual(helper.read_bytes(), (REPO / 'xiaomi-nas-plugin-motrix/deploy/ensure-egress.sh').read_bytes())
        self.assertEqual(stat.S_IMODE(helper.stat().st_mode), 0o755)
        self.log.write_text('')
        out = self.restore('motrix')
        self.assertEqual(out.returncode, 0, out.stderr)
        commands = self.log.read_text().splitlines()
        self.assertIn('--no-block restart motrix-web-proxy.service', commands)
        self.assertNotIn('restart motrix-web-proxy.service', commands, 'restore waited for the ordered proxy')
        config = configparser.ConfigParser(interpolation=None)
        config.read(unit)
        self.assertEqual(config['Service']['ExecStartPre'], '+/bin/sh ' + str(helper))
        self.assertEqual(config['Service']['User'], 'u1234')
        self.assertEqual(config['Service']['TimeoutStartSec'], '45')
        self.assertTrue({'docker.service', 'motrix-restore.service'} <= set(config['Unit']['After'].split()))
        self.assertFalse({'Requires', 'BindsTo', 'PartOf'} & set(config['Unit']), 'Docker restarts must not stop the proxy')
        before = unit.read_bytes()
        helper.chmod(0o775)
        self.log.write_text('')
        out = self.restore('motrix')
        self.assertNotEqual(out.returncode, 0, 'a helper the plugin user can edit was allowed to run as root')
        self.assertIn('others cannot write', out.stderr)
        self.assertNotIn('--no-block restart motrix-web-proxy.service', self.log.read_text().splitlines())
        self.assertEqual(unit.read_bytes(), before)

    def enable_as_plugin_user(self, plugin, *, plugincenter_action=None):
        return self.lifecycle(plugin, 'enable', plugincenter_action=plugincenter_action,
                              TEST_PLUGIN_EUID='1234', PLUG_ACTION='enable')

    def test_plugincenter_boot_enable_acknowledges_without_starting_root_services(self):
        self.stub('nohup', 'printf "%s\\n" "nohup $*" >> "$TEST_COMMANDS"; exit 1')
        for plugin in self.scripts:
            with self.subTest(plugin=plugin):
                self.log.write_text('')
                out = self.enable_as_plugin_user(plugin, plugincenter_action='boot')
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertEqual(self.log.read_text(), '')

    def test_manual_enable_as_plugin_user_reaches_the_start_action(self):
        self.state.mkdir()
        for plugin, action in (('pcbackup', 'restart'), ('sysmon', 'restart'), ('dockerctl', 'start')):
            (self.root / 'etc/systemd/system' / f'{plugin}.service').touch()
            with self.subTest(plugin=plugin):
                self.log.write_text('')
                out = self.enable_as_plugin_user(plugin, plugincenter_action='enable')
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertEqual(self.log.read_text().splitlines(), [f'{action} {plugin}.service'])
        self.log.write_text('')
        out = self.enable_as_plugin_user('motrix')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.log.read_text().splitlines(), ['docker start motrix-server'])

    def test_manual_enable_reports_denied_service_start(self):
        (self.root / 'etc/systemd/system/sysmon.service').touch()
        self.stub('systemctl', 'echo "access denied" >&2; exit 1')
        out = self.enable_as_plugin_user('sysmon', plugincenter_action='enable')
        self.assertEqual(out.returncode, 1)
        self.assertIn('access denied', out.stderr)

    def test_first_upgrade_migrates_tasks_and_checkpoints_before_switching_unit(self):
        legacy = self.write_legacy()
        original = (legacy / 'jobs/old/pending-run.json').read_bytes()
        out = self.control()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue((self.state / 'jobs.json').is_file(), 'runtime state still lives only in plugin home')
        self.assertEqual((self.state / 'jobs/old/pending-run.json').read_bytes(), original)
        self.assertEqual((legacy / 'jobs/old/pending-run.json').read_bytes(), original)
        unit = self.root / 'etc/systemd/system/pcbackup.service'
        self.assertIn('Environment=PCBACKUP_DATA=' + str(self.state), unit.read_text())

    def test_enable_can_migrate_legacy_state_without_an_earlier_postinstall(self):
        self.write_legacy()
        unit = self.root / 'etc/systemd/system/pcbackup.service'
        unit.write_text('# old service\n')
        out = self.control('enable')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue((self.state / 'jobs.json').is_file(), 'enable started with empty state')
        self.assertIn('Environment=PCBACKUP_DATA=' + str(self.state), unit.read_text())

    def test_migration_failure_preserves_source_and_can_be_retried(self):
        legacy = self.write_legacy()
        hook = self.root / 'copy-failure'
        hook.mkdir()
        (hook / 'sitecustomize.py').write_text('''import pathlib, shutil
def fail_copy(source, destination, *args, **kwargs):
    pathlib.Path(destination, 'partial.json').write_text('partial-copy')
    raise OSError('simulated copy failure')
shutil.copytree = fail_copy
''')
        out = self.control(PYTHONPATH=str(hook))
        self.assertNotEqual(out.returncode, 0, 'migration failure was ignored')
        self.assertTrue((legacy / 'jobs/old/pending-run.json').is_file())
        self.assertFalse(self.state.exists(), 'partial state was published')
        self.assertEqual(list(self.backup().glob('.state-migrate-*')), [])
        self.assertEqual(self.control().returncode, 0)
        self.assertTrue((self.state / 'jobs/old/pending-run.json').is_file())

    def test_old_writer_is_stopped_before_migration_reads_its_checkpoint(self):
        legacy = self.write_legacy()
        unit = self.root / 'etc/systemd/system/pcbackup.service'
        unit.write_text('# old service\n')
        self.env['TEST_LEGACY_CHECKPOINT'] = str(legacy / 'jobs/old/pending-run.json')
        self.stub('systemctl', '''printf '%s\\n' "$*" >> "$TEST_COMMANDS"
if [ "$1" = stop ]; then
  printf '%s' '{"run_id":"flushed-on-stop"}' > "$TEST_LEGACY_CHECKPOINT"
fi
exit 0''')
        out = self.control()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads((self.state / 'jobs/old/pending-run.json').read_text()),
                         {'run_id': 'flushed-on-stop'})
        self.assertEqual(self.log.read_text().splitlines()[0], 'stop pcbackup.service')

    def test_existing_persistent_state_is_not_overwritten_by_old_home_snapshot(self):
        self.write_legacy()
        self.state.mkdir()
        (self.state / 'jobs.json').write_text('{"new": {"id":"new"}}')
        out = self.control()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads((self.state / 'jobs.json').read_text()), {'new': {'id': 'new'}})
        unit = self.root / 'etc/systemd/system/pcbackup.service'
        self.assertIn('Environment=PCBACKUP_DATA=' + str(self.state), unit.read_text())

    def test_boot_after_directory_loss_keeps_latest_tasks_and_50000_file_checkpoint(self):
        self.write_legacy()
        out = self.control()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(self.state.is_dir(), 'persistent state directory missing')
        out = self.install_stage('pcbackup', registry=self.root / 'packages/pcbackup/u1234.list')
        self.assertEqual(out.returncode, 0, out.stderr)
        source = REPO / 'xiaomi-nas-plugin-pcbackup/src/files/httpd.py'
        spec = importlib.util.spec_from_file_location('persistence_backend', source)
        backend = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(backend)
        backend.DATA_DIR = str(self.state)
        backend.JOBS_DIR = str(self.state / 'jobs')
        backend.JOBS_FILE = str(self.state / 'jobs.json')
        backend.HISTORY_FILE = str(self.state / 'history.json')
        job_record = {'id': 'old', 'name': 'old', 'exclude': [], 'pc_path': r'D:\docs',
                      'destination': str(self.root / 'data/user-backup')}
        Path(job_record['destination']).mkdir()
        backend.save_jobs({'old': job_record, 'new': {'id': 'new'}})
        backend.manifest_meta(job_record, 'docs')
        backend.compact_manifest(job_record)
        checkpoint = {
            'version': 1, 'run_id': 'after-deploy', 'generation': backend._native_generation(job_record),
            'source_kind': 'native', 'source_path': r'D:\docs', 'destination': job_record['destination'],
            'exclude': [], 'folder': 'docs', 'started': 1700000000, 'total_files': 50000,
            'files': [[str(i) + '.bin', 1, 1700000000000] for i in range(50000)],
            'deleted': [], 'skipped': 0, 'repaired': 0, 'adopted': 0, 'excluded_kept': 0,
            'del_mode': 'del', 'prune_excluded': False,
        }
        job = self.state / 'jobs/old'
        backend._save_json(backend.resume_path(job_record), checkpoint)
        (job / 'finish-request.json').write_text('{"request_id":"finish-after-deploy"}')
        for name in ('parts', 'native', 'runs'):
            (job / name).mkdir(exist_ok=True)
            (job / name / 'one.json').write_text('{"saved":"after-deploy"}')
        (self.state / 'history.json').write_text('[{"run_id":"latest"}]')
        before = {str(p.relative_to(self.state)): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in self.state.rglob('*') if p.is_file()}
        backup_data = self.root / 'data/user-backup.txt'
        backup_data.write_bytes(b'actual-backup-must-not-change')
        shutil.rmtree(self.home())  # Only the temporary fixture's plugin directory.
        for _ in range(2):
            out = self.restore('pcbackup')
            self.assertEqual(out.returncode, 0, out.stderr)
        after = {str(p.relative_to(self.state)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in self.state.rglob('*') if p.is_file()}
        self.assertEqual(after, before)
        self.assertEqual(backup_data.read_bytes(), b'actual-backup-must-not-change')
        self.assertTrue((self.home() / 'INFO').is_file())
        self.assertEqual(self.nginx.read_text().count('# === pcbackup (auto-added) ==='), 1)
        # A fresh backend must accept the preserved plan, not merely find copied JSON files.
        check = '''import importlib.util, sys
spec = importlib.util.spec_from_file_location('restarted_backend', sys.argv[1])
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)
jobs = backend.load_jobs()
assert set(jobs) == {'old', 'new'}
code, reply = backend.resume_status(jobs['old'])
assert code == 200, reply
assert reply['run_id'] == 'after-deploy'
assert len(reply['files']) == 50000
'''
        out = subprocess.run([sys.executable, '-c', check, str(source)],
                             env=dict(self.env, PCBACKUP_DATA=str(self.state)),
                             capture_output=True, text=True, timeout=15)
        self.assertEqual(out.returncode, 0, out.stderr)

    def install_standard_package(self, plugin):
        """Run all deployment stages, including the backend check and Nginx reload."""
        deploy = self.root / 'packages' / plugin / 'deploy'
        if not deploy.exists():
            shutil.copytree(self.packaged_boot_registration.parent, deploy)
            source = REPO / ('xiaomi-nas-plugin-' + plugin) / 'deploy' / DEPLOY[plugin]
            (deploy / DEPLOY[plugin]).write_text(self.rewrite(source.read_text(encoding='utf-8')))
        return subprocess.run(['sh', str(deploy / DEPLOY[plugin]), '1234'], cwd=self.root,
                              env=self.env, capture_output=True, text=True, timeout=15)

    def test_nginx_failure_reverts_only_current_rule_and_can_retry(self):
        config = self.root / 'etc/config/plugin'
        config.parent.mkdir(exist_ok=True)
        config.write_text('{}')
        self.stub('plugincenter', 'exit 1')
        self.stub('nginx', 'echo "nginx $*" >> "$TEST_COMMANDS"\n[ "$1" != "$FAIL_NGINX" ]')
        for operation in (self.install_standard_package, self.restore):
            for plugin in DEPLOY:
                with self.subTest(action=operation.__name__, plugin=plugin):
                    initial = self.nginx.read_bytes()
                    for fail in ('-t', '-s', ''):
                        self.log.write_text('')
                        self.env['FAIL_NGINX'] = fail
                        out = operation(plugin)
                        calls = [s for s in self.log.read_text().splitlines() if s.startswith('nginx ')]
                        expected = ['nginx -t'] if fail == '-t' else ['nginx -t', 'nginx -s reload']
                        self.assertEqual(calls, expected, out.stderr)
                        if fail:
                            self.assertNotEqual(out.returncode, 0)
                            self.assertNotIn('部署完成', out.stdout)
                            self.assertEqual(self.nginx.read_bytes(), initial)
                        else:
                            self.assertEqual(out.returncode, 0, out.stderr)
                            route = f'location ~ ^/plugin/u?1234/{plugin}/api/'
                            self.assertEqual(self.nginx.read_text().count(route), 1)
                    if operation == self.install_standard_package:
                        # A previous deploy may have written the rule without activating it.
                        active = self.nginx.read_bytes()
                        self.log.write_text('')
                        out = operation(plugin)
                        self.assertEqual(out.returncode, 0, out.stderr)
                        self.assertIn('nginx -s reload', self.log.read_text())
                        self.assertEqual(self.nginx.read_bytes(), active)
            self.nginx.write_text('server {\n location /plugin { }\n}\n')

    def test_boot_restore_before_nginx_start_stages_rule_and_queues_backend(self):
        self.stub('systemctl', 'echo "$*" >> "$TEST_COMMANDS"\n[ "$1" != "is-active" ]')
        self.stub('nginx', 'echo "nginx $*" >> "$TEST_COMMANDS"\n[ "$1" = "-t" ]')
        out = self.restore('pcbackup')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn('pcbackup/api/', self.nginx.read_text())
        self.assertIn('nginx -t', self.log.read_text())
        self.assertNotIn('nginx -s reload', self.log.read_text())
        self.assertIn('--no-block start pcbackup.service', self.log.read_text())

    def test_four_plugins_restoring_together_keep_all_entries_and_routes(self):
        hook = self.root / 'hooks'
        hook.mkdir()
        (hook / 'sitecustomize.py').write_text('''import json, time
original_load = json.load
def slow_load(stream, *args, **kwargs):
    value = original_load(stream, *args, **kwargs)
    if str(getattr(stream, 'name', '')).endswith('u1234.list'):
        time.sleep(.4)
    return value
json.load = slow_load
''')
        env = dict(self.env, TEST_RESTORING='1', PYTHONPATH=str(hook))
        processes = [(plugin, subprocess.Popen(self.restore_command(plugin), env=env,
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)) for plugin in self.scripts]
        try:
            for plugin, proc in processes:
                out, err = proc.communicate(timeout=20)
                self.assertEqual(proc.returncode, 0, plugin + '\n' + err)
        finally:
            for _, proc in processes:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        self.assertEqual(set(json.loads(self.list_file.read_text())), {'official', *self.scripts})
        nginx = self.nginx.read_text()
        for plugin in DEPLOY:
            self.assertEqual(nginx.count('# === ' + plugin + ' (auto-added) ==='), 1)
        self.assertTrue((self.root / 'etc/nginx/conf.d/luci/motrix.conf').is_file())

    def test_failed_restore_releases_shared_lock_and_is_retryable(self):
        self.list_file.write_text('{invalid-json')
        self.assertNotEqual(self.restore('pcbackup').returncode, 0)
        self.list_file.write_text('{"official": {"keep": true}}')
        out = self.restore('sysmon')
        self.assertEqual(out.returncode, 0, out.stderr)
        out = self.restore('pcbackup')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(set(json.loads(self.list_file.read_text())), {'official', 'sysmon', 'pcbackup'})


if __name__ == '__main__':
    unittest.main()
