"""Offline tests for xiaomi-nas-root-tool-1.0.10.499.

No certificates, sockets, NAS, or root payloads are executed. The NAS transport is replaced by
FakeNas and the script under test is loaded from disk like the 462 test suite does. Unit tests cover
the pure builders and the swap/restore/staging helpers against scripted HTTP conversations; the
flow tests drive run() end to end on a small in-memory model of the plugin directory.

Run from the repository root:
    python -B -X utf8 -m unittest discover -s tests -p test_root_tool_499.py -v
"""
import argparse
import importlib.util
import io
import re
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOL_DIR = HERE.parent / "xiaomi-nas-root-tool-1.0.10.499"


def load(path, register=None):
    """Load a file from the tool dir; `register` puts it in sys.modules under the name the script
    itself imports (so `from minas_tool_common import ToolError` is the SAME class)."""
    spec = importlib.util.spec_from_file_location(register or path, str(TOOL_DIR / path))
    module = importlib.util.module_from_spec(spec)
    if register:
        sys.modules[register] = module
    spec.loader.exec_module(module)
    return module


COMMON = load("minas_tool_common.py", register="minas_tool_common")
ROOT = load("xiaomi-nas-root.py")

PUBKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPn4testfakekeytestfakekeytestfakeke y test@pc"
PLUGIN = "/pool0/plugin"
SRC = PLUGIN + "/pluginsrc"
STAGE = "/pool0/data/minas-root-tool"


def xml_list(*hrefs):
    """A PROPFIND 207 body listing the given hrefs; a trailing '/' means directory."""
    parts = ['<?xml version="1.0" encoding="utf-8" ?><D:multistatus xmlns:D="DAV:">']
    for href in hrefs:
        kind = "<D:resourcetype><D:collection/></D:resourcetype>" if href.endswith("/") else "<D:resourcetype/>"
        parts.append("<D:response><D:href>%s</D:href><D:propstat><D:prop>%s</D:prop>"
                     "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>" % (href, kind))
    parts.append("</D:multistatus>")
    return "".join(parts).encode()


class FakeNas:
    def __init__(self):
        self.dav_responses = {}      # (method, path) -> (code, body)
        self.dav_handler = None      # optional callable(method, path, body, extra)
        self.dav_calls = []
        self.api_responses = {}      # path -> dict
        self.api_calls = []
        self.request_response = (200, b"ok")
        self.request_calls = []
        self.uid = "90000123"
        self.webdav_user = "u90000123"
        self.server_name = "nas.test.0"

    def webdav_auth(self):
        return "Basic fake"

    def dav(self, method, path, body=None, extra=None, timeout=20):
        self.dav_calls.append((method, path, body, extra))
        if self.dav_handler:
            return self.dav_handler(method, path, body, extra)
        return self.dav_responses.get((method, path), (404, b""))

    def api(self, path, payload=None, timeout=15):
        self.api_calls.append((path, payload))
        return self.api_responses.get(path, {"code": 0, "result": "ok"})

    def request(self, port, method, path, headers=None, body=None, timeout=15):
        self.request_calls.append((port, method, path, headers))
        return self.request_response


