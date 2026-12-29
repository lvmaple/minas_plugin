"""Local shell replay and HTTP fixtures; never connect to a NAS or deploy."""
import base64
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import tls_fixture


SOURCE = Path(__file__).resolve().parents[1] / 'deploy-plugins.py'
spec = importlib.util.spec_from_file_location('deploy_socat_test_backend', SOURCE)
deploy = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = deploy
spec.loader.exec_module(deploy)
BASH = (['wsl', '--exec', 'bash'] if shutil.which('wsl') else None) if os.name == 'nt' else (
    ['bash'] if shutil.which('bash') else None)


@unittest.skipUnless(BASH, 'local shell replay needs Bash or WSL')
class SocatCommandTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='socat-wire-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.assertEqual(self.root.parent, Path(tempfile.gettempdir()).resolve())
        self.counter = 0

    def render_wire(self, platform, script):
        client = deploy.SocatClient.__new__(deploy.SocatClient)
        client.connection = SimpleNamespace(host='nas.example.test', shell_port=2323)
        with patch.object(deploy, 'os', SimpleNamespace(name=platform)), \
                patch.object(deploy.shutil, 'which', return_value='fixture-wsl'), \
                patch.object(deploy.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            client.run_command(script)
        args = run.call_args.args[0]
        formatter, separator, receiver = args[-1].rpartition(' | timeout ')
        self.assertTrue(separator)
        self.assertIn('nc nas.example.test 2323', receiver)
        launcher = args[:-1] if platform == os.name else BASH + ['-c']
        rendered = subprocess.run(launcher + [formatter], capture_output=True, timeout=5)
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertNotIn(b'nc nas.example.test', rendered.stdout)
        return rendered.stdout

    def run_wire(self, wire):
        # Only replay the delivered shell commands in this test's own directory.
        self.counter += 1
        folder = self.root / str(self.counter)
        folder.mkdir()
        native = folder.as_posix()
        linux = '/mnt/' + folder.drive[0].lower() + native[2:] if os.name == 'nt' else native
        for name in ('dp.b64', 'dp2.sh', 'dp.sh'):
            wire = wire.replace(('/tmp/' + name).encode(), shlex.quote(linux + '/' + name).encode())
        wire = re.sub(rb'/tmp/(\.minas-socat-[0-9a-f]{32})',
                      lambda match: shlex.quote(linux + '/' + match[1].decode()).encode(), wire)
        wire = b'cd ' + shlex.quote(linux).encode() + b'\n' + wire
        out = subprocess.run(BASH, input=wire, capture_output=True, timeout=8)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stderr, b'')
        return out, folder

    def replay(self, platform, script, expected, chunked):
        wire = self.render_wire(platform, script)
        chunks = re.findall(rb'echo -n ([A-Za-z0-9+/=]+) >> [^\n]+\.b64', wire)
        if chunked:
            self.assertTrue(chunks)
            self.assertTrue(all(len(chunk) <= 56 for chunk in chunks))
            self.assertEqual(base64.b64decode(b''.join(chunks)), script.replace('\r\n', '\n').encode())
        else:
            self.assertFalse(chunks)

        out, folder = self.run_wire(wire)
        self.assertEqual(out.stdout, expected.encode())
        self.assertFalse(any(folder.glob('.minas-socat-*')))

    def test_windows_short_script_lf_and_crlf(self):
        script = "if true; then\n  printf 'nc-fixture r\\n'\nfi\n"
        for newline in ('\n', '\r\n'):
            with self.subTest(newline=repr(newline)):
                self.replay('nt', script.replace('\n', newline), 'nc-fixture r\n', False)

    def test_windows_long_script_preserves_body_and_normalizes_crlf(self):
        script = 'set -eu\n' + '# fixture filler\n' * 20 + "if true; then\n  printf '%s\\n' 'r $literal 中文'\nfi\n"
        for newline in ('\n', '\r\n'):
            with self.subTest(newline=repr(newline)):
                self.replay('nt', script.replace('\n', newline), 'r $literal 中文\n', True)

    def test_posix_short_and_long_scripts_lf_and_crlf(self):
        short = "if true; then\n  printf 'nc-fixture r\\n'\nfi\n"
        for filler in ('', '# fixture filler\n' * 20):
            for newline in ('\n', '\r\n'):
                with self.subTest(long=bool(filler), newline=repr(newline)):
                    self.replay('posix', (filler + short).replace('\n', newline), 'nc-fixture r\n', True)

    def test_overlapping_chunks_do_not_change_either_script(self):
        for platform in ('posix', 'nt'):
            with self.subTest(platform=platform):
                before_decode, decode = [], []
                for label in ('first fixture', 'second fixture'):
                    script = '# fixture filler\n' * 20 + f"printf '%s\\n' '{label}'\n"
                    lines = self.render_wire(platform, script).splitlines()
                    separator = next(i for i, line in enumerate(lines) if line.startswith(b'base64 -d '))
                    before_decode.append(lines[:separator])
                    decode.append(lines[separator:-1])
                # Give each session its own shell but hold both before decoding.
                wire = b'\n'.join([
                    b'(', *before_decode[0], b': > first-ready',
                    b'until [ -f second-ready ]; do sleep 0.02; done',
                    *decode[0], b': > first-done', b'exit', b') &', b'first=$!',
                    b'until [ -f first-ready ]; do sleep 0.02; done',
                    b'(', *before_decode[1], b': > second-ready',
                    b'until [ -f first-done ]; do sleep 0.02; done',
                    *decode[1], b'exit', b')', b'wait "$first"', b'exit', b'',
                ])
                out, folder = self.run_wire(wire)
                self.assertEqual(out.stdout, b'first fixture\nsecond fixture\n')
                self.assertFalse(any(folder.glob('.minas-socat-*')))

    def test_long_wire_setup_echo_does_not_obscure_command_output(self):
        wire = self.render_wire('posix', "printf 'fixture ready\\n'").decode()
        self.assertEqual(deploy.SocatClient._strip_noise(wire + 'fixture ready\n'), 'fixture ready')


