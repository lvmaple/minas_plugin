"""Offline exercises of the shared storage-pool recovery policy."""
import io
import json
import os
from contextlib import redirect_stderr
from pathlib import Path
import runpy
import stat
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1] / 'nas-recovery'
M = runpy.run_path(str(ROOT / 'reconcile.py'))
I = runpy.run_path(str(ROOT / 'install.py'))
PLUGINS = M['PLUGINS']
ORIGINAL_IDS = frozenset(f'{n:064x}' for n in range(1, 6))
OTHER_IDS = frozenset(f'{n:064x}' for n in range(6, 11))


class FakeNas:
    root = Path('/nas/mnt/pa0/docker/docker_data')

    def __init__(self):
        self.entries = {name: {'install': True, 'enable': True} for name in PLUGINS}
        self.files = set(PLUGINS)
        self.mount = '390'
        self.backup_state = True
        self.storage = False
        self.disk_ids = ORIGINAL_IDS
        self.baseline_ids = ORIGINAL_IDS
        self.api_ids = frozenset()
        self.restarted_ids = ORIGINAL_IDS
        self.total = self.running = 0
        self.elapsed = 90
        self.pid = '35'
        self.active = {'docker.service'}
        self.previous = {'docker.service'}
        self.disabled = set()
        self.unit_owners = {}
        self.motrix = True
        self.succeed = True
        self.calls = []

    def registration(self, uid):
        return self.entries

    def installed_files(self, uid, plugin, entry):
        return plugin in self.files

    def mounted_pool(self, path=None):
        return self.mount

    def backup_state_exists(self):
        return self.backup_state

    def configured_root(self):
        return self.root

    def docker_info(self):
        if 'docker.service' not in self.active:
            raise AssertionError('queried the Docker socket while the service was inactive')
        return self.root, self.total, self.running

    def unit(self, name):
        state = {'LoadState': 'loaded', 'UnitFileState': 'disabled' if name in self.disabled else 'enabled',
                 'ActiveState': 'active' if name in self.active else 'inactive',
                 'MainPID': self.pid if name == 'docker.service' else '0',
                 'ExecMainStartTimestampMonotonic': '100' if name in self.previous else '0'}
        for plugin, unit in PLUGINS.items():
            if unit == name:
                uid = self.unit_owners.get(name, '1234')
                root = M['reconcile'].__globals__['PLUGIN_HOME_ROOT']
                filename = 'web_proxy.py' if plugin == 'motrix' else 'httpd.py'
                backend = root / f'u{uid}' / 'plugin' / plugin / 'src' / 'files' / filename
                state['ExecStart'] = f'{{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 {backend} ; pid=0 }}'
                break
        return state

    def docker_storage(self, root, pid):
        return self.storage

    def on_disk_container_ids(self, root, mount):
        return self.disk_ids

    def first_docker_disk_ready(self, root, mount):
        return self.on_disk_container_ids(root, mount) is not None

    def docker_ids(self):
        return self.api_ids

    def docker_baseline(self, root):
        return self.baseline_ids

    def uptime(self):
        return self.elapsed

    def motrix_available(self):
        return self.motrix

    def service(self, action, name):
        self.calls.append((action, name))
        if not self.succeed:
            return False
        if action == 'try-restart' and name not in self.active:
            return True
        self.active.add(name)
        self.previous.add(name)
        if name == 'docker.service':
            self.pid = '200'
            self.storage = True
            self.api_ids = self.disk_ids if action == 'start' else self.restarted_ids
            self.total = self.running = len(self.api_ids)
        return True


