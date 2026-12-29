import importlib.util
import io
import json
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import tls_fixture

SCRIPT = Path(__file__).resolve().parents[1] / "deploy-plugins.py"
spec = importlib.util.spec_from_file_location("deploy_plugins", SCRIPT)
deploy = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = deploy
spec.loader.exec_module(deploy)


class DeployPluginsTests(unittest.TestCase):
    def test_motrix_uses_ipv4_only_for_the_installer(self):
        for channel in ('ssh', 'socat'):
            with self.subTest(channel=channel), patch.object(deploy, 'read_config', return_value={}), \
                    patch.object(deploy, 'make_client') as make_client, \
                    patch.object(socket, 'gethostbyname', return_value='192.0.2.14') as resolve, \
                    redirect_stdout(io.StringIO()):
                client = make_client.return_value
                client.ssh.return_value.returncode = client.scp.return_value.returncode = 0
                client.run_command.side_effect = lambda script, timeout: script.split()[-1]
                args = ['--host', 'nas.example.test', '--uid', '123', '--select', 'motrix',
                        '--channel', channel, '--ssh-key=']
                self.assertEqual(deploy.main(args), 0)
                resolve.assert_called_once_with('nas.example.test')
                self.assertEqual(make_client.call_args.args[0].host, 'nas.example.test')
                command = client.ssh if channel == 'ssh' else client.run_command
                install = command.call_args_list[1].args[0]
                self.assertIn('/deploy/deploy.sh 123 192.0.2.14', install)
                self.assertNotIn('nas.example.test', install)

    def test_motrix_resolution_failure_stops_the_whole_batch_before_upload(self):
        with patch.object(deploy, 'read_config', return_value={}), \
                patch.object(deploy, 'make_client') as make_client, \
                patch.object(socket, 'gethostbyname', side_effect=socket.gaierror('DNS failed')), \
                patch.object(deploy, 'deploy_plugin') as deploy_plugin, \
                redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()):
            args = ['--host', 'nas.example.test', '--uid', '123', '--select', 'sysmon,motrix']
            self.assertEqual(deploy.main(args), 1)
            self.assertRegex(errors.getvalue(), 'Motrix.*IPv4')
            deploy_plugin.assert_not_called()
            make_client.return_value.upload.assert_not_called()

    def test_motrix_resolution_does_not_affect_pack_only_other_plugins_or_ipv4(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(deploy, 'read_config', return_value={}), \
                patch.object(deploy, 'make_client'), patch.object(deploy, 'deploy_plugin'), \
                patch.object(socket, 'gethostbyname') as resolve, redirect_stdout(io.StringIO()):
            self.assertEqual(deploy.main(['--select', 'motrix', '--pack-only', str(Path(temp) / 'm.zip')]), 0)
            self.assertEqual(deploy.main(['--host', 'nas.example.test', '--uid', '123', '--select', 'sysmon']), 0)
            self.assertEqual(deploy.main(['--host', '192.0.2.2', '--uid', '123', '--select', 'motrix']), 0)
            resolve.assert_not_called()

    def test_discovers_only_plugins_with_nas_entrypoint(self):
        plugins = deploy.discover_plugins()
        self.assertEqual([p.plugin_id for p in plugins],
                         ["dockerctl", "motrix", "pcbackup", "sysmon"])
        self.assertEqual(next(p.script for p in plugins if p.plugin_id == "sysmon"),
                         "deploy/deploy2.sh")
        self.assertTrue(next(p.pass_host for p in plugins if p.plugin_id == "motrix"))

    def test_packages_each_plugin_with_posix_paths_and_entrypoint(self):
        with tempfile.TemporaryDirectory() as temp:
            for plugin in deploy.discover_plugins():
                archive = Path(temp) / f"{plugin.plugin_id}.zip"
                deploy.package_plugin(plugin, archive)
                with zipfile.ZipFile(archive) as packed:
                    names = packed.namelist()
                self.assertIn("INFO", names)
                self.assertIn(plugin.script, names)
                self.assertEqual(names.count('deploy/boot_registration.py'), 1)
                self.assertEqual(names.count('deploy/plugincenter-boot.sh'), 1)
                self.assertEqual(names.count('deploy/plugin-lifecycle.sh'), 1)
                self.assertTrue(all("\\" not in name and not name.startswith("/")
                                    for name in names))
                self.assertFalse(any("__pycache__" in name or name.endswith(".pyc")
                                     for name in names))

    def test_pack_only_does_not_read_connection_config(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / 'sysmon.zip'
            with patch.object(deploy, 'read_config', side_effect=AssertionError('pack-only must be offline')):
                self.assertEqual(deploy.main(['--select', 'sysmon', '--pack-only', str(archive)]), 0)
            with zipfile.ZipFile(archive) as packed:
                self.assertIn('deploy/boot_registration.py', packed.namelist())
                self.assertIn('deploy/deploy2.sh', packed.namelist())

    def test_pack_only_explicit_id_ignores_invalid_sibling(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            selected = root / 'xiaomi-nas-plugin-sysmon'
            (selected / 'deploy').mkdir(parents=True)
            (selected / 'INFO').write_text('{"plugin": "sysmon"}', encoding='utf-8')
            (selected / 'deploy/deploy2.sh').write_text('#!/bin/sh\n', encoding='utf-8')
            sibling = root / 'xiaomi-nas-plugin-dockerctl'
            sibling.mkdir()
            (sibling / 'INFO').write_text('{incomplete', encoding='utf-8')
            archive = root / 'sysmon.zip'
            args = ['--pack-only', str(archive), '--select']

            self.assertEqual(deploy.main(args + ['sysmon'], root=root), 0)
            self.assertEqual(deploy.main(args + ['1'], root=root), 1)
            (sibling / 'INFO').write_text('{"plugin": "dockerctl"}', encoding='utf-8')
            (sibling / 'deploy').mkdir()
            (sibling / 'deploy/deploy.sh').write_text('#!/bin/sh\n', encoding='utf-8')
            self.assertEqual(deploy.main(args + ['1'], root=root), 0)
            with zipfile.ZipFile(archive) as packed:
                self.assertEqual(json.loads(packed.read('INFO'))['plugin'], 'dockerctl')

    def test_deploy_by_id_only_reads_the_requested_plugin(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(deploy, 'make_client') as client, \
                patch.object(deploy, 'deploy_plugin') as install:
            root = Path(temp)
            selected = root / 'xiaomi-nas-plugin-sysmon'
            (selected / 'deploy').mkdir(parents=True)
            (selected / 'INFO').write_text('{"plugin":"sysmon","name":"系统状态","version":"1.2.3"}',
                                           encoding='utf-8')
            (selected / 'deploy/deploy2.sh').touch()
            sibling = root / 'xiaomi-nas-plugin-dockerctl'
            sibling.mkdir()
            (sibling / 'INFO').write_text('{incomplete', encoding='utf-8')

            args = ['--host', 'nas.example.test', '--uid', '123', '--select']
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(deploy.main(args + [' SysMon '], root=root), 0)
            self.assertIn('系统状态 (sysmon, 1.2.3)', output.getvalue())
            self.assertNotRegex(output.getvalue(), r'(?m)^\s*(?:\d+|a)\. ')
            self.assertNotIn('可部署插件', output.getvalue())
            self.assertEqual(install.call_args.args[0].plugin_id, 'sysmon')
            with patch.object(deploy, 'read_config', side_effect=AssertionError('unexpected config read')):
                for selection in ('missing', 'dockerctl', '1', 'all', 'sysmon,dockerctl'):
                    with self.subTest(selection=selection):
                        self.assertEqual(deploy.main(args + [selection], root=root), 1)
                self.assertEqual(deploy.main(['--list', '--select', 'sysmon'], root=root), 1)
            client.assert_called_once()
            install.assert_called_once()

    def test_list_and_numeric_selection_keep_the_full_menu_order(self):
        with redirect_stdout(io.StringIO()) as listing:
            self.assertEqual(deploy.main(['--list', '--select', 'sysmon']), 0)
        with patch.object(deploy, 'read_config', return_value={}), patch.object(deploy, 'make_client'), \
                patch.object(deploy, 'deploy_plugin') as install, redirect_stdout(io.StringIO()) as menu:
            self.assertEqual(deploy.main(['--host', 'nas.example.test', '--uid', '123', '--select', '1']), 0)
        for number, plugin in enumerate(deploy.discover_plugins(), 1):
            entry = f'{number}. {plugin.name} ({plugin.plugin_id}, {plugin.version})'
            self.assertIn(entry, listing.getvalue())
            self.assertIn(entry, menu.getvalue())
        install.assert_called_once()
        self.assertEqual(install.call_args.args[0].plugin_id, 'dockerctl')

    def test_interactive_menu_with_one_plugin_still_allows_cancel(self):
        plugins = deploy.discover_plugins(only='sysmon')
        with patch.object(deploy, 'discover_plugins', return_value=plugins), \
                patch.object(deploy, 'read_config', return_value={}), patch.object(deploy, 'make_client'), \
                patch.object(deploy, 'deploy_plugin') as install, patch('builtins.input', return_value='0') as prompt, \
                redirect_stdout(io.StringIO()) as menu:
            self.assertEqual(deploy.main(['--host', 'nas.example.test', '--uid', '123']), 0)
        prompt.assert_called_once()
        self.assertIn('0. 全部不部署', menu.getvalue())
        install.assert_not_called()

    def test_pack_only_keeps_one_canonical_copy_of_each_bootstrap(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            selected = root / 'xiaomi-nas-plugin-sysmon'
            (selected / 'deploy').mkdir(parents=True)
            (selected / 'INFO').write_text('{"plugin": "sysmon"}', encoding='utf-8')
            (selected / 'deploy/deploy2.sh').write_text('#!/bin/sh\n', encoding='utf-8')
            filenames = ('boot_registration.py', 'plugincenter-boot.sh', 'plugin-lifecycle.sh')
            for name in filenames:
                (selected / 'deploy' / name).write_text('# stale local bootstrap\n', encoding='utf-8')
            archive = root / 'sysmon.zip'

            self.assertEqual(deploy.main(['--select', 'sysmon', '--pack-only', str(archive)], root=root), 0)
            with zipfile.ZipFile(archive) as packed:
                for name in filenames:
                    member = f'deploy/{name}'
                    canonical = (deploy.ROOT / 'nas-recovery' / name).read_bytes().replace(b'\r\n', b'\n')
                    self.assertEqual(packed.namelist().count(member), 1, member)
                    self.assertEqual(packed.read(member), canonical)

    def test_pack_only_preserves_dockerctl_backup_exclusion(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for plugin_id, expected_backups in (('dockerctl', []), ('motrix', ['deploy/deploy.sh.bak'])):
                with self.subTest(plugin=plugin_id):
                    plugin = root / f'xiaomi-nas-plugin-{plugin_id}'
                    (plugin / 'deploy').mkdir(parents=True)
                    (plugin / 'INFO').write_text(json.dumps({'plugin': plugin_id}), encoding='utf-8')
                    (plugin / 'deploy/deploy.sh').write_text('#!/bin/sh\n', encoding='utf-8')
                    (plugin / 'deploy/deploy.sh.bak').write_text('local backup\n', encoding='utf-8')
                    archive = root / f'{plugin_id}.zip'

                    args = ['--select', plugin_id, '--pack-only', str(archive)]
                    self.assertEqual(deploy.main(args, root=root), 0)
                    with zipfile.ZipFile(archive) as packed:
                        names = packed.namelist()
                    self.assertIn('deploy/deploy.sh', names)
                    self.assertEqual([name for name in names if name.endswith('.bak')], expected_backups)

    def test_dockerctl_pack_only_normalizes_skopeo_container(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            plugin = root / 'xiaomi-nas-plugin-dockerctl'
            (plugin / 'deploy').mkdir(parents=True)
            (plugin / 'scripts').mkdir()
            (plugin / 'INFO').write_text('{"plugin": "dockerctl"}', encoding='utf-8')
            (plugin / 'deploy/deploy.sh').write_bytes(b'#!/bin/sh\n')
            helper = plugin / 'scripts/skopeo-container'
            script = b'#!/bin/sh\nexec docker "$@"\n'
            helper.write_bytes(script.replace(b'\n', b'\r\n'))
            archive = root / 'dockerctl.zip'

            self.assertEqual(deploy.main(['--select', 'dockerctl', '--pack-only', str(archive)], root=root), 0)
            with zipfile.ZipFile(archive) as packed:
                self.assertEqual(packed.read('scripts/skopeo-container'), script)

    def test_pack_only_preserves_unrelated_sibling_archive(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / 'sysmon.zip'
            sibling = archive.with_suffix('.fixed.zip')
            sibling.write_bytes(b'independent archive')

            self.assertEqual(deploy.main(['--select', 'sysmon', '--pack-only', str(archive)]), 0)

            self.assertTrue(sibling.exists())
            self.assertEqual(sibling.read_bytes(), b'independent archive')

    def test_failed_pack_only_preserves_previous_output(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / 'sysmon.zip'
            archive.write_bytes(b'previous archive')

            with patch.object(deploy, 'fix_text_crlf', side_effect=OSError('write failed')):
                self.assertEqual(deploy.main(['--select', 'sysmon', '--pack-only', str(archive)]), 1)

            self.assertEqual(archive.read_bytes(), b'previous archive')

    def test_menu_accepts_none_all_and_multiple_plugins(self):
        plugins = deploy.discover_plugins()
        self.assertEqual(deploy.parse_selection("0", plugins), [])
        self.assertEqual(deploy.parse_selection("none", plugins), [])
        self.assertEqual(deploy.parse_selection("a", plugins), plugins)
        self.assertEqual([p.plugin_id for p in deploy.parse_selection("1,sysmon,1", plugins)],
                         ["dockerctl", "sysmon"])
        with self.assertRaises(ValueError):
            deploy.parse_selection("99", plugins)

    def test_config_is_read_without_modifying_it(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            source = {"host": "nas.local", "uid": "123", "ssh_key": ""}
            path.write_text(json.dumps(source), encoding="utf-8")
            self.assertEqual(deploy.read_config(path), source)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), source)

    def test_config_supplies_connection_without_prompt(self):
        args = Namespace(host=None, uid=None, ssh_key=None, user=None,
                         port=None, transport=None, channel=None,
                         shell_port=None, cert_dir=None)
        config = {"host": "nas.local", "uid": "123", "ssh_key": "", "channel": "ssh",
                  "user": "root", "port": 2222, "transport": "native"}
        with patch("builtins.input") as prompt:
            connection = deploy.make_connection(args, config)
        prompt.assert_not_called()
        self.assertEqual(connection, deploy.Connection(
            "nas.local", "123", "root", 2222, None, "native", "ssh"))

    def test_example_config_works_once_host_and_uid_are_filled(self):
        """Filling host and uid in the template must select the supported channel."""
        config = json.loads((deploy.ROOT / 'deploy-config.example.json').read_text(encoding='utf-8'))
        args = Namespace(host=None, uid=None, ssh_key=None, user=None,
                         port=None, transport=None, channel=None,
                         shell_port=None, cert_dir=None)
        with patch("builtins.input", side_effect=AssertionError('unexpected prompt')), \
                patch.object(deploy.shutil, 'which', return_value=None):
            connection = deploy.make_connection(args, dict(config, host='nas.local', uid='123'))
            self.assertIsNone(connection.ssh_key)
            self.assertEqual((connection.user, connection.port, connection.shell_port), ('root', 22, 2323))
            self.assertEqual(connection.channel, "socat")

    def test_channel_defaults_and_explicit_overrides_on_each_platform(self):
        for platform in ("nt", "posix"):
            for config, option, expected in (
                    ({}, None, "socat"),
                    ({"channel": "auto"}, None, "socat"),
                    ({"channel": "ssh"}, None, "ssh"),
                    ({"channel": "ssh"}, "auto", "socat"),
                    ({"channel": "ssh"}, "socat", "socat"),
                    ({"channel": "socat"}, "ssh", "ssh")):
                args = Namespace(host="nas.local", uid="123", channel=option, port=None, user=None,
                                 ssh_key="", transport="native", shell_port=None, cert_dir=None)
                with self.subTest(platform=platform, config=config, option=option), \
                        patch.object(deploy, "os", Namespace(name=platform)):
                    self.assertEqual(deploy.make_connection(args, config).channel, expected)

    def test_only_the_selected_channel_prompts_or_validates_its_settings(self):
        args = Namespace(host="nas.local", uid="123", channel="socat", port=None, user=None,
                         ssh_key=None, transport=None, shell_port=None, cert_dir=None)
        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", side_effect=AssertionError("unexpected SSH prompt")):
            self.assertEqual(deploy.make_connection(args, {}).channel, "socat")
            config = dict(user="invalid!", port="invalid", transport="invalid", shell_port="4567")
            self.assertEqual(deploy.make_connection(args, config).shell_port, 4567)
            for port in ("invalid", -1, 65536, None):
                with self.subTest(port=port), self.assertRaisesRegex(ValueError, "socat"):
                    deploy.make_connection(args, {"shell_port": port})
            args.channel = "ssh"
            args.ssh_key = ""
            self.assertEqual(deploy.make_connection(args, {"shell_port": "invalid"}).channel, "ssh")

    def test_none_option_checks_ssh_but_never_uploads(self):
        with patch.object(deploy, "read_config", return_value={}), \
             patch.object(deploy.SshClient, "check_connection") as check, \
             patch.object(deploy, "deploy_plugin") as install:
            result = deploy.main(["--host", "nas.local", "--uid", "123",
                                  "--transport", "native", "--ssh-key=",
                                  "--channel", "ssh",
                                  "--select", "none"])
        self.assertEqual(result, 0)
        check.assert_called_once()
        install.assert_not_called()

    def test_ssh_empty_exec_response_does_not_claim_wrong_user(self):
        client = deploy.SshClient(deploy.Connection("nas.local", "123", channel="ssh"))
        for output, reason in (("", "SSH.*无输出"), ("1001\n", "不是 root")):
            result = subprocess.CompletedProcess([], 0, output, "")
            with self.subTest(output=output), patch.object(client, "ssh", return_value=result):
                with self.assertRaisesRegex(RuntimeError, reason):
                    client.check_connection()

    def test_fix_text_crlf_only_touches_text_suffixes(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "p.zip"
            png = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4  # 含 0x0D 的二进制
            script = b"#!/bin/sh\r\nset -e\r\n"
            info = b'{\r\n  "plugin": "x"\r\n}\r\n'
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("ui/icon.png", png)
                z.writestr("deploy/deploy.sh", script)
                z.writestr("INFO", info)
            changed = deploy.fix_text_crlf(archive)
            self.assertEqual(changed, 2)
            with zipfile.ZipFile(archive) as z:
                self.assertEqual(z.read("ui/icon.png"), png)          # 二进制原样
                self.assertEqual(z.read("deploy/deploy.sh"), b"#!/bin/sh\nset -e\n")
                self.assertNotIn(b"\r", z.read("INFO"))

    def test_make_client_picks_socat_or_ssh(self):
        ssh_conn = deploy.Connection("nas", "1", "root", 22, None, "native", "ssh")
        socat_conn = deploy.Connection("nas", "1", "root", 22, None, "native", "socat")
        with patch.object(deploy, 'SshClient') as ssh, patch.object(deploy, 'SocatClient') as socat:
            self.assertIs(deploy.make_client(ssh_conn), ssh.return_value)
            ssh.assert_called_once_with(ssh_conn)
            socat.assert_not_called()
            self.assertIs(deploy.make_client(socat_conn), socat.return_value)
            socat.assert_called_once_with(socat_conn)


class SocatTlsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='deploy-tls-')
        self.addCleanup(temp.cleanup)
        self.cert_dir = Path(temp.name)
        for name in ('123_test_cert.pem', '123_test_private_key.pem', 'ca_chain.pem'):
            (self.cert_dir / name).touch()
        self.peer = {'subject': ((('commonName', 'nas.123.server.2'),),)}
        self.handshakes = []
        owner = self

        class Context:
            def __init__(self, *args):
                self.verify_mode = ssl.CERT_REQUIRED
                self.check_hostname = True
                self.verify_flags = ssl.VERIFY_X509_TRUSTED_FIRST | ssl.VERIFY_X509_STRICT   # the 3.13+ default
                self.load_cert_chain = MagicMock()

            def wrap_socket(self, raw, server_hostname):
                owner.handshakes.append((self.verify_mode, self.check_hostname, server_hostname))
                if owner.tls_error:
                    raise owner.tls_error
                stream = MagicMock()
                stream.__enter__.return_value = stream
                stream.getpeercert.side_effect = lambda binary_form=False: b'test-peer' if binary_form else owner.peer
                return stream

        self.tls_error = None
        self.verified = Context()
        for target, kwargs in (
            ('find_cert_dir', {'return_value': self.cert_dir}),
            ('socket.create_connection', {'return_value': MagicMock()}),
            ('ssl.SSLContext', {'side_effect': Context}),
            ('ssl.create_default_context', {'return_value': self.verified}),
            ('ssl._ssl._test_decode_cert', {'return_value': self.peer}),
        ):
            mock = patch('deploy_plugins.' + target, **kwargs)
            value = mock.start()
            self.addCleanup(mock.stop)
            if target == 'ssl.create_default_context':
                self.context_factory = value
            if target == 'socket.create_connection':
                self.connect = value
        self.connection = deploy.Connection('nas.example.test', '123', 'root', 22, None, 'native', 'socat')

    def test_probe_verifies_chain_and_formal_connections_verify_hostname(self):
        client = deploy.SocatClient(self.connection)
        self.assertEqual(client.server_cn, 'nas.123.server.2')
        self.assertTrue(self.handshakes)
        self.assertTrue(all(mode == ssl.CERT_REQUIRED and not hostname for mode, hostname, _ in self.handshakes))
        self.assertTrue(client.ctx.check_hostname)
        self.assertEqual(client.ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(client.ctx.verify_flags, ssl.VERIFY_X509_TRUSTED_FIRST)   # only strict is dropped
        self.context_factory.assert_called_once_with(cafile=str(self.cert_dir / 'ca_chain.pem'))
        self.verified.load_cert_chain.assert_called_once_with(
            str(self.cert_dir / '123_test_cert.pem'), str(self.cert_dir / '123_test_private_key.pem'))

    def test_untrusted_peer_is_rejected_without_local_certificate_fallback(self):
        self.tls_error = ssl.SSLCertVerificationError('untrusted test peer')
        with self.assertRaises(ValueError) as caught:
            deploy.SocatClient(self.connection)
        self.assertIs(caught.exception.__cause__, self.tls_error)
        self.assertTrue(self.verified.check_hostname)

    def test_unreachable_probe_reports_failure_instead_of_silently_selecting_a_cn(self):
        error = OSError('test connection refused')
        self.connect.side_effect = error
        with self.assertRaises(ValueError) as caught:
            deploy.SocatClient(self.connection)
        self.assertIs(caught.exception.__cause__, error)


@unittest.skipUnless(shutil.which('openssl'), 'OpenSSL generates temporary test certificates')
class SocatTlsIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='deploy-real-tls-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.assertEqual(self.root.resolve().parent, Path(tempfile.gettempdir()).resolve())

        def openssl(*args):
            subprocess.run(['openssl', *args], cwd=self.root, check=True,
                           capture_output=True, timeout=15)

        # Xiaomi's CA declares CA:TRUE without the critical flag; the OpenSSL default would mark it critical.
        openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                '-subj', '/CN=Deployment-Test-CA', '-keyout', 'ca.key', '-out', 'ca_chain.pem',
                '-addext', 'basicConstraints=CA:TRUE')
        for name, cn, usage in [('server', 'nas.123.server.2', 'serverAuth'),
                                ('123_test', 'nas.123.client.1', 'clientAuth')]:
            openssl('req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=' + cn,
                    '-keyout', name + '_private_key.pem', '-out', name + '.csr')
            ext = self.root / (name + '.ext')
            ext.write_text('extendedKeyUsage=' + usage + '\nsubjectAltName=DNS:' + cn + '\n')
            openssl('x509', '-req', '-in', name + '.csr', '-CA', 'ca_chain.pem', '-CAkey', 'ca.key',
                    '-CAcreateserial', '-days', '1', '-extfile', ext.name, '-out', name + '_cert.pem')

    def server(self, trusted=True):
        cert, key = self.root / 'server_cert.pem', self.root / 'server_private_key.pem'
        if not trusted:
            cert, key = self.root / 'untrusted.pem', self.root / 'untrusted.key'
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                            '-subj', '/CN=nas.123.server.2', '-keyout', str(key), '-out', str(cert)],
                           check=True, capture_output=True, timeout=15)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        context.load_verify_locations(cafile=str(self.root / 'ca_chain.pem'))
        context.verify_mode = ssl.CERT_REQUIRED
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(.1)
        address = listener.getsockname()
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                try:
                    raw, _ = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    raw.settimeout(2)
                    with context.wrap_socket(raw, server_side=True) as stream:
                        stream.sendall(b'ok')
                except (ssl.SSLError, OSError):
                    raw.close()

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()

        def cleanup():
            stop.set()
            listener.close()
            worker.join(3)

        self.addCleanup(cleanup)
        return address

    def test_rotated_server_name_works_with_real_ca_and_mutual_tls(self):
        address = self.server()
        connect = socket.create_connection
        connection = deploy.Connection('nas.example.test', '123', 'root', 22, None, 'native', 'socat')
        # Python 3.13+ verifies strictly by default; emulate it so the test guards the fix on older interpreters too
        with patch.object(deploy, 'find_cert_dir', return_value=self.root), \
                patch.object(deploy.socket, 'create_connection', side_effect=lambda *a, **kw: connect(address, timeout=3)), \
                patch.object(ssl, 'create_default_context', tls_fixture.python_313_context):
            client = deploy.SocatClient(connection)
        self.assertEqual(client.server_cn, 'nas.123.server.2')
        self.assertTrue(client.ctx.check_hostname)
        with connect(address, timeout=3) as raw:
            with client.ctx.wrap_socket(raw, server_hostname=client.server_cn) as stream:
                self.assertEqual(stream.recv(2), b'ok')

    def test_real_untrusted_server_is_rejected_during_probe(self):
        address = self.server(trusted=False)
        connect = socket.create_connection
        connection = deploy.Connection('nas.example.test', '123', 'root', 22, None, 'native', 'socat')
        with patch.object(deploy, 'find_cert_dir', return_value=self.root), \
                patch.object(deploy.socket, 'create_connection', side_effect=lambda *a, **kw: connect(address, timeout=3)):
            with self.assertRaises(ValueError) as caught:
                deploy.SocatClient(connection)
        self.assertIsInstance(caught.exception.__cause__, ssl.SSLCertVerificationError)