class ConnectionCheckTests(unittest.TestCase):
    def setUp(self):
        self.client = deploy.SocatClient.__new__(deploy.SocatClient)
        self.client.connection = deploy.Connection('nas.example.test', '123')

    def test_partial_or_wrong_user_check_fails(self):
        for output in ('', '0', '0\nid: unknown user', '0\n1000\n/usr/bin/unzip',
                       '1000\nMINAS_CHECK_OK', '0\nprefix MINAS_CHECK_OK'):
            with self.subTest(output=output), patch.object(self.client, 'run_command', return_value=output):
                with self.assertRaises(RuntimeError):
                    self.client.check_connection()

    def test_none_checks_prerequisites_without_uploading(self):
        output = '0\n1000\n/usr/bin/unzip\n/usr/bin/python3\nMINAS_CHECK_OK\n'
        config = {'host': 'nas.example.test', 'uid': '123'}
        self.client.cert_dir = 'fixture'
        with patch.object(deploy, 'read_config', return_value=config), \
                patch.object(deploy, 'SocatClient', return_value=self.client), \
                patch.object(self.client, 'run_command', return_value=output) as run, \
                patch.object(self.client, 'upload') as upload, \
                patch.object(deploy, 'SshClient', side_effect=AssertionError('unexpected SSH')), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(deploy.main(['--select', 'none']), 0)
        self.assertIn('MINAS_CHECK_OK', run.call_args.args[0])
        upload.assert_not_called()

    def test_local_command_failure_overrides_partial_stdout(self):
        for code, stderr, match in ((124, '', '超时'), (127, 'nc: not found', 'nc'),
                                    (1, 'connection refused', 'connection refused')):
            result = subprocess.CompletedProcess([], code, '0\nMINAS_CHECK_OK\n', stderr)
            with self.subTest(code=code), patch.object(deploy.shutil, 'which', return_value='fixture'), \
                    patch.object(deploy.subprocess, 'run', return_value=result):
                with self.assertRaisesRegex(RuntimeError, match):
                    self.client.check_connection()

    def test_launcher_timeout_is_a_cli_error_without_command_text(self):
        with patch.object(deploy.shutil, 'which', return_value='fixture'), \
                patch.object(deploy.subprocess, 'run', side_effect=subprocess.TimeoutExpired('secret', 45)):
            with self.assertRaisesRegex(RuntimeError, '超时') as exc:
                self.client.check_connection()
        self.assertNotIn('secret', str(exc.exception))