class FakeClock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.nas = FakeNas()
        self.attempted = set()
        self.events = []

    def run_pass(self, apply=True):
        def claim(plugin):
            self.assertTrue(apply, 'dry run must not reserve an action')
            if plugin in self.attempted:
                return False
            self.attempted.add(plugin)
            return True

        M['reconcile'](self.nas, '1234', set(PLUGINS), apply, claim,
                       lambda plugin, event: self.events.append((plugin, event)),
                       attempted=self.attempted.__contains__)

    def test_missing_pool_only_starts_independent_monitor(self):
        self.nas.mount = None
        self.run_pass()
        self.assertEqual(self.nas.calls, [('start', 'sysmon.service')])
        self.assertIn(('pcbackup', 'waiting_for_backup_storage'), self.events)
        self.assertIn(('motrix', 'waiting_for_docker_storage'), self.events)

    def test_prestart_waits_for_real_data_mount_without_contacting_docker(self):
        clock = FakeClock()
        self.nas.active.clear()
        self.nas.mounted_pool = lambda path: '390' if path == self.nas.root and clock.now >= 116 else None
        with patch.dict(M['main'].__globals__, {'time': clock, 'Nas': lambda: self.nas}):
            self.assertEqual(M['main'](['--wait-docker-pool']), 0)
        self.assertEqual(clock.now, 116)
        self.assertEqual(self.nas.calls, [])

    def test_prestart_never_approves_tmpfs_on_timeout(self):
        clock = FakeClock()
        self.nas.mount = None
        with patch.dict(M['main'].__globals__, {'time': clock, 'Nas': lambda: self.nas}):
            self.assertEqual(M['main'](['--wait-docker-pool']), 1)
        self.assertEqual(clock.now, 160)
        self.assertEqual(self.nas.calls, [])

    def test_mount_event_during_docker_start_waits_for_existing_start(self):
        clock = FakeClock()
        old_unit = self.nas.unit

        def unit(name):
            result = old_unit(name)
            if name == 'docker.service' and clock.now < 104:
                result['ActiveState'] = 'activating'
            return result

        self.nas.unit = unit
        self.nas.storage = True
        self.nas.api_ids = ORIGINAL_IDS
        self.nas.total = self.nas.running = len(ORIGINAL_IDS)
        with patch.dict(M['reconcile'].__globals__, {'time': clock}):
            self.run_pass()
        self.assertEqual(clock.now, 104)
        self.assertEqual(self.nas.calls, [('start', name) for name in PLUGINS.values()])

    def test_early_docker_event_only_requeues_an_empty_tmpfs_daemon_once(self):
        self.nas.mount = None
        self.nas.load_pool_condition = lambda: True
        self.nas.queue_docker_restart = lambda: self.nas.calls.append('queued') or True
        for _ in range(2):
            M['early_docker'](self.nas, '1234', set(PLUGINS), lambda key: self.attempted.add(key) or True,
                              lambda *e: self.events.append(e), self.attempted.__contains__)
        self.assertEqual(self.nas.calls, ['queued'])
        self.assertIn(('docker', 'empty_tmpfs_deferred'), self.events)

    def test_early_event_never_restarts_a_loaded_unknown_or_disabled_daemon(self):
        for changes in ({'total': 1}, {'storage': None}, {'storage': True},
                        {'mount': '390'}, {'disabled': {'docker.service'}},
                        {'files': set()}, {'baseline_ids': None}, {'api_ids': ORIGINAL_IDS},
                        {'load_pool_condition': lambda: False}):
            with self.subTest(changes=changes):
                nas = FakeNas()
                nas.mount = None
                nas.load_pool_condition = lambda: True
                nas.queue_docker_restart = lambda: self.fail('unexpected Docker restart')
                vars(nas).update(changes)
                M['early_docker'](nas, '1234', set(PLUGINS), self.fail, lambda *e: None, lambda _: False)

    def test_empty_daemon_changed_during_reload_is_not_interrupted(self):
        self.nas.mount = None
        def reload_condition():
            self.nas.total = 1
            return True
        self.nas.load_pool_condition = reload_condition
        M['early_docker'](self.nas, '1234', set(PLUGINS), self.fail, lambda *e: None, lambda _: False)

    def test_storage_event_fixes_empty_tmpfs_docker_before_dependent_plugins(self):
        self.run_pass()
        self.assertEqual(self.nas.calls, [
            ('start', 'sysmon.service'), ('start', 'pcbackup.service'),
            ('try-restart', 'docker.service'), ('start', 'dockerctl.service'),
            ('start', 'motrix-web-proxy.service'),
        ])
        self.run_pass()  # Periodic fallback sees a running, healthy boot.
        self.assertEqual(len(self.nas.calls), 5)
        self.assertIn(('docker', 'pool_reopened'), self.events)

    def test_disabled_removed_missing_and_previously_stopped_are_not_revived(self):
        self.nas.entries['sysmon']['enable'] = False
        del self.nas.entries['pcbackup']
        self.nas.files.remove('dockerctl')
        self.nas.previous.add('motrix-web-proxy.service')
        self.nas.storage = True
        self.run_pass()
        self.assertEqual(self.nas.calls, [])
        self.assertIn(('dockerctl', 'installed_files_missing'), self.events)

    def test_no_eligible_dependents_leaves_docker_alone(self):
        for active in (True, False):
            for reason in ('disabled', 'removed', 'missing_files'):
                with self.subTest(active=active, reason=reason):
                    self.nas = FakeNas()
                    self.attempted.clear()
                    if not active:
                        self.nas.active.clear()
                        self.nas.previous.clear()
                    for plugin in ('dockerctl', 'motrix'):
                        if reason == 'disabled':
                            self.nas.entries[plugin]['enable'] = False
                        elif reason == 'removed':
                            del self.nas.entries[plugin]
                        else:
                            self.nas.files.remove(plugin)
                    self.run_pass()
                    self.assertEqual(self.nas.calls, [('start', 'sysmon.service'),
                                                     ('start', 'pcbackup.service')])
                    self.assertNotIn('docker', self.attempted)

    def test_stopped_or_disabled_only_dependent_leaves_docker_alone(self):
        for docker_active in (True, False):
            for status in ('previously_stopped', 'disabled'):
                with self.subTest(docker_active=docker_active, status=status):
                    self.nas = FakeNas()
                    self.nas.entries = {'dockerctl': self.nas.entries['dockerctl']}
                    self.attempted.clear()
                    if not docker_active:
                        self.nas.active.clear()
                        self.nas.previous.clear()
                    unit = 'dockerctl.service'
                    if status == 'previously_stopped':
                        self.nas.previous.add(unit)
                    else:
                        self.nas.disabled.add(unit)
                    self.run_pass()
                    self.assertEqual(self.nas.calls, [])
                    self.assertEqual(self.attempted, set())

    def test_running_dependent_still_needs_docker_on_the_pool(self):
        self.nas.entries = {'dockerctl': self.nas.entries['dockerctl']}
        self.nas.active.add('dockerctl.service')
        self.nas.previous.add('dockerctl.service')
        self.run_pass()
        self.assertEqual(self.nas.calls, [('try-restart', 'docker.service')])

    def test_only_units_for_the_registered_uid_can_be_started_or_need_docker(self):
        for plugin, unit in PLUGINS.items():
            with self.subTest(plugin=plugin):
                self.nas = FakeNas()
                self.nas.entries = {plugin: self.nas.entries[plugin]}
                self.nas.unit_owners[unit] = '5678'
                self.attempted.clear()
                self.run_pass()
                self.assertEqual(self.nas.calls, [])
                self.assertEqual(self.attempted, set())

    @unittest.skipIf(os.name == 'nt', 'uses Linux plugin executable modes')
    def test_partial_install_or_wrong_registration_leaves_docker_alone(self):
        layouts = {'dockerctl': 'httpd.py', 'motrix': 'web_proxy.py'}
        with tempfile.TemporaryDirectory() as temporary:
            home_root = Path(temporary)
            for plugin, backend in layouts.items():
                with self.subTest(plugin=plugin):
                    self.nas = FakeNas()
                    self.attempted.clear()
                    self.events.clear()
                    home = home_root / 'u1234' / 'plugin' / plugin
                    entry = self.nas.entries[plugin]
                    entry['resource'] = {'mpk': str(home / 'INFO')}
                    self.nas.entries = {plugin: entry}
                    cgi = home / 'src' / 'ui' / f'{plugin}.cgi'
                    control = home / 'scripts' / 'control'
                    for executable in (cgi, control):
                        executable.parent.mkdir(parents=True)
                        executable.touch(mode=0o755)
                    (home / 'INFO').write_text(json.dumps({'plugin': plugin, 'system': False}), encoding='utf-8')
                    source = home / 'src' / 'files' / backend
                    source.parent.mkdir()
                    adapter = M['Nas']()
                    with patch.dict(M['reconcile'].__globals__, {'PLUGIN_HOME_ROOT': home_root}), \
                            patch.object(self.nas, 'installed_files', adapter.installed_files):
                        self.run_pass()
                        self.assertEqual(self.nas.calls, [])
                        self.assertEqual(self.attempted, set())
                        self.assertIn((plugin, 'installed_files_missing'), self.events)

                        source.touch()
                        entry['resource']['mpk'] = str(home.parent / 'old-layout' / 'INFO')
                        self.run_pass()
                        self.assertEqual(self.nas.calls, [])
                        self.assertEqual(self.attempted, set())

                        entry['resource']['mpk'] = str(home / 'INFO')
                        self.run_pass()
                        self.assertEqual(self.nas.calls, [('try-restart', 'docker.service'),
                                                          ('start', PLUGINS[plugin])])

    def test_install_removed_before_service_start_does_not_spend_attempt(self):
        self.nas.entries = {'pcbackup': self.nas.entries['pcbackup']}
        unit = self.nas.unit

        def remove_install(name):
            self.nas.files.remove('pcbackup')
            return unit(name)

        with patch.object(self.nas, 'unit', side_effect=remove_install):
            self.run_pass()
        self.assertEqual(self.nas.calls, [])
        self.assertEqual(self.attempted, set())

        self.nas.files.add('pcbackup')
        self.run_pass()
        self.assertEqual(self.nas.calls, [('start', 'pcbackup.service')])

    def test_pcbackup_rechecks_storage_after_unit_probe(self):
        for missing in ('mount', 'backup_state'):
            with self.subTest(missing=missing):
                self.nas = FakeNas()
                self.nas.entries = {'pcbackup': self.nas.entries['pcbackup']}
                self.attempted.clear()
                self.events.clear()
                get_unit = self.nas.unit

                def unit(name):
                    setattr(self.nas, missing, None)
                    return get_unit(name)

                with patch.object(self.nas, 'unit', side_effect=unit):
                    self.run_pass()
                self.assertEqual(self.nas.calls, [])
                self.assertEqual(self.attempted, set())
                self.assertIn(('pcbackup', 'waiting_for_backup_storage'), self.events)

    def test_last_dependent_disabled_during_probe_leaves_docker_alone(self):
        for active in (True, False):
            with self.subTest(active=active):
                self.nas = FakeNas()
                self.attempted.clear()
                self.nas.entries['motrix']['enable'] = False
                if not active:
                    self.nas.active.clear()
                    self.nas.previous.clear()

                def disable_dependent(root, mount):
                    self.nas.entries['dockerctl']['enable'] = False
                    return self.nas.disk_ids

                with patch.object(self.nas, 'on_disk_container_ids', side_effect=disable_dependent):
                    self.run_pass()
                self.assertEqual(self.nas.calls, [('start', 'sysmon.service'),
                                                 ('start', 'pcbackup.service')])
                self.assertNotIn('docker', self.attempted)

    def test_docker_disabled_during_probe_is_not_restarted(self):
        def disable_docker(root, mount):
            self.nas.disabled.add('docker.service')
            return self.nas.disk_ids

        with patch.object(self.nas, 'on_disk_container_ids', side_effect=disable_docker):
            self.run_pass()
        self.assertEqual(self.nas.calls, [('start', 'sysmon.service'),
                                         ('start', 'pcbackup.service')])
        self.assertNotIn('docker', self.attempted)

    def test_recheck_docker_after_revalidating_dependent_service(self):
        for active, changed in ((False, 'disabled'), (True, 'disabled'), (True, 'nonempty')):
            with self.subTest(active=active, changed=changed):
                self.nas = FakeNas()
                self.nas.entries = {'dockerctl': self.nas.entries['dockerctl']}
                self.attempted.clear()
                if not active:
                    self.nas.active.clear()
                    self.nas.previous.clear()
                dependent_checks = 0
                get_unit = self.nas.unit

                def unit(name):
                    nonlocal dependent_checks
                    if name == 'dockerctl.service':
                        dependent_checks += 1
                        if dependent_checks == 2:
                            if changed == 'disabled':
                                self.nas.disabled.add('docker.service')
                            else:
                                self.nas.api_ids = OTHER_IDS
                                self.nas.total = self.nas.running = len(OTHER_IDS)
                    return get_unit(name)

                with patch.object(self.nas, 'unit', side_effect=unit), \
                        patch.dict(M['reconcile_docker'].__globals__, {'time': FakeClock()}):
                    self.run_pass()
                self.assertEqual(self.nas.calls, [])
                self.assertEqual(self.attempted, set())

    def test_docker_containers_are_checked_after_final_unit_probe(self):
        self.nas.entries = {'dockerctl': self.nas.entries['dockerctl']}
        get_unit = self.nas.unit
        docker_probes = 0

        def unit(name):
            nonlocal docker_probes
            if name == 'docker.service':
                docker_probes += 1
                if docker_probes == 5:
                    self.nas.api_ids = OTHER_IDS
                    self.nas.total = self.nas.running = len(OTHER_IDS)
            return get_unit(name)

        with patch.object(self.nas, 'unit', side_effect=unit):
            self.run_pass()
        self.assertEqual(self.nas.calls, [])
        self.assertEqual(self.attempted, set())

    def test_corrective_restart_keeps_docker_stopped_and_logs_after_request(self):
        self.nas.entries = {'dockerctl': self.nas.entries['dockerctl']}
        service = self.nas.service
        reports_before_action = []

        def stop_before_request(action, name):
            reports_before_action.extend(self.events)
            self.nas.active.discard('docker.service')
            return service(action, name)

        with patch.object(self.nas, 'service', side_effect=stop_before_request), \
                patch.dict(M['reconcile_docker'].__globals__, {'time': FakeClock()}):
            self.run_pass()
        self.assertEqual(self.nas.calls, [('try-restart', 'docker.service')])
        self.assertNotIn('docker.service', self.nas.active)
        self.assertNotIn(('docker', 'reopening_pool'), reports_before_action)

    def test_motrix_as_only_eligible_dependent_can_still_reopen_pool(self):
        self.nas.entries = {'motrix': self.nas.entries['motrix']}
        self.run_pass()
        self.assertEqual(self.nas.calls, [('try-restart', 'docker.service'),
                                         ('start', 'motrix-web-proxy.service')])

    def test_active_motrix_egress_refreshes_once_after_verified_correction(self):
        proxy = 'motrix-web-proxy.service'
        restart = [('try-restart', 'docker.service')]
        refreshed = restart + [('try-restart', proxy)]
        for verification in ('immediate', 'later', 'after_timeout'):
            with self.subTest(verification=verification):
                self.nas = FakeNas()
                self.nas.entries = {'motrix': self.nas.entries['motrix']}
                self.nas.active.add(proxy)
                self.nas.previous.add(proxy)
                self.attempted.clear()
                self.events.clear()
                if verification == 'later':
                    self.nas.restarted_ids = OTHER_IDS
                elif verification == 'after_timeout':
                    self.nas.succeed = False
                self.run_pass()
                if verification == 'immediate':
                    self.assertEqual(self.nas.calls, refreshed)
                else:
                    self.assertEqual(self.nas.calls, restart)
                    self.nas.succeed = True
                    self.nas.pid = '200'
                    self.nas.storage = True
                    self.nas.api_ids = ORIGINAL_IDS
                    self.nas.total = self.nas.running = len(ORIGINAL_IDS)
                    self.run_pass(apply=False)
                    self.assertEqual(self.nas.calls, restart)
                self.run_pass()
                self.assertEqual(self.nas.calls, refreshed)
                self.run_pass()
                self.assertEqual(self.nas.calls, refreshed)

    def test_active_motrix_started_before_docker_correction_still_refreshes_egress(self):
        proxy = 'motrix-web-proxy.service'
        self.nas.entries = {'motrix': self.nas.entries['motrix']}
        self.nas.storage = True
        self.nas.total = self.nas.running = len(ORIGINAL_IDS)
        self.nas.api_ids = ORIGINAL_IDS
        self.run_pass()
        self.run_pass()
        self.assertEqual(self.nas.calls, [('start', proxy)])

        self.nas.storage = False
        self.nas.total = self.nas.running = 0
        self.nas.api_ids = frozenset()
        self.run_pass()
        self.run_pass()
        self.assertEqual(self.nas.calls, [('start', proxy), ('try-restart', 'docker.service'),
                                          ('try-restart', proxy)])

    def test_motrix_egress_is_not_refreshed_when_owner_disqualifies_proxy_during_correction(self):
        proxy = 'motrix-web-proxy.service'
        for change in ('stop', 'disable_unit', 'disable_registration', 'uninstall', 'stop_container'):
            with self.subTest(change=change):
                self.nas = FakeNas()
                self.nas.entries = {'motrix': self.nas.entries['motrix']}
                self.nas.active.add(proxy)
                self.nas.previous.add(proxy)
                self.attempted.clear()
                service = self.nas.service

                def change_after_restart(action, name):
                    result = service(action, name)
                    if name == 'docker.service':
                        if change == 'stop':
                            self.nas.active.remove(proxy)
                        elif change == 'disable_unit':
                            self.nas.disabled.add(proxy)
                        elif change == 'disable_registration':
                            self.nas.entries['motrix']['enable'] = False
                        elif change == 'uninstall':
                            self.nas.files.remove('motrix')
                        else:
                            self.nas.motrix = False
                    return result

                with patch.object(self.nas, 'service', side_effect=change_after_restart):
                    self.run_pass()
                self.assertEqual(self.nas.calls, [('try-restart', 'docker.service')])

    def test_motrix_rechecks_docker_after_dockerctl_start(self):
        proxy = 'motrix-web-proxy.service'
        for correction in (False, True):
            with self.subTest(correction=correction):
                self.nas = FakeNas()
                self.nas.entries = {name: self.nas.entries[name] for name in ('dockerctl', 'motrix')}
                self.attempted.clear()
                if correction:
                    self.nas.active.add(proxy)
                else:
                    self.nas.storage = True
                    self.nas.api_ids = ORIGINAL_IDS
                    self.nas.total = self.nas.running = len(ORIGINAL_IDS)
                service = self.nas.service

                def dockerctl_start(action, name):
                    result = service(action, name)
                    if name == 'dockerctl.service':
                        self.nas.storage = False
                    return result

                with patch.object(self.nas, 'service', side_effect=dockerctl_start):
                    self.run_pass()
                self.assertNotIn(('start', proxy), self.nas.calls)
                self.assertNotIn(('try-restart', proxy), self.nas.calls)
                self.nas.storage = True
                self.run_pass()
                self.assertEqual(self.nas.calls[-1], ('try-restart' if correction else 'start', proxy))

    def test_ready_daemon_is_not_restarted_or_motrix_container_started(self):
        self.nas.storage = True
        self.nas.total = self.nas.running = 5
        self.nas.motrix = False
        self.run_pass()
        self.assertEqual(self.nas.calls, [('start', 'sysmon.service'),
                                         ('start', 'pcbackup.service'), ('start', 'dockerctl.service')])
        self.assertIn(('motrix', 'waiting_for_existing_motrix_container'), self.events)

    def test_cannot_restart_unknown_or_nonempty_daemon_or_missing_metadata(self):
        for attrs in ({'storage': None}, {'total': 1}, {'total': 1, 'running': 1},
                      {'api_ids': OTHER_IDS}, {'disk_ids': frozenset()}):
            with self.subTest(attrs=attrs):
                self.nas = FakeNas()
                self.attempted.clear()
                vars(self.nas).update(attrs)
                self.run_pass()
                self.assertNotIn(('try-restart', 'docker.service'), self.nas.calls)
                self.assertNotIn(('start', 'motrix-web-proxy.service'), self.nas.calls)

    def test_no_restart_when_baseline_is_missing_or_ids_do_not_match(self):
        for baseline in (None, OTHER_IDS):
            with self.subTest(baseline_present=baseline is not None):
                self.nas = FakeNas()
                self.attempted.clear()
                self.nas.baseline_ids = baseline
                self.run_pass()
                self.assertNotIn(('try-restart', 'docker.service'), self.nas.calls)
                self.assertNotIn('docker', self.attempted)
                self.assertIn(('docker', 'container_baseline_missing_or_mismatched'), self.events)

    def test_disk_ids_must_still_match_at_final_recheck(self):
        with patch.object(self.nas, 'on_disk_container_ids', side_effect=[ORIGINAL_IDS, OTHER_IDS]):
            self.run_pass()
        self.assertNotIn(('try-restart', 'docker.service'), self.nas.calls)
        self.assertNotIn('docker', self.attempted)
        self.assertIn(('docker', 'restart_skipped'), self.events)

    def test_partial_wrong_or_extra_ids_do_not_pass_now_or_on_next_poll(self):
        for returned in (frozenset(sorted(ORIGINAL_IDS)[:1]), OTHER_IDS, ORIGINAL_IDS | OTHER_IDS):
            with self.subTest(returned_count=len(returned)):
                self.nas = FakeNas()
                self.attempted.clear()
                self.events.clear()
                self.nas.restarted_ids = returned
                self.run_pass()
                self.run_pass()
                self.assertEqual(self.nas.calls, [('start', 'sysmon.service'),
                                                 ('start', 'pcbackup.service'),
                                                 ('try-restart', 'docker.service')])
                self.assertIn(('docker', 'restart_not_verified'), self.events)
                self.assertNotIn(('docker', 'pool_reopened'), self.events)
                self.nas.api_ids = ORIGINAL_IDS
                self.nas.total = len(ORIGINAL_IDS)
                self.nas.running = 1  # The full set includes stopped containers.
                self.run_pass()
                self.assertEqual(self.nas.calls[-2:], [('start', 'dockerctl.service'),
                                                       ('start', 'motrix-web-proxy.service')])
                self.assertEqual(self.nas.calls.count(('try-restart', 'docker.service')), 1)
                self.assertIn(('docker', 'pool_reopened'), self.events)

    def test_container_resume_between_reads_does_not_hide_a_reopened_pool(self):
        reads = []
        info = self.nas.docker_info

        def resuming():
            root, total, _ = info()
            reads.append(total)
            return root, total, min(len(reads), total)

        with patch.object(self.nas, 'docker_info', side_effect=resuming):
            self.run_pass()
        self.assertEqual(self.nas.calls[-2:], [('start', 'dockerctl.service'),
                                               ('start', 'motrix-web-proxy.service')])
        self.assertIn(('docker', 'pool_reopened'), self.events)
        self.assertGreater(len(reads), 2)

    def slow_restarted_daemon(self, unanswered):
        info = self.nas.docker_info
        pending = [unanswered]

        def docker_info():
            if pending[0] and ('try-restart', 'docker.service') in self.nas.calls:
                pending[0] -= 1
                return None
            return info()

        return patch.object(self.nas, 'docker_info', side_effect=docker_info)

    def test_reopened_pool_is_awaited_while_the_new_daemon_opens_its_database(self):
        clock = FakeClock()
        with self.slow_restarted_daemon(3), patch.dict(M['reconcile_docker'].__globals__, {'time': clock}):
            self.run_pass()
            self.run_pass()
        self.assertIn(('docker', 'pool_reopened'), self.events)
        self.assertEqual(self.nas.calls[-2:], [('start', 'dockerctl.service'),
                                               ('start', 'motrix-web-proxy.service')])
        self.assertEqual(self.nas.calls.count(('try-restart', 'docker.service')), 1)
        self.assertEqual(clock.sleeps, [1] * 3)

    def test_daemon_that_never_answers_fails_once_without_starting_dependent_plugins(self):
        clock = FakeClock()
        with self.slow_restarted_daemon(M['RESUME_WINDOW'] + 5), patch.dict(M['reconcile_docker'].__globals__, {'time': clock}):
            self.run_pass()
            self.run_pass()
        self.assertEqual(self.nas.calls, [('start', 'sysmon.service'), ('start', 'pcbackup.service'),
                                          ('try-restart', 'docker.service')])
        self.assertIn(('docker', 'restart_not_verified'), self.events)
        self.assertNotIn(('docker', 'pool_reopened'), self.events)
        self.assertEqual(sum(clock.sleeps), M['RESUME_WINDOW'])

    def test_closed_startup_window_never_manages_services(self):
        self.nas.elapsed = M['STARTUP_WINDOW'] + 1
        self.run_pass()
        self.assertEqual(self.nas.calls, [])

    def test_inactive_docker_can_start_only_if_it_has_not_run(self):
        self.nas.active.clear()
        self.run_pass()
        self.assertNotIn(('start', 'docker.service'), self.nas.calls)
        self.nas.previous.clear()
        self.run_pass()
        self.assertIn(('start', 'docker.service'), self.nas.calls)
        self.assertNotIn(('try-restart', 'docker.service'), self.nas.calls)

    def test_first_docker_start_allows_verified_empty_inventory(self):
        for inventory in (None, frozenset()):
            with self.subTest(verified=inventory is not None):
                self.nas = FakeNas()
                self.nas.entries = {'dockerctl': self.nas.entries['dockerctl']}
                self.nas.active.clear()
                self.nas.previous.clear()
                self.nas.disk_ids = inventory
                self.nas.baseline_ids = None
                self.attempted.clear()
                self.run_pass()
                if inventory is None:
                    self.assertEqual(self.nas.calls, [])
                    self.assertEqual(self.attempted, set())
                else:
                    self.assertEqual(self.nas.calls, [('start', 'docker.service'),
                                                      ('start', 'dockerctl.service')])

    @unittest.skipIf(os.name == 'nt', 'uses Linux mount IDs')
    def test_first_docker_start_accepts_only_pristine_root_without_containers(self):
        class InventoryNas(FakeNas, M['Nas']):
            on_disk_container_ids = M['Nas'].on_disk_container_ids
            first_docker_disk_ready = M['Nas'].first_docker_disk_ready

            def service(self, action, name):
                if (action, name) == ('start', 'docker.service'):
                    (self.root / 'containers').mkdir()
                return super().service(action, name)

        for pristine in (False, True):
            with self.subTest(pristine=pristine), tempfile.TemporaryDirectory() as temporary:
                self.nas = InventoryNas()
                self.nas.entries = {'dockerctl': self.nas.entries['dockerctl']}
                self.nas.active.clear()
                self.nas.previous.clear()
                self.nas.root = Path(temporary)
                self.nas.mount = M['mount_id'](self.nas.root)
                self.nas.disk_ids = frozenset()
                self.nas.baseline_ids = None
                self.attempted.clear()
                if not pristine:
                    (self.nas.root / 'image').mkdir()
                self.run_pass()
                expected = [('start', 'docker.service'), ('start', 'dockerctl.service')] if pristine else []
                self.assertEqual(self.nas.calls, expected)

    def test_failed_restart_is_not_retried_or_treated_as_ready(self):
        self.nas.succeed = False
        self.run_pass()
        snapshot = self.nas.calls[:]
        self.run_pass()
        self.assertEqual(self.nas.calls, snapshot)
        self.assertCountEqual(snapshot, [('start', 'sysmon.service'), ('start', 'pcbackup.service'),
                                        ('try-restart', 'docker.service')])
        self.assertIn(('docker', 'restart_failed'), self.events)

    def test_dry_run_never_starts_or_restarts_services(self):
        self.run_pass(apply=False)
        self.assertEqual(self.nas.calls, [])
        self.assertIn(('docker', 'would_reopen_pool'), self.events)

    def test_dry_run_does_not_preview_exhausted_actions(self):
        self.nas.entries = {name: self.nas.entries[name] for name in ('sysmon', 'dockerctl')}
        for docker_active in (False, True):
            with self.subTest(docker_active=docker_active):
                self.nas.active = {'docker.service'} if docker_active else set()
                self.nas.previous = self.nas.active.copy()
                self.attempted = {'docker', 'sysmon'}
                self.events.clear()
                self.run_pass(apply=False)
                self.assertNotIn(('sysmon', 'would_start'), self.events)
                self.assertNotIn(('docker', 'would_start_after_mount'), self.events)
                self.assertNotIn(('docker', 'would_reopen_pool'), self.events)

    def test_policy_requires_visible_writable_btrfs_with_same_mount_id(self):
        pool = Path('/nas/mnt/pa0')
        line = '390 14 0:51 / /nas/mnt/pa0 rw,nosuid - btrfs /dev/example rw,ssd'
        self.assertTrue(M['pool_mount'](line, pool, '390', '390'))
        for broken, pool_id, data_id in (
                (line, '20', '20'), (line, '390', '400'),
                (line.replace(' btrfs ', ' tmpfs '), '390', '390'),
                (line.replace('/nas/mnt/pa0', '/nas'), '390', '390'),
                (line.replace('rw,ssd', 'ro,ssd'), '390', '390'),
                (line.replace('rw,nosuid', 'ro,nosuid'), '390', '390')):
            self.assertFalse(M['pool_mount'](broken, pool, pool_id, data_id))


