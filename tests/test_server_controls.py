"""Run the two manual server.sh entry points with isolated units and processes."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest


REPO = Path(__file__).resolve().parents[1]
SCRIPTS = {
    'sysmon': REPO / 'xiaomi-nas-plugin-sysmon/files/server.sh',
    'pcbackup': REPO / 'xiaomi-nas-plugin-pcbackup/src/files/server.sh',
}


@unittest.skipIf(os.name == 'nt', 'shell fixtures require Linux or WSL')
class ServerControlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.units = self.root / 'etc/systemd/system'
        self.units.mkdir(parents=True)
        self.trace = self.root / 'commands'
        self.env = dict(PATH=str(self.root) + os.pathsep + os.environ['PATH'],
                        TRACE=str(self.trace))
        for plugin, path in SCRIPTS.items():
            text = path.read_text(encoding='utf-8')
            (self.root / plugin).write_text(re.sub(
                r'(?<![\w./-])/(etc|data|tmp)/', lambda m: str(self.root) + m.group(), text))
        self.stub('systemctl', '''echo "$*" >> "$TRACE"
if [ "$1" = is-active ]; then exit "${ACTIVE_RC:-3}"; fi
exit "${ACTION_RC:-0}"''')
        self.stub('nohup', 'echo "port=$PLUG_PORT"')

    def stub(self, name, content):
        path = self.root / name
        path.write_text('#!/bin/sh\n' + content + '\n')
        path.chmod(0o755)

    def invoke(self, plugin, action, **env):
        self.trace.write_text('')
        return subprocess.run(['sh', self.root / plugin, action], env=dict(self.env, **env),
                              capture_output=True, text=True, timeout=5)

    def test_managed_actions_and_failures_use_only_systemd(self):
        for plugin in SCRIPTS:
            unit = plugin + '.service'
            (self.units / unit).touch()
            for action in ('stop', 'restart', 'start'):
                for rc in (0, 5):
                    with self.subTest(plugin=plugin, action=action, rc=rc):
                        result = self.invoke(plugin, action, ACTION_RC=str(rc))
                        self.assertEqual(result.returncode, rc, result.stderr)
                        self.assertEqual(self.trace.read_text().splitlines(), [action + ' ' + unit])
                        self.assertFalse((self.root / 'tmp' / plugin / 'server.pid').exists())

    def test_managed_status_uses_service_state(self):
        for plugin in SCRIPTS:
            (self.units / (plugin + '.service')).touch()
            with self.subTest(plugin=plugin):
                self.assertEqual(self.invoke(plugin, 'status', ACTIVE_RC='0').stdout, 'running\n')
                stopped = self.invoke(plugin, 'status', ACTIVE_RC='3')
                self.assertNotEqual(stopped.returncode, 0)
                self.assertEqual(stopped.stdout, 'stopped\n')

    def test_manual_start_and_restart_respect_disable_with_or_without_unit(self):
        for plugin in SCRIPTS:
            marker = self.root / 'data/backup/plugins' / plugin / 'owner/inactive'
            marker.mkdir(parents=True)
            for installed in (False, True):
                if installed:
                    (self.units / (plugin + '.service')).touch()
                for action in ('start', 'restart'):
                    with self.subTest(plugin=plugin, installed=installed, action=action):
                        result = self.invoke(plugin, action)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(self.trace.read_text(), '')
                        self.assertTrue(marker.is_dir())
                        self.assertFalse((self.root / 'tmp' / plugin / 'server.pid').exists())

    def test_standalone_uses_port_and_pid(self):
        for plugin in SCRIPTS:
            with self.subTest(plugin=plugin):
                logdir = self.root / 'tmp' / plugin
                out = self.invoke(plugin, 'start', PLUG_PORT='9988')
                self.assertEqual(out.returncode, 0, out.stderr)
                log = logdir / 'server.log'
                for _ in range(100):
                    if log.exists() and log.stat().st_size:
                        break
                    time.sleep(0.01)
                self.assertEqual(log.read_text(), 'port=9988\n')
                # Only the child owned by this test may receive a stop signal.
                with subprocess.Popen(['sleep', '30']) as child:
                    try:
                        (logdir / 'server.pid').write_text(str(child.pid))
                        self.assertEqual(self.invoke(plugin, 'status').returncode, 0)
                        self.assertEqual(self.invoke(plugin, 'stop').returncode, 0)
                        child.wait(timeout=2)
                        self.assertNotEqual(self.invoke(plugin, 'status').returncode, 0)
                    finally:
                        child.kill()