class FragmentedReader(io.RawIOBase):
    def __init__(self, data, fragment):
        self.data, self.offset, self.fragment = data, 0, fragment

    def readable(self):
        return True

    def readinto(self, target):
        chunk = self.data[self.offset:self.offset + min(len(target), self.fragment)]
        target[:len(chunk)] = chunk
        self.offset += len(chunk)
        return len(chunk)


class ReplySocket:
    def __init__(self, data, fragment=7):
        self.data, self.offset, self.fragment = data, 0, fragment
        self.closed = False
        self.sent = b''

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.closed = True

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        self.sent += data

    def recv(self, size):
        chunk = self.data[self.offset:self.offset + min(size, self.fragment)]
        self.offset += len(chunk)
        return chunk

    def makefile(self, *args, **kwargs):
        return io.BufferedReader(FragmentedReader(self.data, self.fragment))


class BrokenSocket(ReplySocket):
    """recv() returns the scripted bytes, then raises `failure` instead of reporting a clean close."""

    def __init__(self, data, failure):
        super().__init__(data)
        self.failure = failure

    def recv(self, size):
        if self.offset >= len(self.data):
            raise self.failure
        return super().recv(size)


class SocatResponseTests(unittest.TestCase):
    def setUp(self):
        self.client = deploy.SocatClient.__new__(deploy.SocatClient)
        self.client.connection = SimpleNamespace(host='nas.example.test')
        self.client.server_cn = 'nas.fixture.test'
        self.client.ctx = SimpleNamespace(wrap_socket=lambda raw, **kwargs: raw)
        self.client._webdav_auth = None
        self.body = json.dumps({'data': {'webDAV': {'username': 'fixture用户', 'password': 'fixture密码'}}},
                               ensure_ascii=False).encode()
        self.auth = 'Basic ' + base64.b64encode('fixture用户:fixture密码'.encode()).decode()
        folder = tempfile.TemporaryDirectory(prefix='socat-upload-test-')
        self.addCleanup(folder.cleanup)
        self.local = Path(folder.name) / 'plugin.zip'
        self.local.write_bytes(b'fixture zip')

    def plain(self, status=200, length=True):
        headers = ('Content-Length: %d\r\n' % len(self.body)).encode() if length else b''
        return ('HTTP/1.1 %d Fixture\r\n' % status).encode() + headers + b'Connection: close\r\n\r\n' + self.body

    def chunked(self, chunks, extensions=False):
        payload = b''
        for chunk in chunks:
            header = '%x%s\r\n' % (len(chunk), ';fixture=yes' if extensions else '')
            payload += header.encode() + chunk + b'\r\n'
        payload += b'0\r\nX-Fixture: done\r\n\r\n' if extensions else b'0\r\n\r\n'
        return b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n' + payload

    def verify_response(self, data):
        reply = ReplySocket(data)
        with patch.object(deploy.socket, 'create_connection', return_value=reply) as connect:
            try:
                auth = self.client._webdav_password()
            except RuntimeError as error:
                self.fail('valid HTTP fixture was not decoded: %s' % error)
            self.assertEqual(auth, self.auth)
            self.assertEqual(self.client._webdav_password(), self.auth)
            connect.assert_called_once()
        self.assertTrue(reply.closed)
        self.assertIn(b'POST /cgi-bin/luci/filemgr/get_pool_info HTTP/1.1', reply.sent)

    def test_content_length_json_and_cached_credentials(self):
        self.verify_response(self.plain())

    def test_connection_close_delimited_json(self):
        self.verify_response(self.plain(length=False))

    def test_one_http_chunk(self):
        self.verify_response(self.chunked([self.body]))

    def test_multiple_chunks_with_a_utf8_character_split(self):
        split = self.body.index('用户'.encode()) + 1
        self.verify_response(self.chunked([self.body[:split], self.body[split:]]))

    def test_many_chunks_with_extensions_and_trailer(self):
        self.verify_response(self.chunked([self.body[i:i + 7] for i in range(0, len(self.body), 7)], True))

    def test_http_failure_does_not_cache_credentials_and_can_retry(self):
        bad, good = ReplySocket(self.plain(status=503)), ReplySocket(self.plain())
        with patch.object(deploy.socket, 'create_connection', side_effect=[bad, good]):
            with self.assertRaises(RuntimeError):
                self.client._webdav_password()
            self.assertIsNone(self.client._webdav_auth)
            self.assertTrue(bad.closed)
            self.assertEqual(self.client._webdav_password(), self.auth)

    def test_truncated_chunked_response_is_not_cached(self):
        for tail in (b'', b'0\r\n', b'0\r\nX-Fixture: partial', b'0\r\nX-Fixture: done\r\n'):
            reply = ReplySocket(self.chunked([self.body])[:-5] + tail)
            with self.subTest(tail=tail), patch.object(deploy.socket, 'create_connection', return_value=reply):
                with self.assertRaisesRegex(RuntimeError, 'IncompleteRead'):
                    self.client._webdav_password()
                self.assertIsNone(self.client._webdav_auth)
                self.assertTrue(reply.closed)
        self.verify_response(self.chunked([self.body]))

    def failure(self, action):
        """The text main() prints for the failure: it is all the user ever sees of the cause."""
        with self.assertRaises(RuntimeError) as caught:
            action()
        return str(caught.exception)

    def test_credentials_failure_names_its_cause(self):
        body = json.dumps({'code': 0, 'data': {}}).encode()
        cases = [
            (b'HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\n\r\n', 'get_pool_info 返回 HTTP 500'),
            ('HTTP/1.1 200 OK\r\n\r\n<html>login</html>'.encode(),
             'get_pool_info 获取 WebDAV 凭据失败：JSONDecodeError'),
            (b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % len(body) + body,
             "get_pool_info 获取 WebDAV 凭据失败：KeyError: 'webDAV'"),
            (self.chunked([self.body])[:-5], 'get_pool_info 获取 WebDAV 凭据失败：IncompleteRead'),
        ]
        for answer, expected in cases:
            with self.subTest(expected=expected):
                reply = ReplySocket(answer)
                with patch.object(deploy.socket, 'create_connection', return_value=reply):
                    message = self.failure(self.client._webdav_password)
                self.assertIn(expected, message)
                self.assertTrue(reply.closed)
                self.assertIsNone(self.client._webdav_auth)

    def test_connection_failure_while_fetching_credentials_names_its_cause(self):
        def refuse(raw, **_kwargs):
            raise OSError('connection refused')

        self.client.ctx = SimpleNamespace(wrap_socket=refuse)
        with patch.object(deploy.socket, 'create_connection', return_value=ReplySocket(b'')):
            message = self.failure(self.client._webdav_password)
        self.assertIn('get_pool_info 获取 WebDAV 凭据失败：OSError: connection refused', message)

    def test_unframed_credentials_never_reach_cli_diagnostics(self):
        secret = b'{"data":{"webDAV":{"username":"private-name","password":"private-password"}}}\r\n'
        reply = ReplySocket(secret)
        err = io.StringIO()
        self.client.cert_dir = 'fixture'
        self.client.check_connection = MagicMock()
        config = {'host': 'nas.example.test', 'uid': '123', 'channel': 'socat'}
        with patch.object(deploy, 'read_config', return_value=config), \
                patch.object(deploy, 'SocatClient', return_value=self.client), \
                patch.object(deploy.socket, 'create_connection', return_value=reply), \
                patch.object(deploy, 'deploy_plugin', side_effect=lambda *_: self.client._webdav_password()), \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            self.assertEqual(deploy.main(['--select', 'pcbackup']), 1)
        self.assertIn('BadStatusLine', err.getvalue())
        self.assertNotIn('private-name', err.getvalue())
        self.assertNotIn('private-password', err.getvalue())
        self.assertIsNone(self.client._webdav_auth)
        self.assertTrue(reply.closed)

    def upload(self, reply, remote='/pool0/data/.deploy_staging-fixture/plugin.zip'):
        self.client._webdav_auth = 'Basic already-fetched'
        with patch.object(deploy.socket, 'create_connection', return_value=reply) as connect:
            self.client.upload(self.local, remote)
        connect.assert_called_once_with(('nas.example.test', 5000), timeout=60)
        self.assertTrue(reply.closed)
        return reply

    def test_upload_is_judged_by_the_status_line(self):
        for answer in (b'HTTP/1.1 201 Created\r\n\r\n', b'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n',
                       b'HTTP/1.0 204 No Content\r\n\r\n'):
            with self.subTest(answer=answer):
                reply = self.upload(ReplySocket(answer))
                self.assertTrue(reply.sent.startswith(b'PUT /pool0/data/.deploy_staging-fixture/plugin.zip HTTP/1.1\r\n'))
                self.assertIn(b'Authorization: Basic already-fetched\r\nContent-Length: 11\r\n\r\nfixture zip',
                              reply.sent)

    def test_upload_requires_a_confirmed_put_status_and_hides_raw_text(self):
        for line in (b'HTTP/1.1 500 Failed in 20s', b'HTTP/1.1 202 Accepted', b'HTTP/1.1 207 Multi-Status',
                     b'HTTP/1.1 2010 invalid', b'private-name 201', b'HTTP/1.1 409 private-password'):
            with self.subTest(line=line):
                message = self.failure(lambda: self.upload(ReplySocket(line + b'\r\n\r\n')))
                self.assertIn('WebDAV 上传失败', message)
                self.assertNotIn('private-', message)

    def test_upload_failure_before_the_status_line_reports_the_cause(self):
        remote = '/pool0/data/.deploy_staging-fixture/plugin.zip'
        failures = [socket.timeout('timed out'), ConnectionResetError(104, 'reset by peer'),
                    ssl.SSLError('unexpected eof while reading')]
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                reply = BrokenSocket(b'', failure)
                message = self.failure(lambda: self.upload(reply))
                self.assertIn('WebDAV 上传失败 %s: 没有收到状态行' % remote, message)
                self.assertIn(str(failure), message)
        reply = ReplySocket(b'')
        message = self.failure(lambda: self.upload(reply))
        self.assertIn('没有收到状态行（服务器关闭了连接）', message)

    def test_upload_failure_keeps_the_verdict_once_the_status_line_arrived(self):
        reset = ConnectionResetError(104, 'reset by peer')
        self.upload(BrokenSocket(b'HTTP/1.1 201 Created\r\n\r\n', reset))
        for status, expected in ((b'HTTP/1.1 500 Server Error\r\n\r\n', 'HTTP/1.1 500 Internal Server Error'),
                                 (b'HTTP/1.1 409 Conflict\r\n', 'HTTP/1.1 409 Conflict')):
            with self.subTest(status=status):
                reply = BrokenSocket(status, reset)
                message = self.failure(lambda: self.upload(reply))
                self.assertIn('WebDAV 上传失败 /pool0/data/.deploy_staging-fixture/plugin.zip: ' + expected, message)
                self.assertTrue(reply.closed)
        message = self.failure(lambda: self.upload(ReplySocket(b'HTTP/1.1 20')))
        self.assertIn('没有收到状态行', message)