@unittest.skipIf(os.name == 'nt', 'uses Linux mount IDs and file modes')
class DockerIdentityTests(unittest.TestCase):
    def test_disk_scan_checks_config_id_symlinks_and_file_mount(self):
        nas = M['Nas']()
        container_id = min(ORIGINAL_IDS)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root / 'containers' / container_id
            directory.mkdir(parents=True)
            config = directory / 'config.v2.json'
            config.write_text(json.dumps({'ID': container_id}), encoding='ascii')
            mount = M['mount_id'](root)
            self.assertEqual(nas.on_disk_container_ids(root, mount), frozenset({container_id}))
            real_mount = M['fd_mount_id']

            def cross_mount(fd):
                return 'other' if stat.S_ISREG(os.fstat(fd).st_mode) else real_mount(fd)

            with patch.dict(nas.on_disk_container_ids.__globals__, {'fd_mount_id': cross_mount}):
                self.assertIsNone(nas.on_disk_container_ids(root, mount))
            config.write_text(json.dumps({'ID': min(OTHER_IDS)}), encoding='ascii')
            self.assertIsNone(nas.on_disk_container_ids(root, mount))
            renamed = config.rename(directory / 'saved.json')
            renamed.write_text(json.dumps({'ID': container_id}), encoding='ascii')
            config.symlink_to(renamed)
            self.assertIsNone(nas.on_disk_container_ids(root, mount))
            config.unlink()
            self.assertIsNone(nas.on_disk_container_ids(root, mount))

    def test_docker_list_is_complete_and_rejects_truncated_or_duplicate_ids(self):
        nas = M['Nas']()
        container_id = min(ORIGINAL_IDS)
        with patch.object(nas, 'command', return_value=container_id) as command:
            self.assertEqual(nas.docker_ids(), frozenset({container_id}))
            self.assertIn('--all', command.call_args.args)
            self.assertIn('--no-trunc', command.call_args.args)
        for text in (None, container_id[:12], f'{container_id}\n{container_id}'):
            with patch.object(nas, 'command', return_value=text):
                self.assertIsNone(nas.docker_ids())

    def test_record_only_healthy_matching_ids_and_keep_existing_file_on_failure(self):
        nas = FakeNas()
        nas.elapsed = M['STARTUP_WINDOW'] + 20
        nas.storage = True
        nas.api_ids = ORIGINAL_IDS
        nas.total = len(ORIGINAL_IDS)
        nas.running = 1
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'docker-baseline.json'
            globals_ = M['record_baseline'].__globals__
            # The fixture is under a non-root account's temp directory, not NAS /data.
            with patch.dict(globals_, {'validate_directories': lambda _: None}):
                M['record_baseline'](nas, path)
                before = path.read_bytes()
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(json.loads(before), {'data_root': str(nas.root),
                                                      'container_ids': sorted(ORIGINAL_IDS)})
                for storage, ids in ((False, ORIGINAL_IDS), (True, OTHER_IDS)):
                    nas.storage, nas.api_ids = storage, ids
                    with self.assertRaisesRegex(ValueError, 'matching nonempty API and disk'):
                        M['record_baseline'](nas, path)
                    self.assertEqual(path.read_bytes(), before)
            self.assertEqual(nas.calls, [])

    def test_read_baseline_checks_data_root_id_format_and_private_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'docker-baseline.json'
            root = FakeNas.root
            real_fstat = os.fstat

            def pretend_root_owned(fd):
                s = real_fstat(fd)
                return os.stat_result((*s[:4], 0, *s[5:]))

            with patch.dict(M['read_baseline'].__globals__, {'validate_directories': lambda _: None}):
                with patch.object(os, 'fstat', side_effect=pretend_root_owned):
                    path.write_text(json.dumps({'data_root': str(root), 'container_ids': sorted(ORIGINAL_IDS)}))
                    path.chmod(0o600)
                    self.assertEqual(M['read_baseline'](path, root), ORIGINAL_IDS)
                    self.assertIsNone(M['read_baseline'](path, root / 'other'))
                    path.chmod(0o644)
                    self.assertIsNone(M['read_baseline'](path, root))
                    path.chmod(0o600)
                    path.write_text(json.dumps({'data_root': str(root), 'container_ids': [min(ORIGINAL_IDS)[:12]]}))
                    self.assertIsNone(M['read_baseline'](path, root))