class PluginDirModel:
    """In-memory model of <pool>/plugin: the stock tree, the one the tool builds, and the backup."""

    STOCK = {
        SRC + "/": [SRC + "/xunlei/", SRC + "/baidupan/"],
        SRC + "/xunlei/": [SRC + "/xunlei/files/", SRC + "/xunlei/ui/"],
        SRC + "/xunlei/ui/": [SRC + "/xunlei/ui/xunlei.cgi", SRC + "/xunlei/ui/static/"],
        SRC + "/baidupan/": [SRC + "/baidupan/files/", SRC + "/baidupan/ui/"],
        SRC + "/baidupan/ui/": [SRC + "/baidupan/ui/baidupan.cgi", SRC + "/baidupan/ui/static/"],
    }
    CGI = {SRC + "/xunlei/ui/xunlei.cgi": b"stock xunlei cgi",
           SRC + "/baidupan/ui/baidupan.cgi": b"stock baidupan cgi"}
    FAKE_CGI = {SRC + "/xunlei/ui/xunlei.cgi": b"#!/bin/bash\nfake"}

    def __init__(self):
        self.tree = "stock"       # stock | fake | partial | absent
        self.backup = None
        self.staged = False

    def handler(self, method, path, body, extra):
        if method == "MOVE" and path.startswith(STAGE + "/out/p/"):
            # the tool moves its cgi out of the staging dir into the (renamed-away) plugin tree
            if self.tree == "absent" and self.staged and (extra or {}).get("Destination") == SRC + "/xunlei/ui/xunlei.cgi":
                self.tree = "fake"
                return 201, b""
            return 403, b""
        if path.startswith(STAGE + "/"):
            if method == "MKCOL":
                self.staged = True
                return 201, b""
            if method == "DELETE":
                self.staged = False
                return 204, b""
            if method == "PROPFIND" and path == STAGE + "/":
                if self.staged:
                    return 207, xml_list(STAGE + "/", STAGE + "/r", STAGE + "/out/")
                return 404, b""
            if method == "PROPFIND" and path == STAGE + "/out/p/xunlei.cgi":
                return (207, b"") if self.staged else (404, b"")
            if method == "PUT":
                return (204, b"") if self.staged else (404, b"")
            return 404, b""          # GET of the completion marker: the model never writes it
        if method == "PROPFIND":
            if path == PLUGIN + "/":
                entries = [PLUGIN + "/plugintmp/"]
                if self.tree != "absent":
                    entries.append(SRC + "/")
                if self.backup:
                    entries.append(PLUGIN + "/" + self.backup + "/")
                return 207, xml_list(PLUGIN + "/", *entries)
            if self.tree == "stock" and path in self.STOCK:
                return 207, xml_list(path, *self.STOCK[path])
            if self.tree == "fake" and path == SRC + "/":
                return 207, xml_list(SRC + "/", SRC + "/xunlei/")
            if self.tree == "fake" and path == SRC + "/xunlei/":
                return 207, xml_list(SRC + "/xunlei/", SRC + "/xunlei/ui/")
            if self.tree == "fake" and path == SRC + "/xunlei/ui/":
                return 207, xml_list(SRC + "/xunlei/ui/", SRC + "/xunlei/ui/xunlei.cgi")
            if self.tree == "partial" and path == SRC + "/":
                return 207, xml_list(SRC + "/")
            return 404, b""
        if method == "GET":
            if self.tree == "stock" and path in self.CGI:
                return 200, self.CGI[path]
            if self.tree == "fake" and path in self.FAKE_CGI:
                return 200, self.FAKE_CGI[path]
            return 404, b""
        if method == "MOVE":
            dest = (extra or {}).get("Destination", "")
            if path == SRC + "/" and self.tree == "stock":
                self.backup = dest.rstrip("/").rsplit("/", 1)[-1]
                self.tree = "absent"
                return 201, b""
            if path == PLUGIN + "/" + str(self.backup) + "/" and dest == SRC + "/":
                self.backup, self.tree = None, "stock"
                return 201, b""
            return 403, b""
        if method == "MKCOL" and path.startswith(SRC + "/"):
            return 201, b""
        if method == "DELETE" and path == SRC + "/":
            self.tree = "absent"
            return 204, b""
        return 405, b""