@unittest.skipUnless(tls_fixture.OPENSSL, "OpenSSL generates temporary test certificates")
class SocatUploadOverTlsTests(unittest.TestCase):
    """upload() against the loopback mTLS server of tls_fixture, ended the ways a server can end
    a connection: the status line decides, and a lost answer is reported with its cause."""

    REMOTE = '/pool0/data/.deploy_staging-fixture/plugin.zip'

    def setUp(self):
        self.pki = tls_fixture.XiaomiStylePki()
        self.addCleanup(self.pki.cleanup)
        folder = tempfile.TemporaryDirectory(prefix='socat-upload-tls-')
        self.addCleanup(folder.cleanup)
        self.local = Path(folder.name) / 'plugin.zip'
        self.local.write_bytes(b'fixture zip' * 400)
        with self.pki.serving('0'):            # the certificate probe every SocatClient starts with
            connection = SimpleNamespace(host='nas.example.test', uid='90000123', cert_dir=str(self.pki.cert_dir))
            self.client = deploy.SocatClient(connection)
        self.client._webdav_auth = 'Basic already-fetched'

    def upload(self, answer, ending):
        with self.pki.serving('0', tls_fixture.answering(answer, ending)):
            self.client.upload(self.local, self.REMOTE)

    def test_status_line_decides_however_the_peer_closes(self):
        for answer in (b'HTTP/1.1 201 Created\r\n\r\n', b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n'):
            for ending in (tls_fixture.clean, tls_fixture.abrupt):
                with self.subTest(answer=answer, ending=ending.__name__):
                    self.upload(answer, ending)
        with self.assertRaisesRegex(RuntimeError, 'WebDAV 上传失败 %s: HTTP/1.1 500' % self.REMOTE):
            self.upload(b'HTTP/1.1 500 Server Error\r\n\r\n', tls_fixture.abrupt)

    def test_only_close_delimited_credentials_require_a_clean_tls_close(self):
        body = b'{"data":{"webDAV":{"username":"user","password":"fixture"}}}'
        answer = b'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n' + body
        self.client._webdav_auth = None
        with self.pki.serving('0', tls_fixture.answering(answer, tls_fixture.abrupt)):
            with self.assertRaisesRegex(RuntimeError, 'get_pool_info'):
                self.client._webdav_password()
            self.assertIsNone(self.client._webdav_auth)
        fixed = b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % len(body) + body
        chunked = b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n%s\r\n0\r\n\r\n' % (len(body), body)
        for reply, ending in ((answer, tls_fixture.clean), (fixed, tls_fixture.abrupt), (chunked, tls_fixture.abrupt)):
            self.client._webdav_auth = None
            with self.subTest(reply=reply[:32]), self.pki.serving('0', tls_fixture.answering(reply, ending)):
                self.assertEqual(self.client._webdav_password(), 'Basic ' + base64.b64encode(b'user:fixture').decode())

    def test_lost_answer_is_reported_with_its_cause(self):
        for ending in (tls_fixture.abrupt, tls_fixture.reset):
            for answer in (b'', b'HTTP/1.1 20'):
                with self.subTest(ending=ending.__name__, answer=answer):
                    with self.assertRaises(RuntimeError) as caught:
                        self.upload(answer, ending)
                    self.assertIn('WebDAV 上传失败 %s: 没有收到状态行' % self.REMOTE, str(caught.exception))


class SocatStagingTests(unittest.TestCase):
    def setUp(self):
        resolver = patch.object(deploy.socket, 'gethostbyname', return_value='192.0.2.14')
        resolver.start()
        self.addCleanup(resolver.stop)
        self.plugin = SimpleNamespace(plugin_id='motrix', name='fixture', script='deploy/deploy.sh', pass_host=True)
        self.connection = SimpleNamespace(uid='1234', host='nas.example.test')
        self.client = MagicMock()
        self.attempt = 'a' * 32
        self.retry = 'b' * 32
        uuid = patch.object(deploy.uuid, 'uuid4', side_effect=[deploy.uuid.UUID(self.attempt),
                                                             deploy.uuid.UUID(self.retry)])
        uuid.start()
        self.addCleanup(uuid.stop)
        self.mark = f'MINAS_DEPLOY_OK_{self.attempt}'
        self.stage = f'/home/u1234/pool0/data/.deploy_staging-motrix-{self.attempt}'
        self.ready = f'MINAS_STAGE_OK_{self.attempt}'
        self.cleaned = f'MINAS_CLEANUP_OK_{self.attempt}'
        self.client.run_command.side_effect = [self.ready, self.mark, self.cleaned]

    def test_user_ownership_and_directory_mode_are_set_before_upload(self):
        with redirect_stdout(io.StringIO()):
            deploy._deploy_via_socat(self.plugin, self.connection, self.client, Path('fixture.zip'))
        setup = self.client.run_command.call_args_list[0].args[0]
        self.assertIn(f'mkdir -p {self.stage} && ', setup)
        self.assertIn(f'chown u1234:u1234 {self.stage} && ', setup)
        self.assertIn(f'chmod 755 {self.stage}', setup)
        self.assertIn(self.ready, setup)
        self.assertEqual([call[0] for call in self.client.mock_calls[:2]], ['run_command', 'upload'])
        self.client.upload.assert_called_once_with(Path('fixture.zip'),
                                                   f'/pool0/data/.deploy_staging-motrix-{self.attempt}/motrix.zip')
        install = self.client.run_command.call_args_list[1].args[0]
        self.assertTrue(install.startswith('set -eu; '))
        self.assertTrue(install.endswith(f"/bin/sh {self.stage}/package/deploy/deploy.sh 1234 192.0.2.14; "
                                         f"printf '\\n%s\\n' {self.mark}"))
        cleanup = self.client.run_command.call_args.args[0]
        self.assertTrue(cleanup.startswith(f'rm -rf {self.stage} && '))
        self.assertIn(self.cleaned, cleanup)

    def test_setup_failure_stops_before_upload(self):
        self.client.run_command.side_effect = RuntimeError('fixture permission failure')
        with self.assertRaisesRegex(RuntimeError, 'motrix.*暂存.*fixture permission failure') as error:
            deploy._deploy_via_socat(self.plugin, self.connection, self.client, Path('fixture.zip'))
        self.assertIn(self.stage, str(error.exception))
        self.client.upload.assert_not_called()

    def test_upload_error_keeps_the_stage_and_stops_before_install(self):
        self.client.upload.side_effect = OSError('connection lost')
        with self.assertRaisesRegex(RuntimeError, 'motrix.*上传.*connection lost') as error:
            deploy._deploy_via_socat(self.plugin, self.connection, self.client, Path('fixture.zip'))
        self.assertIn(self.stage, str(error.exception))
        self.client.run_command.assert_called_once()

    def run_batch(self, replies, expected):
        self.client.run_command.side_effect = replies
        config = {'host': 'nas.example.test', 'uid': '1234'}
        out, err = io.StringIO(), io.StringIO()
        with patch.object(deploy, 'read_config', return_value=config), \
                patch.object(deploy, 'make_client', return_value=self.client), \
                patch.object(deploy, 'package_plugin', return_value=1), \
                patch.object(deploy, 'fix_text_crlf', return_value=0), \
                redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(deploy.main(['--select', 'motrix,sysmon']), expected, err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_install_timeout_stops_without_cleanup_or_retry(self):
        out, err = self.run_batch([self.ready, RuntimeError('通道超时')], 1)
        self.assertNotIn('部署完成', out)
        self.assertIn(self.stage, err)
        self.assertRegex(err, 'motrix.*安装.*未确认.*通道超时')
        self.client.upload.assert_called_once()
        self.assertEqual(self.client.run_command.call_count, 2)

    def test_cleanup_timeout_warns_and_continues_batch(self):
        out, err = self.run_batch([
            self.ready, self.mark, RuntimeError('通道超时'),
            f'MINAS_STAGE_OK_{self.retry}', f'MINAS_DEPLOY_OK_{self.retry}', f'MINAS_CLEANUP_OK_{self.retry}',
        ], 0)
        self.assertEqual(out.count('部署完成'), 2)
        self.assertEqual(err.count('警告'), 1)
        self.assertRegex(err, '警告.*motrix.*已安装.*清理.*通道超时')
        self.assertIn(self.stage, err)
        self.assertEqual(self.client.upload.call_count, 2)

    def test_unconfirmed_cleanup_does_not_mask_second_install_failure(self):
        out, err = self.run_batch([
            self.ready, self.mark, f'echo {self.cleaned}',
            f'MINAS_STAGE_OK_{self.retry}', 'fixture install failed',
        ], 1)
        self.assertEqual(out.count('部署完成'), 1)
        self.assertRegex(err, '警告.*motrix.*已安装.*清理')
        self.assertIn('sysmon', err)
        self.assertIn('fixture install failed', err)
        self.assertEqual(self.client.run_command.call_count, 5)

    def test_unconfirmed_stage_stops_before_upload(self):
        self.client.run_command.side_effect = [f'mkdir: permission denied\nMINAS_STAGE_OK_{self.retry}']
        with self.assertRaisesRegex(RuntimeError, '暂存目录'):
            deploy._deploy_via_socat(self.plugin, self.connection, self.client, Path('fixture.zip'))
        self.client.upload.assert_not_called()
        self.client.run_command.assert_called_once()

    def test_failed_install_does_not_accept_existing_info(self):
        self.client.run_command.side_effect = [self.ready, 'cold-boot metadata not prepared', 'DEPLOY_OK', '']

        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, 'cold-boot metadata not prepared') as failure:
            deploy._deploy_via_socat(self.plugin, self.connection, self.client, Path('fixture.zip'))

        self.assertIn(self.stage, str(failure.exception))
        self.assertEqual(self.client.run_command.call_count, 2)

    def test_nonexact_marker_fails_and_retry_uses_its_own_stage(self):
        self.client.run_command.side_effect = [
            self.ready, f'Motrix ready {self.mark}\nfixture install failed',
            f'MINAS_STAGE_OK_{self.retry}', f'install output\nMINAS_DEPLOY_OK_{self.retry}\n',
            f'MINAS_CLEANUP_OK_{self.retry}',
        ]

        with redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'fixture install failed'):
                deploy._deploy_via_socat(self.plugin, self.connection, self.client, Path('fixture.zip'))
            deploy._deploy_via_socat(self.plugin, self.connection, self.client, Path('fixture.zip'))

        uploads = [call.args[1] for call in self.client.upload.call_args_list]
        self.assertEqual(uploads, [f'/pool0/data/.deploy_staging-motrix-{attempt}/motrix.zip'
                                   for attempt in (self.attempt, self.retry)])
        cleanups = [call.args[0] for call in self.client.run_command.call_args_list
                    if call.args[0].startswith('rm -rf ')]
        self.assertEqual(len(cleanups), 1)
        self.assertTrue(cleanups[0].startswith(
            f'rm -rf /home/u1234/pool0/data/.deploy_staging-motrix-{self.retry} && '))


if __name__ == '__main__':
    unittest.main()