@unittest.skipIf(os.name == 'nt', 'installer uses Linux file ownership and modes')
class InstallTests(unittest.TestCase):
    def test_docker_wait_is_explicit_and_preserves_existing_drop_ins(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / 'startup'
            event = base / 'pool-event'
            drop = base / 'docker.service.d' / '50-minas-pool.conf'
            drop.parent.mkdir()
            previous = drop.with_name('wait-pool.conf')
            previous.write_text('[Unit]\nAfter=nas.service\n')
            glob = I['install'].__globals__
            with patch.dict(glob, {'ROOT': dest, 'EVENT': event, 'DOCKER_WAIT': drop,
                                   'DOCKER_EVENT': base / 'docker-event',
                                   'secure_dir': lambda p, **opts: p.mkdir(exist_ok=True) if opts.get('create') else None}):
                I['install']('1234', list(PLUGINS), False, ROOT / 'reconcile.py')
                self.assertFalse(drop.exists())
                self.assertFalse((base / 'docker-event').exists())
                # Use a fresh destination: the test account does not own files as root.
                glob['ROOT'] = base / 'startup-with-docker'
                I['install']('1234', list(PLUGINS), True, ROOT / 'reconcile.py', docker_wait=True)
                self.assertIn('ExecCondition=/usr/bin/python3 -I -B ', drop.read_text())
                self.assertIn('reconcile.py --wait-docker-pool', drop.read_text())
                self.assertIn('--source docker', (base / 'docker-event').read_text())
                self.assertEqual(previous.read_text(), '[Unit]\nAfter=nas.service\n')

    @unittest.skipUnless(getattr(os, 'geteuid', lambda: -1)() == 0, 'requires a distinct Linux account')
    def test_preflight_reads_boot_helper_with_plugin_credentials_without_running_it(self):
        boot = runpy.run_path(str(ROOT / 'boot_registration.py'))
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            home.chmod(0o755)
            (home / 'INFO').write_text(json.dumps({'plugin': 'motrix', 'system': False}))
            (home / 'src').mkdir()
            (home / 'src' / 'beta').touch()
            (home / 'scripts').mkdir()
            plugin_uid = 23123
            plugin_gid = 23234
            helper_gid = 23345
            boot['prepare'](home, 'motrix', plugin_gid)
            helper = home / 'scripts' / 'plugincenter-boot.sh'
            helper.write_text('#!/bin/sh\nexit 1\n')
            os.chown(helper, 0, helper_gid)
            helper.chmod(0o640)
            with self.assertRaisesRegex(ValueError, 'plugincenter-boot.sh'):
                boot['check'](home, 'motrix', plugin_gid, uid=plugin_uid, groups=[plugin_gid])
            boot['check'](home, 'motrix', plugin_gid, uid=plugin_uid, groups=[plugin_gid, helper_gid])

    def test_invalid_config_destination_does_not_publish_other_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            dest = Path(temporary) / 'startup'
            dest.mkdir()
            (dest / 'config.json').mkdir()
            glob = I['install'].__globals__
            with patch.dict(glob, {'ROOT': dest, 'secure_dir': lambda *args, **kwargs: None}):
                with self.assertRaises(ValueError):
                    I['install']('1234', ['dockerctl'], False, ROOT / 'reconcile.py')
            self.assertEqual(sorted(path.name for path in dest.iterdir()), ['config.json'])

    def test_installer_configs_all_four_and_never_overwrites_foreign_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / 'startup'
            event = base / 'pool-event'
            event.write_text('do not replace', encoding='ascii')
            glob = I['install'].__globals__
            with patch.dict(glob, {'ROOT': dest, 'EVENT': event, 'secure_dir': lambda p, **opts: p.mkdir(exist_ok=True) if opts.get('create') else None}):
                with self.assertRaises(ValueError):
                    I['install']('1234', list(PLUGINS), True, ROOT / 'reconcile.py')
                self.assertEqual(event.read_text(), 'do not replace')
                event.unlink()
                I['install']('1234', list(PLUGINS), True, ROOT / 'reconcile.py')
            self.assertEqual(event.readlink(), dest / 'pool-event.sh')
            self.assertEqual(M['read_config'](dest / 'config.json'), ('1234', frozenset(PLUGINS)))
            self.assertIn('mounted', (dest / 'pool-event.sh').read_text())


class RecoveryCliTests(unittest.TestCase):
    """main() is run from a timer at boot: its one stderr line is all the diagnosis there is."""

    def run_main(self, text):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / 'config.json'
            config.write_text(text, encoding='utf-8')
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = M['main'](['--config', str(config)])
            return code, stderr.getvalue()

    def test_invalid_config_error_says_what_is_wrong_with_it(self):
        code, stderr = self.run_main(json.dumps({'uid': '12a', 'plugins': ['sysmon']}))
        self.assertEqual(code, 1)
        self.assertEqual(stderr.strip(),
                         'Recovery not applied: ValueError: uid must be a nonzero NAS user number')

    def test_unparsable_config_error_reports_where_parsing_failed(self):
        code, stderr = self.run_main('{"uid": "1234", "plugins": [')
        self.assertEqual(code, 1)
        self.assertIn('Recovery not applied: JSONDecodeError: Expecting', stderr)
        self.assertIn('char', stderr)


if __name__ == '__main__':
    unittest.main()