class CommonTest(unittest.TestCase):
    def test_root_payload_contents(self):
        text = COMMON.root_payload(PUBKEY, 2324, "/home/u1/pool0/data/minas-root-tool/done", "tag")
        self.assertIn(PUBKEY, text)
        self.assertIn("TCP-LISTEN:2324", text)
        self.assertIn("/home/u1/pool0/data/minas-root-tool/done", text)
        self.assertIn("sed -i -E", text)
        for bad in ("just-a-key", 'ssh-ed25519 "x"', "ssh-ed25519 AAA\ninjected", "ssh-ed25519 AAA\rinjected"):
            with self.assertRaises(ValueError):
                COMMON.root_payload(bad, 2324, "/x/done", "tag")

    def test_propfind_items_and_foreign(self):
        body = xml_list("/a/", "/a/dir/", "/a/file%20x.txt")
        self.assertEqual(COMMON.propfind_items(body), [("/a/", True), ("/a/dir/", True), ("/a/file x.txt", False)])
        self.assertEqual(COMMON.foreign_entries(body, ["/a", "/a/dir", "/a/file x.txt"]), [])
        self.assertEqual(COMMON.foreign_entries(body, ["/a"]), ["/a/dir", "/a/file x.txt"])

    def test_list_dir(self):
        nas = FakeNas()
        nas.dav_responses[("PROPFIND", "/a/")] = (207, xml_list("/a/", "/a/dir/", "/a/f.txt"))
        self.assertEqual(COMMON.list_dir(nas, "/a"), [("dir", True), ("f.txt", False)])
        with self.assertRaises(COMMON.ToolError):
            COMMON.list_dir(nas, "/missing")

    def test_dav_path_quoting(self):
        self.assertEqual(COMMON.dav_path("pool0", "data", "a b", "x%y"), "/pool0/data/a%20b/x%25y")

    def test_dechunk(self):
        body = b"3\r\nok\n\r\n0\r\n\r\n"
        self.assertEqual(COMMON.dechunk(body), b"ok\n")
        self.assertEqual(COMMON.split_response(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + body),
                         (200, b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked", b"ok\n"))


class BuilderTest(unittest.TestCase):
    def test_cgi_script_contents(self):
        text = ROOT.build_cgi_script("/home/u90000123/pool0/data/minas-root-tool")
        self.assertIn('su", "-s", "/bin/sh", "root"', text)
        self.assertIn('D="/home/u90000123/pool0/data/minas-root-tool"', text)
        self.assertIn('"sh %s/r 2>&1" % work', text)
        self.assertIn("Content-Type: text/plain", text)
        self.assertIn("pty.fork()", text)

    def test_cgi_script_rejects_weird_paths(self):
        for bad in ("/home/u 1/x", "relative/path", "/home/u1/x;rm"):
            with self.assertRaises(COMMON.ToolError):
                ROOT.build_cgi_script(bad)

    def test_cgi_zip_member_mode(self):
        data = ROOT.build_cgi_zip("xunlei", ROOT.build_cgi_script("/home/u1/pool0/data/minas-root-tool"))
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            info = zf.getinfo("xunlei.cgi")
            self.assertEqual(info.create_system, 3)
            self.assertEqual(info.external_attr >> 16, 0o100755)   # regular file + 0755

    def test_parse_cgi_output(self):
        text = ("Content-Type: text/plain\r\n\r\nstage1_uid=12345 user=u90000123\n"
                "su_exit=0\nsu_output='ok'\ndone=ok uid=0 home=/home/rootx\n")
        fields = ROOT.parse_cgi_output(text)
        self.assertEqual(fields["stage1_uid"], "12345 user=u90000123")
        self.assertEqual(fields["su_exit"], "0")
        self.assertTrue(fields["done"].startswith("ok uid=0"))

    def test_access_token(self):
        nas = FakeNas()
        nas.api_responses["plugincenter/get_access_token"] = {"code": 0, "data": {"token": "t" * 32}}
        self.assertEqual(ROOT.access_token(nas), "t" * 32)
        nas.api_responses["plugincenter/get_access_token"] = {"code": 0, "data": None}
        with self.assertRaises(COMMON.ToolError):
            ROOT.access_token(nas)

    def test_choose_plugin(self):
        names = ["xunlei", "baidupan", "central"]
        digests = {"xunlei": "a" * 64, "baidupan": "b" * 64, "central": "HTTP-404"}
        self.assertEqual(ROOT.choose_plugin(names, digests, None), "xunlei")
        self.assertEqual(ROOT.choose_plugin(names, digests, "baidupan"), "baidupan")
        self.assertEqual(ROOT.choose_plugin(["baidupan", "central"], {"baidupan": "b" * 64}, None), "baidupan")
        with self.assertRaises(COMMON.ToolError):
            ROOT.choose_plugin(names, digests, "central")   # no web entry, cannot be borrowed
        with self.assertRaises(COMMON.ToolError):
            ROOT.choose_plugin(names, digests, "nope")
        with self.assertRaises(COMMON.ToolError):
            ROOT.choose_plugin([], {}, None)
        with self.assertRaises(COMMON.ToolError):
            ROOT.choose_plugin(["central"], {"central": "HTTP-404"}, None)

    def test_describe_failure(self):
        text = ROOT.describe_failure(401, "Status: 401 Unauthorized\n", {"su_output": "denied"})
        self.assertIn("HTTP 401", text)
        self.assertIn("denied", text)


class SourceSwapTest(unittest.TestCase):
    def test_fake_tree_recognition(self):
        model = PluginDirModel()
        self.assertIsNone(ROOT.fake_tree_plugin(FakeNasWith(model), "pool0"))
        model.tree = "fake"
        self.assertEqual(ROOT.fake_tree_plugin(FakeNasWith(model), "pool0"), "xunlei")
        model.tree = "partial"
        self.assertEqual(ROOT.fake_tree_plugin(FakeNasWith(model), "pool0"), "")

    def test_restore_is_noop_without_backup(self):
        model = PluginDirModel()
        self.assertIsNone(ROOT.restore_sources(FakeNasWith(model), "pool0"))
        self.assertEqual(model.tree, "stock")

    def test_restore_after_interrupted_run(self):
        for state in ("absent", "partial", "fake"):
            model = PluginDirModel()
            nas = FakeNasWith(model)
            nas.dav_handler("MOVE", SRC + "/", None, {"Destination": PLUGIN + "/pluginsrc.bak-minas-a1b2c3d4/"})
            model.tree = state
            self.assertEqual(ROOT.restore_sources(nas, "pool0"), "pluginsrc.bak-minas-a1b2c3d4")
            self.assertEqual((model.tree, model.backup), ("stock", None))

    def test_restore_stops_when_sources_are_not_ours(self):
        model = PluginDirModel()
        nas = FakeNasWith(model)
        nas.dav_handler("MOVE", SRC + "/", None, {"Destination": PLUGIN + "/pluginsrc.bak-minas-ffff0000/"})
        model.tree = "stock"          # something put a full tree back: not ours, do not delete anything
        with self.assertRaises(COMMON.ToolError) as ctx:
            ROOT.restore_sources(nas, "pool0")
        self.assertIn("已停手", str(ctx.exception))
        self.assertEqual([m for m, _p, _b, _e in nas.dav_calls if m in ("DELETE", "MOVE")], [])
        self.assertEqual(model.backup, "pluginsrc.bak-minas-ffff0000")

    def test_swap_sources_sequence(self):
        model = PluginDirModel()
        model.staged = True
        nas = FakeNasWith(model)
        backup = ROOT.swap_sources(nas, "pool0", "xunlei", STAGE + "/out/p/xunlei.cgi")
        self.assertRegex(backup, r"^pluginsrc\.bak-minas-[0-9a-f]{8}$")
        self.assertEqual([(m, p) for m, p, _b, _e in nas.dav_calls], [
            ("MOVE", SRC + "/"),
            ("MKCOL", SRC + "/"),
            ("MKCOL", SRC + "/xunlei/"),
            ("MKCOL", SRC + "/xunlei/ui/"),
            ("MOVE", STAGE + "/out/p/xunlei.cgi"),
        ])
        self.assertEqual((model.tree, model.backup), ("fake", backup))

    def test_swap_aborts_when_rename_fails(self):
        model = PluginDirModel()
        model.tree = "absent"
        nas = FakeNasWith(model)
        with self.assertRaises(COMMON.ToolError):
            ROOT.swap_sources(nas, "pool0", "xunlei", STAGE + "/out/p/xunlei.cgi")
        self.assertEqual(len(nas.dav_calls), 1)     # nothing else was touched

    def test_source_listing(self):
        model = PluginDirModel()
        names, digests = ROOT.source_listing(FakeNasWith(model), "pool0")
        self.assertEqual(names, ["baidupan", "xunlei"])
        self.assertEqual(digests["xunlei"], ROOT.hashlib.sha256(b"stock xunlei cgi").hexdigest())


class FakeNasWith(FakeNas):
    def __init__(self, model):
        super().__init__()
        self.model = model
        self.dav_handler = model.handler


class StageTest(unittest.TestCase):
    def test_stage_full_sequence(self):
        model = PluginDirModel()
        nas = FakeNasWith(model)
        payload = COMMON.root_payload(PUBKEY, 2324, "/home/u90000123/pool0/data/minas-root-tool/done", "tag")
        cgi_zip = ROOT.build_cgi_zip("xunlei", ROOT.build_cgi_script("/home/u90000123/pool0/data/minas-root-tool"))
        got = ROOT.stage(nas, "pool0", "xunlei", "/home/u90000123/pool0/data/minas-root-tool", payload, cgi_zip)
        self.assertEqual(got, STAGE + "/out/p/xunlei.cgi")
        puts = {p: b for m, p, b, _e in nas.dav_calls if m == "PUT"}
        self.assertEqual(puts[STAGE + "/r"], payload.encode())
        self.assertEqual(puts[STAGE + "/p.zip"], cgi_zip)
        api_path, api_payload = nas.api_calls[-1]
        self.assertEqual(api_path, "filemgr/decompress")
        self.assertEqual(api_payload, {"src_path": "/home/u90000123/pool0/data/minas-root-tool/p.zip",
                                       "dst_path": "/home/u90000123/pool0/data/minas-root-tool/out"})

    def test_stage_reuses_only_its_own_leftovers(self):
        nas = FakeNas()

        def handler(method, path, body, extra):
            if method == "PROPFIND" and path == STAGE + "/":     # our own leftovers from an earlier run
                return 207, xml_list(STAGE + "/", STAGE + "/r", STAGE + "/out/p/baidupan.cgi")
            if method == "PROPFIND":
                return 207, b""
            return (201 if method == "MKCOL" else 204), b""
        nas.dav_handler = handler
        ROOT.stage(nas, "pool0", "xunlei", "/home/u1/pool0/data/minas-root-tool", "payload", b"zip")
        self.assertEqual([(m, p) for m, p, _b, _e in nas.dav_calls][:4], [
            ("PROPFIND", STAGE + "/"), ("DELETE", STAGE + "/"), ("MKCOL", STAGE + "/"), ("MKCOL", STAGE + "/out/")])

    def test_stage_refuses_foreign_entries(self):
        nas = FakeNas()
        nas.dav_responses[("PROPFIND", STAGE + "/")] = (207, xml_list(STAGE + "/", STAGE + "/my-stuff/"))
        with self.assertRaises(COMMON.ToolError):
            ROOT.stage(nas, "pool0", "xunlei", "/home/u1/pool0/data/minas-root-tool", "payload", b"zip")
        self.assertEqual([m for m, _p, _b, _e in nas.dav_calls], ["PROPFIND"])


class TriggerTest(unittest.TestCase):
    def test_trigger_uses_token(self):
        nas = FakeNas()
        nas.request_response = (200, b"done=ok uid=0 home=/home/rootx\n")
        code, body = ROOT.trigger(nas, "xunlei", "tok123")
        self.assertEqual(code, 200)
        port, method, path, headers = nas.request_calls[0]
        self.assertEqual((port, method), (443, "GET"))
        self.assertTrue(path.startswith("/plugin/90000123/xunlei/x"))
        self.assertEqual(headers["Authorization"], "tok123")

    def test_trigger_network_error(self):
        nas = FakeNas()

        def boom(*_a, **_k):
            raise OSError("connection refused")
        nas.request = boom
        code, body = ROOT.trigger(nas, "xunlei", "tok123")
        self.assertIsNone(code)
        self.assertIn("refused", body)


class RunFlowTest(unittest.TestCase):
    """run() end to end on the in-memory model: cert/key/shell are stubbed, transport is the model."""

    def setUp(self):
        self.model = PluginDirModel()
        self.nas = FakeNasWith(self.model)
        self.nas.api_responses["plugincenter/get_access_token"] = {"code": 0, "data": {"token": "t" * 32}}
        self.nas.request_response = (200, b"stage1_uid=12345 user=u90000123\nsu_exit=0\ndone=ok uid=0 home=/home/rootx\n")
        self.tmp = tempfile.TemporaryDirectory()
        key = Path(self.tmp.name) / "k"
        key.write_text("private")
        Path(str(key) + ".pub").write_text(PUBKEY + "\n")
        self.reported = []
        self.patches = [(ROOT, "find_cert_dir", lambda _d: "certs"),
                        (ROOT, "Nas", lambda ip, cert_dir: self.nas),
                        (ROOT, "ssh_key_path", lambda: str(key)),
                        (ROOT, "verify_shell", lambda ip, port: (True, True)),
                        (ROOT, "report_shell", lambda ip, port, key_path, seen: self.reported.append((ip, port)))]
        for owner, name, value in self.patches:
            owner.__dict__[name] = value

    def tearDown(self):
        for owner, name, _value in self.patches:
            owner.__dict__.pop(name, None)
        self.tmp.cleanup()

    def args(self, **overrides):
        fields = dict(ip="nas.example", cert_dir=None, shell_port=2323, plugin=None, pool="pool0",
                      restore=False, cleanup=False)
        fields.update(overrides)
        return argparse.Namespace(**fields)

    def assert_device_restored(self):
        self.assertEqual((self.model.tree, self.model.backup, self.model.staged), ("stock", None, False))

    def test_success(self):
        ROOT.run(self.args())
        self.assert_device_restored()
        self.assertEqual(self.reported, [("nas.example", 2323)])
        port, method, path, headers = self.nas.request_calls[0]
        self.assertEqual((port, method, headers["Authorization"]), (443, "GET", "t" * 32))
        self.assertTrue(path.startswith("/plugin/90000123/xunlei/x"))
        payload = [b for m, p, b, _e in self.nas.dav_calls if m == "PUT" and p == STAGE + "/r"][0]
        self.assertIn(b"TCP-LISTEN:2323", payload)

    def test_failure_still_restores_and_reports_the_cause(self):
        self.nas.request_response = (401, b"Status: 401 Unauthorized\n")
        with self.assertRaises(COMMON.ToolError) as ctx:
            ROOT.run(self.args())
        self.assertIn("HTTP 401", str(ctx.exception))
        self.assert_device_restored()
        self.assertEqual(self.reported, [])

    def test_restore_only(self):
        ROOT.run(self.args(restore=True))
        self.assert_device_restored()
        self.assertEqual(self.nas.request_calls, [])          # no token request, no trigger

    def test_cleanup_only(self):
        self.model.staged = True
        ROOT.run(self.args(cleanup=True))
        self.assertEqual(self.model.staged, False)
        self.assertEqual(self.nas.request_calls, [])

    def test_refuses_without_third_party_plugins(self):
        self.model.tree = "absent"
        with self.assertRaises(COMMON.ToolError) as ctx:
            ROOT.run(self.args())
        self.assertIn("第三方插件", str(ctx.exception))
        self.assertEqual([m for m, *_rest in self.nas.dav_calls if m != "PROPFIND"], [])   # nothing written

    def test_refuses_when_the_pool_has_no_plugin_dir(self):
        self.nas.dav_handler = lambda method, path, body, extra: (404, b"")
        with self.assertRaises(COMMON.ToolError) as ctx:
            ROOT.run(self.args())
        self.assertIn("--pool", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
