"""Motrix deployment regressions use copied assets and local fixtures only."""
import configparser
import hashlib
import http.client
import http.server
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
import threading
import unittest


PLUGIN = Path(__file__).resolve().parents[1] / 'xiaomi-nas-plugin-motrix'
BOOT_REGISTRATION = PLUGIN.parent / 'nas-recovery/boot_registration.py'


class MotrixPatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='motrix-patch-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.assertEqual(self.root.resolve().parent, Path(tempfile.gettempdir()).resolve())
        self.ui = self.root / 'ui'
        shutil.copytree(PLUGIN / 'src/ui', self.ui)

    def snapshot(self):
        return {str(p.relative_to(self.ui)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.ui.rglob('*') if p.is_file()}

    def run_patch(self, ticket='0' * 64):
        return subprocess.run([sys.executable, str(PLUGIN / 'deploy/patch-web-assets.py'),
                               str(self.ui), '1234', ticket], capture_output=True, text=True,
                              encoding='utf-8', timeout=20)

    def test_repeat_patch_fails_without_changing_patched_assets(self):
        first = self.run_patch()
        self.assertEqual(first.returncode, 0, first.stderr)
        before = self.snapshot()
        second = self.run_patch()
        self.assertNotEqual(second.returncode, 0)
        self.assertEqual(self.snapshot(), before)

    def test_counter_validation_failure_leaves_all_input_files_unchanged(self):
        marker = 'globalThis.location?.origin??``'
        for p in self.ui.glob('assets/*.js'):
            content = p.read_text(encoding='utf-8')
            if marker in content:
                p.write_text(content.replace(marker, '`test-invalid-origin`', 1), encoding='utf-8')
                break
        else:
            self.fail('real upstream marker was not found')
        before = self.snapshot()
        out = self.run_patch()
        self.assertNotEqual(out.returncode, 0)
        self.assertIn('API origins', out.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_missing_upstream_chunk_does_not_modify_other_assets(self):
        (self.ui / 'assets/window-chrome-CZCTzY6z.js').unlink()
        before = self.snapshot()
        self.assertNotEqual(self.run_patch().returncode, 0)
        self.assertEqual(self.snapshot(), before)

    def test_normal_redeploy_overlays_original_assets_and_reuses_chunk_name(self):
        first = self.run_patch()
        self.assertEqual(first.returncode, 0, first.stderr)
        before = self.snapshot()
        shutil.copytree(PLUGIN / 'src/ui', self.ui, dirs_exist_ok=True)
        second = self.run_patch()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_fresh_overlay_can_change_ticket_without_double_prefixes(self):
        self.assertEqual(self.run_patch().returncode, 0)
        shutil.copytree(PLUGIN / 'src/ui', self.ui, dirs_exist_ok=True)
        out = self.run_patch('1' * 64)
        self.assertEqual(out.returncode, 0, out.stderr)
        html = (self.ui / 'index.html').read_text(encoding='utf-8')
        self.assertNotIn('/plugin/1234/motrix/plugin/1234/motrix/', html)
        assets = '\n'.join(p.read_text(encoding='utf-8') for p in self.ui.glob('assets/*.js')
                           if not p.name.startswith('window-chrome-motrix-'))
        self.assertIn('/api/' + '1' * 64, assets)

    @unittest.skipUnless(shutil.which('node'), 'Node is required to check the deployed connection notice')
    def test_connection_error_hides_ticket_and_clears_on_successful_retry(self):
        result = self.run_patch()
        self.assertEqual(result.returncode, 0, result.stderr)
        script = r"""
const assert = require('node:assert/strict');
const html = require('node:fs').readFileSync(process.argv[1], 'utf8');
const source = Array.from(html.matchAll(/<script>([\s\S]*?)<\/script>/g))
    .find(match => match[1].includes('motrix-connection-detail'))[1];
let box;
const document = {
    getElementById(id) { return box?.id === id ? box : null; },
    createElement() { return {style: {}, remove() { box = null; }}; },
    body: {append(element) { box = element; }}
};
const url = '/plugin/1234/motrix/api/' + '0'.repeat(64) + '/rpc/auth/status';
const replies = [{ok:false, status:503}, {ok:true}, {ok:true}, new Error(url), {ok:true}];
const window = {async fetch() {
    const reply = replies.shift();
    if (reply instanceof Error) throw reply;
    return reply;
}};
new Function('document', 'window', 'location', source)(document, window, {href:url});
(async () => {
    assert.equal((await window.fetch(url)).status, 503);
    assert.match(box.textContent, /503/);
    assert.doesNotMatch(box.textContent, /plugin\/1234|0{64}/);
    await window.fetch('/other');
    assert.ok(box);
    await window.fetch({url});
    assert.equal(box, null);
    await assert.rejects(window.fetch(url));
    assert.ok(box.textContent);
    assert.doesNotMatch(box.textContent, /plugin\/1234|0{64}/);
    await window.fetch(url);
    assert.equal(box, null);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(['node', '-e', script, str(self.ui / 'index.html')], capture_output=True,
                                text=True, encoding='utf-8', timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'Node is required to run the patched file list')
    def test_file_list_never_turns_a_multifile_task_into_one_download(self):
        result = self.run_patch()
        self.assertEqual(result.returncode, 0, result.stderr)
        bundle = self.ui / 'assets/index-CCC-_WZ2.js'
        # Execute the patched inspector expression with the same file hook inputs.
        script = r"""
const assert = require('node:assert/strict');
const bundle = require('node:fs').readFileSync(process.argv[1], 'utf8');
const start = bundle.indexOf('{files:_tf}=GB(e.id,i)');
const end = bundle.indexOf(',o=e.bt?.selectedFiles', start);
assert.ok(start >= 0 && end > start);
const inspect = new Function('e', 'GB', 'i', 'tp', 'let ' + bundle.slice(start, end) + '; return a');
const types = {Http: 'http', Ftp: 'ftp', Bt: 'bt', Magnet: 'magnet', Metalink: 'metalink'};
function rows(type, fileCount, files = []) {
    const e = {type, fileCount, status: 'completed', finalName: 'Pack', sizeWhenDone: 30,
               saveDir: '/nas/pool0/u1234/data/downloads'};
    return inspect(e, () => ({files}), false, types);
}
for (const type of ['bt', 'magnet', 'metalink']) {
    assert.deepEqual(rows(type, 2), []);
    assert.deepEqual(rows(type, 0), []);
    assert.equal(rows(type, 1).length, 1);
}
const real = [{index: 1, path: 'Pack/a.mkv', size: 25}, {index: 2, path: 'Pack/a.srt', size: 5}];
assert.deepEqual(rows('bt', 2, real), real.map(f => ({...f, path: '我的数据/downloads/' + f.path})));
assert.deepEqual(rows('http', 2), []);
for (const type of ['http', 'ftp']) {
    assert.equal(rows(type, 0)[0].path, '我的数据/downloads/Pack');
    assert.equal(rows(type, 1)[0].size, 30);
}
"""
        result = subprocess.run(['node', '-e', script, str(bundle)], capture_output=True,
                                text=True, encoding='utf-8', timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


class MotrixProxyTests(unittest.TestCase):
    def serve(self, handler):
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_browser_engine_query_uses_the_configured_upstream_origin(self):
        class Upstream(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.server.seen = self.headers
                self.rfile.read(int(self.headers['Content-Length']))
                same_origin = self.headers['Origin'] == 'http://' + self.headers['Host']
                self.send_response(200 if same_origin else 403)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"state":"ready"}' if same_origin else b'{"error":"cross-origin forbidden"}')

        tmp = tempfile.TemporaryDirectory(prefix='motrix-proxy-test-')
        self.addCleanup(tmp.cleanup)
        token = Path(tmp.name) / 'operator-token'
        token.write_text('fixture-operator', encoding='utf-8')
        upstream = self.serve(Upstream)
        origin = 'http://192.0.2.10:8080'
        proxy = runpy.run_path(str(PLUGIN / 'src/files/web_proxy.py'))
        gateway = self.serve(proxy['make_handler']('/plugin/1234/motrix/api/fixture',
                                                   '127.0.0.1', upstream.server_port, origin, token))
        client = http.client.HTTPConnection('127.0.0.1', gateway.server_port, timeout=4)
        self.addCleanup(client.close)
        client.request('POST', '/rpc/query/query:getEngineStatus', '{"args":[]}', {
            'Host': 'nas.example', 'Origin': 'https://nas.example',
            'X-Motrix-Web-Origin': 'https://nas.example', 'Referer': 'https://nas.example/plugins',
            'Authorization': 'Bearer fixture-browser', 'Content-Type': 'application/json',
        })
        response = client.getresponse()
        self.assertEqual(response.status, 200, response.read() if response.status != 200 else None)
        self.assertEqual(json.loads(response.read()), {'state': 'ready'})
        self.assertEqual(upstream.seen['Host'], '192.0.2.10:8080')
        self.assertEqual(upstream.seen['X-Motrix-Web-Origin'], origin)
        self.assertEqual(upstream.seen['Referer'], origin + '/')
        self.assertEqual(upstream.seen['Authorization'], 'Bearer fixture-operator')

    def open_gateway(self, upstream_handler):
        tmp = tempfile.TemporaryDirectory(prefix='motrix-proxy-test-')
        self.addCleanup(tmp.cleanup)
        token = Path(tmp.name) / 'operator-token'
        token.write_text('fixture-operator', encoding='utf-8')
        upstream = self.serve(upstream_handler)
        proxy = runpy.run_path(str(PLUGIN / 'src/files/web_proxy.py'))
        gateway = self.serve(proxy['make_handler']('/plugin/1234/motrix/api/fixture', '127.0.0.1',
                                                   upstream.server_port, 'http://192.0.2.10:8080', token))
        client = http.client.HTTPConnection('127.0.0.1', gateway.server_port, timeout=4)
        self.addCleanup(client.close)
        return client

    def test_string_rpc_results_are_sent_as_json(self):
        quoted = '带 "引号"\n下一行'
        strings = [('/rpc/query/query:getTrackerSyncStatus', 'idle'),
                   ('/rpc/query/query:fixtureEmpty', ''),
                   ('/rpc/command/command:fixture', quoted)]
        untouched = [('POST', '/rpc/query/query:getSettings', 200, 'application/json; charset=utf-8',
                      b'{"language":"zh-CN"}'),
                     ('POST', '/rpc/query/query:fixtureUnavailable', 503, 'text/plain; charset=utf-8',
                      b'engine unavailable'),
                     ('POST', '/api/fixture', 200, 'text/plain; charset=utf-8', b'plain'),
                     ('GET', '/rpc/auth/status', 200, 'application/json; charset=utf-8', b'{"authed":true}')]
        answers = {(method, path): (status, content_type, body)
                   for method, path, status, content_type, body in untouched}
        answers.update({('POST', path): (200, 'text/plain; charset=utf-8', value.encode('utf-8'))
                        for path, value in strings})
        answers[('GET', '/')] = (200, 'text/html; charset=utf-8', b'<link href="/assets/a.css"></body>')

        class Upstream(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.answer()

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.answer()

            def answer(self):
                status, content_type, body = answers[(self.command, self.path)]
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.end_headers()
                self.wfile.write(body)

        client = self.open_gateway(Upstream)

        def fetch(method, path):
            client.request(method, path, b'{"args":[]}' if method == 'POST' else None,
                           {'Content-Type': 'application/json'})
            response = client.getresponse()
            return response.status, response.getheader('Content-Type'), response.read()

        for path, value in strings:
            self.assertEqual(fetch('POST', path),
                             (200, 'application/json; charset=utf-8', json.dumps(value).encode('utf-8')))
        for method, path, status, content_type, body in untouched:
            self.assertEqual(fetch(method, path), (status, content_type, body))
        self.assertEqual(fetch('GET', '/')[:2], (200, 'text/html; charset=utf-8'))
        self.assertIn(b'href="/plugin/1234/motrix/api/fixture/assets/a.css"', fetch('GET', '/')[2])


@unittest.skipIf(os.name == 'nt', 'shell fixtures run on Linux or WSL')
class MotrixRestoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='motrix-restore-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.assertEqual(self.root.resolve().parent, Path(tempfile.gettempdir()).resolve())
        self.backup = self.root / 'backup'
        self.backup.mkdir()
        shutil.copyfile(BOOT_REGISTRATION, self.backup / 'boot_registration.py')
        self.plugin_home = plugin_home = self.root / 'plugin'
        for relative in ('src/ui', 'src/files', 'scripts'):
            (plugin_home / relative).mkdir(parents=True)
        (plugin_home / 'INFO').write_text('{}')
        (plugin_home / 'src/ui/icon.png').write_bytes(b'test-icon')
        for relative in ('src/ui/index.html', 'src/ui/config', 'src/ui/motrix.cgi',
                         'src/files/web_proxy.py', 'scripts/control'):
            (plugin_home / relative).write_text('{}')
        (self.backup / 'list-entry.json').write_text(json.dumps({'motrix': {'test': True}}))
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.stub('chown', 'exit 0')
        self.stub('id', f'case "$1" in -u) echo {os.geteuid()};; -g) echo {os.getegid()};; *) exit 2;; esac')
        self.stub('docker', 'exit 0')
        self.stub('hostname', 'printf "%s\\n" "$TEST_HOST_IPS"')
        self.stub('systemctl', 'printf "%s\\n" "$*" >> "$TEST_COMMANDS"')
        self.commands = self.root / 'commands'
        self.egress = self.root / 'egress-ran'
        self.stub('ip', 'case "$1" in route) printf "%s\\n" "$TEST_ROUTE";; *) printf "%s\\n" "$TEST_ADDR";; esac')
        self.installer = self.backup / 'install-web-proxy.sh'
        self.installer.write_text('''#!/bin/sh
printf '%s|%s\n' "$1" "$2" > "$TEST_PROXY_LOG"
template="${MOTRIX_NGINX_TEMPLATE:-$TEST_LEGACY_TEMPLATE}"
if [ -f "$template" ]; then cat "$template" > "$TEST_PROXY_TEMPLATE_LOG"; fi
exit "${TEST_PROXY_EXIT:-0}"
''')
        self.proxy_log = self.root / 'proxy-call'
        self.proxy_template_log = self.root / 'proxy-template'
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ['PATH'],
                        TEST_ROUTE='', TEST_HOST_IPS='', TEST_ADDR='', TEST_PROXY_LOG=str(self.proxy_log),
                        TEST_LEGACY_TEMPLATE=str(self.backup / 'motrix-nginx.conf.tmpl'),
                        TEST_PROXY_TEMPLATE_LOG=str(self.proxy_template_log),
                        TEST_COMMANDS=str(self.commands), TEST_EGRESS_RAN=str(self.egress))
        source = (PLUGIN / 'deploy/restore.sh').read_text()
        source = source.replace('/data/backup/plugins/motrix', str(self.backup))
        source = source.replace('HOME_DIR="/home/${USER_NAME}/plugin/motrix"', 'HOME_DIR="' + str(plugin_home) + '"')
        source = source.replace('/data/plugin', str(self.root / 'data/plugin'))
        source = source.replace('/data/docker/docker', str(self.bin / 'docker'))
        source = source.replace('/run/lock', str(self.root / 'run/lock'))
        self.script = self.root / 'restore.sh'
        self.script.write_text(source)

    def stub(self, name, body):
        path = self.bin / name
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o755)

    def restore(self, explicit=None):
        installed = self.backup / 'restore.sh'
        script = installed if installed.exists() else self.script
        return subprocess.run(['sh', str(script), '1234'] + ([explicit] if explicit else []),
                              env=self.env, capture_output=True, text=True, timeout=5)

    def test_explicit_ip_does_not_require_a_default_route(self):
        out = self.restore('192.0.2.10')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.proxy_log.read_text().strip(), '1234|192.0.2.10')

    def test_default_route_address_is_used(self):
        self.env['TEST_ROUTE'] = '1.1.1.1 via 192.0.2.1 dev eth0 src 192.0.2.20'
        out = self.restore()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.proxy_log.read_text().strip(), '1234|192.0.2.20')

    def test_missing_route_uses_local_ipv4_address(self):
        self.env['TEST_HOST_IPS'] = '2001:db8::10 192.0.2.30'
        out = self.restore()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(self.proxy_log.exists(), 'proxy restoration was silently skipped')
        self.assertEqual(self.proxy_log.read_text().strip(), '1234|192.0.2.30')

    def test_missing_hostname_address_uses_interface_address(self):
        self.env['TEST_ADDR'] = '    inet 192.0.2.40/24 brd 192.0.2.255 scope global eth0'
        out = self.restore()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(self.proxy_log.exists(), 'proxy restoration was silently skipped')
        self.assertEqual(self.proxy_log.read_text().strip(), '1234|192.0.2.40')

    def test_no_address_is_an_explicit_failure_and_can_be_retried(self):
        out = self.restore()
        self.assertNotEqual(out.returncode, 0, 'missing IP was reported as successful recovery')
        self.assertTrue(out.stderr.strip())
        self.assertFalse(self.proxy_log.exists())
        self.env['TEST_ROUTE'] = '1.1.1.1 dev eth0 src 192.0.2.50'
        self.assertEqual(self.restore().returncode, 0)
        self.assertEqual(self.proxy_log.read_text().strip(), '1234|192.0.2.50')

    def test_proxy_install_failure_is_not_hidden(self):
        self.env['TEST_PROXY_EXIT'] = '7'
        self.assertEqual(self.restore('192.0.2.60').returncode, 7)

    def test_docker_start_failure_is_visible_and_restore_can_retry(self):
        self.stub('docker', 'echo "fixture: Docker did not start the container" >&2; exit 23')
        out = self.restore('192.0.2.61')
        self.assertEqual(out.returncode, 23)
        self.assertIn('fixture: Docker did not start the container', out.stderr)
        self.assertFalse(self.proxy_log.exists())
        self.stub('docker', 'exit 0')
        self.assertEqual(self.restore('192.0.2.61').returncode, 0)

    def test_restore_leaves_an_explicitly_disabled_registration_alone(self):
        listing = self.root / 'data/plugin/u1234.list'
        listing.parent.mkdir(parents=True)
        self.stub('docker', 'exit 23')
        for flag in ('enable', 'install'):
            with self.subTest(flag=flag):
                disabled = {'motrix': {flag: False}, 'other': {'test': True}}
                listing.write_text(json.dumps(disabled))
                out = self.restore('192.0.2.61')
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertEqual(json.loads(listing.read_text()), disabled)
                self.assertFalse(self.proxy_log.exists())

    def test_restore_queues_pre_start_even_when_the_proxy_is_already_running(self):
        (self.backup / 'ensure-egress.sh').write_text('#!/bin/sh\ntouch "$TEST_EGRESS_RAN"\n')
        queued_pre_start = self.root / 'queued-pre-start'
        self.env['TEST_QUEUED_PRE_START'] = str(queued_pre_start)
        self.stub('systemctl', '''printf "%s\\n" "$*" >> "$TEST_COMMANDS"
case "$*" in
    '--no-block start motrix-web-proxy.service') exit 0 ;;  # Already running.
    '--no-block restart motrix-web-proxy.service') touch "$TEST_QUEUED_PRE_START" ;;
    *) exit 1 ;;
esac''')
        out = self.restore('192.0.2.70')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(queued_pre_start.exists(), 'the active proxy kept its previous outbound rules')
        self.assertEqual(self.proxy_log.read_text().strip(), '1234|192.0.2.70')
        self.assertFalse(self.egress.exists(), 'restore changed firewall rules without the proxy')

    def test_restore_reports_a_failed_restart_request(self):
        self.stub('systemctl', 'echo "fixture: cannot queue restart" >&2; exit 7')
        out = self.restore('192.0.2.70')
        self.assertEqual(out.returncode, 7)
        self.assertIn('fixture: cannot queue restart', out.stderr)

    def test_invalid_incoming_assets_leave_the_live_plugin_unchanged(self):
        source = (PLUGIN / 'deploy/deploy.sh').read_text(encoding='utf-8')
        stage = source.split("echo '==> Install Xiaomi plugin entry'\n", 1)[1]
        stage = stage.split('\nln -sfn "$HOME_DIR/src/ui"', 1)[0]
        stage = stage.replace('/data/plugin/www/icon', str(self.root / 'icons'))
        package = self.root / 'package'
        for relative in ('src/ui', 'src/files', 'licenses', 'deploy'):
            (package / relative).mkdir(parents=True)
        (package / 'INFO').write_text('{"version": "new"}')
        (package / 'src/files/web_proxy.py').write_text('# incoming proxy\n')
        shutil.copyfile(PLUGIN / 'deploy/patch-web-assets.py', package / 'deploy/patch-web-assets.py')
        proxy = self.plugin_home / 'src/files/web_proxy.py'
        proxy.write_text('# functioning proxy\n')
        (self.backup / 'ws-ticket').write_text('a' * 64)
        list_path = self.root / 'u1234.list'
        env = dict(self.env, ROOT=str(package), HOME_DIR=str(self.plugin_home), BACKUP_DIR=str(self.backup),
                   WWW_DIR=str(self.root / 'www'), UID_NUM='1234', USER_NAME='u1234', LIST_FILE=str(list_path),
                   BOOT_REGISTRATION=str(self.root / 'unused-boot-registration.py'))
        stage = stage.replace('/run/lock', str(self.root / 'run/lock'))
        out = subprocess.run(['sh', '-eu'], input=stage, env=env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn('Motrix assets are already patched or incomplete', out.stderr)
        self.assertFalse('a' * 64 in out.stderr, 'asset failure exposes the plugin ticket')
        self.assertTrue(proxy.is_file(), 'invalid assets removed the working proxy')
        self.assertEqual(proxy.read_text(), '# functioning proxy\n')
        self.assertEqual((self.plugin_home / 'INFO').read_text(), '{}')
        self.assertEqual((self.plugin_home / 'src/ui/icon.png').read_bytes(), b'test-icon')
        self.assertEqual(list(self.root.glob('.motrix-deploy-*')), [])

    def test_an_interrupted_restore_copy_is_not_published_and_can_be_retried(self):
        shutil.copytree(self.plugin_home, self.backup / 'motrix')
        shutil.rmtree(self.plugin_home)
        self.stub('cp', '''if [ "$1" = -a ]; then
    mkdir -p "$3"
    /bin/cp "$2/INFO" "$3/INFO"
    echo 'fixture: interrupted restoring files' >&2
    exit 23
fi
exec /bin/cp "$@"''')
        out = self.restore('192.0.2.72')
        self.assertNotEqual(out.returncode, 0)
        self.assertIn('fixture: interrupted restoring files', out.stderr)
        self.assertFalse(self.plugin_home.exists(), 'an incomplete plugin was published')

        (self.bin / 'cp').unlink()
        out = self.restore('192.0.2.72')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual((self.plugin_home / 'src/ui/icon.png').read_bytes(), b'test-icon')

    def save_snapshot(self, incoming_info=None, incoming_proxy=None, *, incoming_config=None, create_list_parent=True):
        source = (PLUGIN / 'deploy/deploy.sh').read_text(encoding='utf-8')
        stage = source.split("echo '==> Install Xiaomi plugin entry'\n", 1)[1]
        stage = stage.split('\nmkdir -p "$WWW_DIR" /data/plugin/www/icon', 1)[0]
        stage = stage.replace('/run/lock', str(self.root / 'run/lock'))
        list_path = self.root / 'data/plugin/u1234.list'
        if create_list_parent:
            list_path.parent.mkdir(parents=True, exist_ok=True)
        package = self.root / 'snapshot-package'
        if package.exists():
            shutil.rmtree(package)
        (package / 'deploy').mkdir(parents=True)
        (package / 'licenses').mkdir()
        shutil.copyfile(PLUGIN / 'licenses/LICENSE', package / 'licenses/LICENSE')
        shutil.copytree(self.plugin_home / 'src', package / 'src')
        if incoming_proxy is not None:
            (package / 'src/files/web_proxy.py').write_text(incoming_proxy)
        if incoming_info is None:
            shutil.copyfile(self.plugin_home / 'INFO', package / 'INFO')
        else:
            (package / 'INFO').write_text(json.dumps(incoming_info))
        if incoming_config is not None:
            (package / 'src/ui/config').write_text(incoming_config)
        shutil.copyfile(self.script, package / 'deploy/restore.sh')
        shutil.copyfile(self.installer, package / 'deploy' / self.installer.name)
        version = json.loads((package / 'INFO').read_text()).get('version', 'fixture')
        (package / 'deploy/motrix-nginx.conf.tmpl').write_text(f'# {version}\n')
        (package / 'deploy/patch-web-assets.py').write_text('# fixture\n')
        boot_registration = package / 'deploy/boot_registration.py'
        boot_registration.write_text(
            f'import runpy\nhelpers = runpy.run_path({str(BOOT_REGISTRATION)!r})\n'
            'write_json = helpers["write_json"]\nenable_on_deploy = helpers["enable_on_deploy"]\n')
        env = dict(self.env, ROOT=str(package), HOME_DIR=str(self.plugin_home), BACKUP_DIR=str(self.backup),
                   LIST_FILE=str(list_path), UID_NUM='1234', USER_NAME='u1234', BOOT_REGISTRATION=str(boot_registration))
        return subprocess.run(['sh', '-eu'], input=stage, env=env, capture_output=True, text=True, timeout=5)

    def test_fresh_deploy_creates_the_absent_shared_registration_parent(self):
        saved = self.save_snapshot(incoming_info={'version': 'new'}, create_list_parent=False)
        self.assertEqual(saved.returncode, 0, saved.stderr)
        listing = json.loads((self.root / 'data/plugin/u1234.list').read_text())
        self.assertEqual(listing['motrix']['info']['version'], 'new')

    def test_incoming_config_must_be_an_object_before_publication(self):
        original = self.save_snapshot(incoming_info={'version': 'old'})
        self.assertEqual(original.returncode, 0, original.stderr)
        invalid = self.save_snapshot(incoming_info={'version': 'new'}, incoming_config='[]')
        self.assertNotEqual(invalid.returncode, 0)
        self.assertEqual(json.loads((self.plugin_home / 'INFO').read_text())['version'], 'old')
        listing = json.loads((self.root / 'data/plugin/u1234.list').read_text())
        self.assertEqual(listing['motrix']['frontend'], {})

    def test_failed_registry_writes_keep_the_previous_complete_listing(self):
        saved = self.save_snapshot(incoming_info={'version': 'old'})
        self.assertEqual(saved.returncode, 0, saved.stderr)
        listing = self.root / 'data/plugin/u1234.list'
        previous = json.loads(listing.read_text())
        previous['other'] = {'test': True}
        listing.write_text(json.dumps(previous))
        site = self.root / 'write-fixture'
        site.mkdir()
        (site / 'sitecustomize.py').write_text('''import errno
import json
import os
from pathlib import Path

real_dump = json.dump
def short_write(data, stream, *args, **kw):
    name = Path(os.readlink(f'/proc/self/fd/{stream.fileno()}')).name
    if name == 'u1234.list' or name.startswith('.u1234.list-'):
        stream.write('{"other":')
        raise OSError(errno.ENOSPC, 'fixture: short registry write')
    return real_dump(data, stream, *args, **kw)

json.dump = short_write
''')
        self.env['PYTHONPATH'] = str(site)
        failed = self.save_snapshot(incoming_info={'version': 'new'})
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('fixture: short registry write', failed.stderr)
        self.assertEqual(json.loads(listing.read_text()), previous)
        failed = self.restore('192.0.2.73')
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('fixture: short registry write', failed.stderr)
        self.assertEqual(json.loads(listing.read_text()), previous)
        self.assertEqual(list(listing.parent.glob('.u1234.list-*')), [])
        del self.env['PYTHONPATH']
        recovered = self.restore('192.0.2.73')
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(json.loads(listing.read_text())['motrix']['info']['version'], 'new')
        self.assertEqual(json.loads(listing.read_text())['other'], {'test': True})

    def test_copy_failure_leaves_existing_recovery_snapshot_and_entry(self):
        previous_ui = self.backup / 'motrix/src/ui'
        previous_ui.mkdir(parents=True)
        (previous_ui.parents[1] / 'INFO').write_text('{"version": "old"}')
        (previous_ui / 'icon.png').write_bytes(b'old-icon')
        self.stub('cp', '''case "$3" in
    */.motrix-staging/motrix/home) echo "fixture: snapshot copy failed" >&2; exit 23 ;;
esac
exec /bin/cp "$@"''')
        out = self.save_snapshot(incoming_info={'version': 'new'}, incoming_proxy='# incoming proxy\n')
        self.assertNotEqual(out.returncode, 0)
        self.assertIn('fixture: snapshot copy failed', out.stderr)
        self.assertEqual((self.plugin_home / 'INFO').read_text(), '{}')
        self.assertEqual((self.plugin_home / 'src/files/web_proxy.py').read_text(), '{}')
        self.assertEqual((previous_ui / 'icon.png').read_bytes(), b'old-icon')
        self.assertEqual(json.loads((self.backup / 'list-entry.json').read_text()), {'motrix': {'test': True}})

    def test_deployment_keeps_runtime_writes_made_after_staging_starts(self):
        state = self.plugin_home / 'etc/state'
        state.parent.mkdir()
        state.write_text('before staging')
        inode = state.stat().st_ino
        self.env.update(TEST_LIVE_HOME=str(self.plugin_home), TEST_LIVE_STATE=str(state))
        self.stub('cp', '''/bin/cp "$@"
case "$2:$3" in
    "$TEST_LIVE_HOME":*/.motrix-deploy-*/home) printf 'written during staging' > "$TEST_LIVE_STATE" ;;
esac''')
        saved = self.save_snapshot(incoming_info={'version': 'new'})
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertEqual(state.read_text(), 'written during staging')
        self.assertEqual(state.stat().st_ino, inode)

    def test_failed_snapshot_publication_leaves_live_home_unchanged(self):
        original = self.save_snapshot(incoming_info={'version': 'old'}, incoming_proxy='# old proxy\n')
        self.assertEqual(original.returncode, 0, original.stderr)
        self.assertTrue((self.plugin_home / 'licenses/LICENSE').is_file())
        site = self.root / 'python-fixture'
        site.mkdir()
        (site / 'sitecustomize.py').write_text('''import errno
import os

real_rename = os.rename
def fail_backup(src, dst, *args, **kw):
    if str(src).endswith('/.motrix-staging/motrix'):
        raise OSError(errno.EIO, 'fixture: snapshot rename failed')
    return real_rename(src, dst, *args, **kw)

os.rename = fail_backup
''')
        self.env['PYTHONPATH'] = str(site)
        failed = self.save_snapshot(incoming_info={'version': 'new'}, incoming_proxy='# new proxy\n')
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('fixture: snapshot rename failed', failed.stderr)
        self.assertEqual(json.loads((self.plugin_home / 'INFO').read_text()), {'version': 'old'})
        self.assertEqual((self.plugin_home / 'src/files/web_proxy.py').read_text(), '# old proxy\n')
        self.assertEqual(json.loads((self.backup / 'motrix/home/INFO').read_text()), {'version': 'old'})
        self.assertEqual(json.loads((self.backup / 'motrix/list-entry.json').read_text())['motrix']['info']['version'], 'old')
        recovered = self.restore('192.0.2.73')
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(self.proxy_template_log.read_text(), '# old\n')

    def test_restore_finishes_interrupted_managed_publication_from_the_new_snapshot(self):
        original = self.save_snapshot(incoming_info={'version': 'old'}, incoming_proxy='# old proxy\n')
        self.assertEqual(original.returncode, 0, original.stderr)
        runtime = self.plugin_home / 'var/state'
        runtime.parent.mkdir()
        runtime.write_text('running state')
        runtime_inode = runtime.stat().st_ino
        site = self.root / 'python-fixture'
        site.mkdir()
        (site / 'sitecustomize.py').write_text('''import os

real_rename = os.rename
def interrupt_after_new_src(src, dst, *args, **kw):
    result = real_rename(src, dst, *args, **kw)
    if str(dst) == os.environ['TEST_LIVE_SRC'] and '/.motrix-deploy-' in str(src):
        os._exit(86)
    return result

os.rename = interrupt_after_new_src
''')
        self.env.update(PYTHONPATH=str(site), TEST_LIVE_SRC=str(self.plugin_home / 'src'))
        interrupted = self.save_snapshot(incoming_info={'version': 'new'}, incoming_proxy='# new proxy\n')
        self.assertEqual(interrupted.returncode, 86, interrupted.stderr)
        self.assertFalse((self.plugin_home / 'INFO').exists())
        del self.env['PYTHONPATH']
        leftovers = list(self.root.glob('.motrix-deploy-*'))
        self.assertEqual(len(leftovers), 1)
        unrelated = self.root / '.motrix-deploy-aaaaaaa1'
        unrelated.mkdir(mode=0o755)

        restored = self.restore('192.0.2.73')
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(json.loads((self.plugin_home / 'INFO').read_text()), {'version': 'new'})
        self.assertEqual((self.plugin_home / 'src/files/web_proxy.py').read_text(), '# new proxy\n')
        self.assertEqual(runtime.read_text(), 'running state')
        self.assertEqual(runtime.stat().st_ino, runtime_inode)
        listing = json.loads((self.root / 'data/plugin/u1234.list').read_text())
        self.assertEqual(listing['motrix']['info']['version'], 'new')
        self.assertEqual(self.proxy_template_log.read_text(), '# new\n')
        self.assertFalse(leftovers[0].exists())
        self.assertTrue(unrelated.exists())

    def test_restore_uses_previous_proxy_bundle_if_install_was_interrupted_before_live_switch(self):
        saved = self.save_snapshot(incoming_info={'version': 'old'})
        self.assertEqual(saved.returncode, 0, saved.stderr)
        site = self.root / 'interruption-fixture'
        site.mkdir()
        (site / 'sitecustomize.py').write_text('''import os

real_rename = os.rename
def interrupt_after_snapshot(src, dst, *args, **kw):
    result = real_rename(src, dst, *args, **kw)
    if str(src).endswith('/.motrix-staging/motrix'):
        os._exit(86)
    return result

os.rename = interrupt_after_snapshot
''')
        self.env['PYTHONPATH'] = str(site)
        failed = self.save_snapshot(incoming_info={'version': 'new'})
        self.assertEqual(failed.returncode, 86, failed.stderr)
        del self.env['PYTHONPATH']
        recovered = self.restore('192.0.2.73')
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(self.proxy_template_log.read_text(), '# old\n')
        self.assertEqual(json.loads((self.plugin_home / 'INFO').read_text())['version'], 'old')
        listing = json.loads((self.root / 'data/plugin/u1234.list').read_text())
        self.assertEqual(listing['motrix']['info']['version'], 'old')

    def test_restore_repairs_invalid_live_registration_files_from_a_valid_snapshot(self):
        saved = self.save_snapshot(incoming_info={'version': 'old'}, incoming_config='{"title":"live"}')
        self.assertEqual(saved.returncode, 0, saved.stderr)
        for relative, content in (('INFO', '{"truncated"'), ('INFO', '[]'),
                                  ('src/ui/config', '{"truncated"'), ('src/ui/config', '[]')):
            with self.subTest(relative=relative, content=content):
                (self.plugin_home / relative).write_text(content)
                recovered = self.restore('192.0.2.73')
                self.assertEqual(recovered.returncode, 0, recovered.stderr)
                listing = json.loads((self.root / 'data/plugin/u1234.list').read_text())
                self.assertEqual(listing['motrix']['info']['version'], 'old')
                self.assertEqual(listing['motrix']['frontend'], {'title': 'live'})
                self.assertEqual(json.loads((self.plugin_home / 'INFO').read_text())['version'], 'old')
                self.assertEqual(json.loads((self.plugin_home / 'src/ui/config').read_text()), {'title': 'live'})

    def test_restore_falls_back_when_latest_snapshot_registration_is_invalid(self):
        saved = self.save_snapshot(incoming_info={'version': 'old'})
        self.assertEqual(saved.returncode, 0, saved.stderr)
        retained = self.root / 'retained'
        shutil.copytree(self.backup / 'motrix', retained)
        saved = self.save_snapshot(incoming_info={'version': 'new'})
        self.assertEqual(saved.returncode, 0, saved.stderr)
        retained.rename(self.backup / '.motrix-previous')
        (self.backup / 'motrix/list-entry.json').write_text('{"motrix":{"frontend":[]}}')
        (self.plugin_home / 'src/ui/icon.png').unlink()

        recovered = self.restore('192.0.2.73')
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(json.loads((self.plugin_home / 'INFO').read_text())['version'], 'old')
        self.assertEqual(self.proxy_template_log.read_text(), '# old\n')
        listing = json.loads((self.root / 'data/plugin/u1234.list').read_text())
        self.assertEqual(listing['motrix']['info']['version'], 'old')

    def test_restore_keeps_using_the_external_registration_entry_for_a_legacy_snapshot(self):
        legacy = self.backup / 'motrix'
        shutil.copytree(self.plugin_home, legacy)
        legacy.chmod(0o755)
        (legacy / 'home').mkdir()
        (legacy / 'list-entry.json').write_text('{"motrix": {"ignored": true}}')
        shutil.rmtree(self.plugin_home)

        restored = self.restore('192.0.2.71')
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual((self.plugin_home / 'src/ui/icon.png').read_bytes(), b'test-icon')
        list_path = self.root / 'data/plugin/u1234.list'
        self.assertEqual(json.loads(list_path.read_text()), {'motrix': {'test': True}})

    def test_restore_repairs_an_old_partial_install_and_keeps_its_runtime_files(self):
        asset = self.plugin_home / 'src/ui/assets/app.js'
        asset.parent.mkdir()
        asset.write_text('complete asset')
        for name in ('etc', 'var', 'tmp'):
            runtime = self.plugin_home / name
            runtime.mkdir()
            (runtime / 'state').write_text('snapshot value')
        (self.plugin_home / 'tmp').chmod(0o770)
        shutil.copytree(self.plugin_home, self.backup / 'motrix')
        (self.plugin_home / 'tmp').chmod(0o700)
        runtime_inode = (self.plugin_home / 'tmp').stat().st_ino
        asset.unlink()
        (self.plugin_home / 'src/ui/stale-asset.js').write_text('partial prior copy')
        for name in ('etc', 'var', 'tmp'):
            (self.plugin_home / name / 'state').write_text('latest runtime value')

        restored = self.restore('192.0.2.73')
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(asset.read_text(), 'complete asset')
        self.assertFalse((self.plugin_home / 'src/ui/stale-asset.js').exists())
        for name in ('etc', 'var', 'tmp'):
            self.assertEqual((self.plugin_home / name / 'state').read_text(), 'latest runtime value')
        self.assertEqual(stat.S_IMODE((self.plugin_home / 'tmp').stat().st_mode), 0o770)
        self.assertEqual((self.plugin_home / 'tmp').stat().st_ino, runtime_inode)

    def test_restore_leaves_a_complete_newer_install_in_place(self):
        older_ui = self.backup / 'motrix/src/ui'
        shutil.copytree(self.plugin_home, older_ui.parents[1])
        (older_ui / 'older.js').write_text('only in the older release')
        (self.backup / 'list-entry.json').write_text(json.dumps({'motrix': {
            'info': {'version': 'old'}, 'frontend': {'fixture': 'old'}}}))
        (self.plugin_home / 'INFO').write_text('{"version": "new"}')
        newer_ui = self.plugin_home / 'src/ui'
        (newer_ui / 'config').write_text('{"fixture": "new"}')
        (newer_ui / 'newer.js').write_text('only in the installed release')

        restored = self.restore('192.0.2.74')
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(json.loads((self.plugin_home / 'INFO').read_text()), {'version': 'new'})
        self.assertEqual((newer_ui / 'newer.js').read_text(), 'only in the installed release')
        self.assertFalse((newer_ui / 'older.js').exists())
        entry = json.loads((self.root / 'data/plugin/u1234.list').read_text())['motrix']
        self.assertEqual(entry['info']['version'], 'new')
        self.assertEqual(entry['frontend'], {'fixture': 'new'})

    def test_restart_after_interrupted_publication_recovers_then_replaces_the_snapshot(self):
        previous = self.backup / '.motrix-previous'
        previous.mkdir(mode=0o700)
        shutil.copytree(self.plugin_home, previous / 'home')
        (previous / 'home/src/ui/obsolete.html').write_text('previous version')
        (previous / 'list-entry.json').write_text('{"motrix": {"retained": true}}')
        interrupted = self.backup / '.motrix-staging/motrix/home/src/ui'
        interrupted.mkdir(parents=True)
        (interrupted / 'partial.html').write_text('interrupted copy')
        shutil.rmtree(self.plugin_home)

        restored = self.restore('192.0.2.71')
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertTrue((self.plugin_home / 'src/ui/obsolete.html').exists())
        list_path = self.root / 'data/plugin/u1234.list'
        self.assertEqual(json.loads(list_path.read_text()), {'motrix': {'retained': True}})

        (self.plugin_home / 'src/ui/obsolete.html').unlink()
        (self.plugin_home / 'INFO').write_text('{"version": "new"}')
        self.stub('cp', 'exit 23')
        self.assertNotEqual(self.save_snapshot().returncode, 0)
        self.assertTrue((previous / 'home/src/ui/obsolete.html').exists())
        (self.bin / 'cp').unlink()

        saved = self.save_snapshot()
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertFalse(previous.exists())
        snapshot_ui = self.backup / 'motrix/home/src/ui'
        self.assertEqual(stat.S_IMODE(snapshot_ui.parents[2].stat().st_mode), 0o700)
        self.assertFalse((snapshot_ui / 'obsolete.html').exists())
        self.assertFalse((snapshot_ui / 'partial.html').exists())
        self.assertFalse(interrupted.exists())
        shutil.rmtree(self.plugin_home)
        restored = self.restore('192.0.2.71')
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(json.loads((self.plugin_home / 'INFO').read_text()), {'version': 'new'})
        self.assertEqual(json.loads(list_path.read_text())['motrix']['info']['version'], 'new')

    def test_generated_restore_service_retries_failures(self):
        source = (PLUGIN / 'deploy/deploy.sh').read_text()
        block = re.search(r'cat > /etc/systemd/system/motrix-restore.service <<UNIT\n.*?\nUNIT', source, re.S)
        self.assertIsNotNone(block)
        unit = self.root / 'restore.service'
        command = block.group().replace('/etc/systemd/system/motrix-restore.service', str(unit))
        env = dict(self.env, UID_NUM='1234', BACKUP_DIR=str(self.backup))
        out = subprocess.run(['sh'], input=command, env=env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        config = configparser.ConfigParser(interpolation=None)
        config.read(unit)
        self.assertEqual(config['Service'].get('Restart'), 'on-failure')
        self.assertEqual(config['Service'].get('RestartSec'), '5')


@unittest.skipIf(os.name == 'nt', 'shell fixtures run on Linux or WSL')
class MotrixEgressTests(unittest.TestCase):
    """Run the real outbound helper against stateful Docker and iptables stand-ins."""

    DOCKER = '''import json, os, sys
with open(os.environ['TEST_DOCKER_CALLS'], 'a') as log:
    log.write(' '.join(sys.argv[1:]) + '\\n')
if '-f' in sys.argv[1:]:
    print(os.environ.get('TEST_RUNNING', 'true'))
elif os.environ.get('TEST_INSPECT_FAILS') == '1':
    sys.exit(1)
else:
    print(json.dumps([{'HostConfig': {'NetworkMode': os.environ['TEST_MODE']},
                       'NetworkSettings': {'Networks': json.loads(os.environ['TEST_NETWORKS'])}}]))
'''
    IPTABLES = '''import json, os, sys
path = os.environ['TEST_FIREWALL']
try:
    with open(path) as stream:
        state = json.load(stream)
except FileNotFoundError:
    state = {'chains': {name: [] for name in os.environ['TEST_BUILTINS'].split()}, 'calls': []}
args = sys.argv[1:]
state['calls'].append(args)
chains, code = state['chains'], 0
if args[:2] != ['-t', 'nat'] or len(args) < 4:
    code = 2
elif ' '.join(args[2:]).startswith(os.environ.get('TEST_IPTABLES_FAIL', '\\0')):
    code = 1
else:
    operation, chain, rule = args[2], args[3], ' '.join(args[4:])
    if operation == '-N':
        if chain in chains:
            code = 1
        else:
            chains[chain] = []
    elif chain not in chains:
        code = 1
    elif operation == '-C':
        code = 0 if rule in chains[chain] else 1
    elif operation == '-F':
        chains[chain].clear()
    elif operation == '-A':
        chains[chain].append(rule)
    else:
        code = 2
with open(path, 'w') as stream:
    json.dump(state, stream)
sys.exit(code)
'''
    MOTRIX_RULE = ['-s', '172.17.0.2/32', '!', '-o', 'docker0', '-j', 'MASQUERADE']

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='motrix-egress-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.assertEqual(self.root.resolve().parent, Path(tempfile.gettempdir()).resolve())
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.state = self.root / 'firewall.json'
        self.calls = self.root / 'docker-calls'
        self.stub('sleep', 'exit 0')
        for name, body in (('docker', self.DOCKER), ('iptables', self.IPTABLES)):
            path = self.bin / name
            path.write_text('#!' + sys.executable + '\n' + body)
            path.chmod(0o755)
        source = (PLUGIN / 'deploy/ensure-egress.sh').read_text(encoding='utf-8')
        self.script = self.root / 'ensure-egress.sh'
        self.script.write_text(source.replace('/data/docker/docker', str(self.bin / 'docker')))
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ['PATH'],
                        TEST_DOCKER_CALLS=str(self.calls), TEST_FIREWALL=str(self.state),
                        TEST_BUILTINS='PREROUTING INPUT OUTPUT FORWARD POSTROUTING',
                        TEST_MODE='default', TEST_NETWORKS='{"bridge": {"IPAddress": "172.17.0.2"}}')

    def stub(self, name, body):
        path = self.bin / name
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o755)

    def run_helper(self, **changes):
        return subprocess.run(['sh', str(self.script)], env=dict(self.env, **changes),
                              capture_output=True, text=True, timeout=30)

    def firewall(self):
        if self.state.exists():
            return json.loads(self.state.read_text())
        return {'chains': dict.fromkeys(self.env['TEST_BUILTINS'].split(), []), 'calls': []}

    def docker_calls(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_only_the_motrix_address_is_masqueraded_and_a_repeat_changes_nothing(self):
        first = self.run_helper()
        self.assertEqual(first.returncode, 0, first.stderr)
        chains = self.firewall()['chains']
        self.assertEqual({name: chains[name] for name in chains if name not in self.env['TEST_BUILTINS'].split()},
                         {'MOTRIX_EGRESS': [' '.join(self.MOTRIX_RULE)]})
        self.assertEqual(chains['POSTROUTING'], ['-j MOTRIX_EGRESS'])
        self.assertEqual([call[2:] for call in self.firewall()['calls'][2:4]],
                         [['-F', 'MOTRIX_EGRESS'], ['-A', 'MOTRIX_EGRESS', *self.MOTRIX_RULE]])
        self.assertEqual(self.run_helper().returncode, 0)
        state = self.firewall()
        self.assertEqual([call[2:] for call in state['calls'][6:]],
                         [['-N', 'MOTRIX_EGRESS'], ['-C', 'MOTRIX_EGRESS', *self.MOTRIX_RULE],
                          ['-C', 'POSTROUTING', '-j', 'MOTRIX_EGRESS']])
        self.assertEqual(state['chains']['POSTROUTING'], ['-j MOTRIX_EGRESS'])

    def test_a_changed_container_address_replaces_only_the_old_motrix_rule(self):
        self.assertEqual(self.run_helper().returncode, 0)
        out = self.run_helper(TEST_NETWORKS='{"bridge": {"IPAddress": "172.17.0.9"}}')
        self.assertEqual(out.returncode, 0, out.stderr)
        chains = self.firewall()['chains']
        self.assertEqual(chains['MOTRIX_EGRESS'], ['-s 172.17.0.9/32 ! -o docker0 -j MASQUERADE'])
        self.assertEqual(chains['POSTROUTING'], ['-j MOTRIX_EGRESS'])

    def test_unsupported_network_or_address_never_reaches_iptables(self):
        for changes in ({'TEST_MODE': 'host'}, {'TEST_MODE': 'proxy-net'}, {'TEST_INSPECT_FAILS': '1'},
                        {'TEST_NETWORKS': '{"bridge": {"IPAddress": "8.8.8.8"}}'},
                        {'TEST_NETWORKS': '{"bridge": {"IPAddress": ""}}'},
                        {'TEST_NETWORKS': '{"bridge": {"IPAddress": "2001:db8::2"}}'},
                        {'TEST_NETWORKS': '{"bridge": {"IPAddress": "172.17.0.2"}, "lan": {"IPAddress": "172.18.0.2"}}'}):
            with self.subTest(changes=changes):
                out = self.run_helper(**changes)
                self.assertNotEqual(out.returncode, 0, out.stdout)
                self.assertTrue(out.stderr.strip(), 'silent refusal')
                self.assertFalse(self.state.exists(), 'iptables was called')

    def test_a_stopped_container_is_neither_started_nor_given_rules(self):
        out = self.run_helper(TEST_RUNNING='false')
        self.assertNotEqual(out.returncode, 0)
        self.assertIn('did not start', out.stderr)
        self.assertFalse(self.state.exists())
        self.assertTrue(all(call.startswith('inspect --type container ') for call in self.docker_calls()),
                        'the helper tried to change the container')

    def test_firewall_failure_is_reported_without_the_rule(self):
        out = self.run_helper(TEST_IPTABLES_FAIL='-A MOTRIX_EGRESS')
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn('MASQUERADE', self.firewall()['chains']['MOTRIX_EGRESS'])
        self.assertEqual(self.firewall()['chains']['POSTROUTING'], [], 'a jump to an empty chain was added')

    def test_deployment_replaces_the_root_run_helper_without_rewriting_it_in_place(self):
        stage = re.search(r"echo '==> Install Motrix outbound network helper'\n.*?(?=\necho '==> Install Xiaomi plugin entry')",
                          (PLUGIN / 'deploy/deploy.sh').read_text(encoding='utf-8'), re.S).group()
        package = self.root / 'package/deploy'
        package.mkdir(parents=True)
        shutil.copyfile(PLUGIN / 'deploy/ensure-egress.sh', package / 'ensure-egress.sh')
        backup = self.root / 'backup'
        backup.mkdir(mode=0o700)
        installed = backup / 'ensure-egress.sh'
        installed.write_text('#!/bin/sh\n# previous version\n')
        self.stub('mv', 'exit 1')
        env = dict(self.env, ROOT=str(self.root / 'package'), BACKUP_DIR=str(backup))
        out = subprocess.run(['sh', '-eu'], input=stage, env=env, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(installed.read_text(), '#!/bin/sh\n# previous version\n',
                         'a failed install changed the helper in use')
        self.assertEqual(list(backup.iterdir()), [installed])
        (self.bin / 'mv').unlink()
        out = subprocess.run(['sh', '-eu'], input=stage, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(installed.read_bytes(), (package / 'ensure-egress.sh').read_bytes())
        self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o755)
        self.assertEqual([p.name for p in backup.iterdir()], ['ensure-egress.sh'])

    def test_overlapping_egress_publications_use_independent_files(self):
        script = (PLUGIN / 'deploy/deploy.sh').read_text(encoding='utf-8')
        stage = re.search(r"echo '==> Install Motrix outbound network helper'\n.*?(?=\necho '==> Install Xiaomi plugin entry')",
                          script, re.S).group()
        package = self.root / 'package/deploy'
        package.mkdir(parents=True)
        helper = '#!/bin/sh\n# complete copy\n'
        (package / 'ensure-egress.sh').write_text(helper)
        stage_path = self.root / 'install-helper.sh'
        stage_path.write_text(stage)
        backup = self.root / 'backup'
        self.stub('cp', '''if [ "${TEST_INNER:-0}" = 1 ]; then exec /bin/cp "$@"; fi
exec 3>"$2"
printf '#!/bin/sh\\n' >&3
TEST_INNER=1 sh -eu "$TEST_STAGE"
printf '# complete copy\\n' >&3''')
        env = dict(self.env, ROOT=str(package.parent), BACKUP_DIR=str(backup), TEST_STAGE=str(stage_path))
        out = subprocess.run(['sh', '-eu', str(stage_path)], env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual((backup / 'ensure-egress.sh').read_text(), helper)
        self.assertEqual([p.name for p in backup.iterdir()], ['ensure-egress.sh'])

    def test_failed_upgrade_still_restores_egress_for_the_previous_container(self):
        stage = (PLUGIN / 'deploy/deploy.sh').read_text(encoding='utf-8')
        stage = stage[stage.index("echo '==> Wait for health'\n"):]
        backup = self.root / 'backup'
        backup.mkdir()
        ran = self.root / 'egress-ran'
        (backup / 'ensure-egress.sh').write_text('#!/bin/sh\ntouch "$TEST_EGRESS_RAN"\n')
        self.stub('curl', 'exit 22')
        env = dict(self.env, DOCKER=str(self.bin / 'docker'), CONTAINER='motrix-server',
                   OLD_CONTAINER='motrix-server-before-local-port-20261203-000000', PORT='8080',
                   BACKUP_DIR=str(backup), TEST_EGRESS_RAN=str(ran))
        out = subprocess.run(['sh', '-eu'], input=stage, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 1)
        self.assertEqual(self.docker_calls(), [
            'logs --tail 50 motrix-server', 'rm -f motrix-server',
            'rename motrix-server-before-local-port-20261203-000000 motrix-server', 'start motrix-server'])
        self.assertTrue(ran.exists(), 'the previous container was left without outbound access')


if __name__ == '__main__':
    unittest.main()
