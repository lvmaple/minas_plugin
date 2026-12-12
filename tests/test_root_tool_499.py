"""Offline tests for xiaomi-nas-root-tool-1.0.10.499.

No NAS or root payloads are executed. The NAS transport is replaced by FakeNas and the script under test
is loaded from disk like the 462 test suite does. Unit tests cover the pure builders and the
swap/restore/staging helpers against scripted HTTP conversations; the flow tests drive run() end to
end on a small in-memory model of the plugin directory. ResponseReadTests scripts a connection that
fails mid-answer; ResponseOverTlsTests does the same against the loopback mTLS server of
tls_fixture (needs `openssl` on PATH). NasTlsTest runs the real certificate handling against it.

Run from the repository root:
    python -B -X utf8 -m unittest discover -s tests -p test_root_tool_499.py -v
"""
import argparse
import base64
import importlib.util
import io
import json
import re
import socket
import ssl
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import tls_fixture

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

    def test_tls_context_drops_only_strict_verification(self):
        default = ssl.create_default_context()
        default.verify_flags |= ssl.VERIFY_X509_STRICT       # on by default since Python 3.13
        expected = int(default.verify_flags) & ~int(ssl.VERIFY_X509_STRICT)
        with patch.object(ssl, "create_default_context", lambda **_kwargs: default), \
                patch.object(ssl.SSLContext, "load_cert_chain") as load_cert:
            context = COMMON.tls_context("ca.pem", "cert.pem", "key.pem")
        self.assertEqual(int(context.verify_flags), expected)
        self.assertEqual((context.verify_mode, context.check_hostname), (ssl.CERT_REQUIRED, True))
        load_cert.assert_called_once_with("cert.pem", "key.pem")

    def test_failed_cn_probe_reports_the_last_failure(self):
        """An unreachable NAS is not a missing server CN: the real cause has to reach the user."""
        with tempfile.TemporaryDirectory() as temp:
            body = base64.b64encode(b"cn=nas.90000123.abcd.2").decode()
            Path(temp, "90000123_abcd_cert.pem").write_text(
                "-----BEGIN CERTIFICATE-----\n%s\n-----END CERTIFICATE-----\n" % body)
            with patch.object(COMMON, "tls_context"), \
                    patch.object(socket, "create_connection",
                                 side_effect=OSError("connection refused")) as connect:
                with self.assertRaises(COMMON.ToolError) as caught:
                    COMMON.Nas("nas.example", temp)
            self.assertEqual(connect.call_count, 5)         # every role suffix was tried
        self.assertIn("connection refused", str(caught.exception))


class ScriptedSocket:
    """recv() returns the scripted pieces in order; an exception in the script is raised instead."""

    def __init__(self, *pieces):
        self.pieces = list(pieces)
        self.closed = False

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        pass

    def recv(self, size):
        piece = self.pieces.pop(0)
        if isinstance(piece, BaseException):
            raise piece
        return piece

    def close(self):
        self.closed = True


RESET = ConnectionResetError(104, "connection reset by peer")
LENGTH_HEAD = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n"
CHUNKED_HEAD = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"


class ResponseReadTests(unittest.TestCase):
    """A connection that fails while a response is being read must not pass for the end of it."""

    def read(self, *pieces):
        return COMMON._read_response(ScriptedSocket(*pieces), 1)

    def test_complete_response_survives_an_unclean_close(self):
        self.assertEqual(self.read(LENGTH_HEAD + b"0123456789", RESET), LENGTH_HEAD + b"0123456789")
        body = b"5\r\nhello\r\n0\r\n\r\n"
        self.assertEqual(self.read(CHUNKED_HEAD + body[:-1], b"\n", RESET), CHUNKED_HEAD + body)

    def test_truncated_content_length_answer_is_an_error_naming_the_cause(self):
        for answer in (LENGTH_HEAD + b"01234", b"HTTP/1.1 200 OK\r\nContent-Len"):
            with self.subTest(answer=answer):
                sock = ScriptedSocket(answer, RESET)
                with self.assertRaises(OSError) as caught:
                    COMMON._read_response(sock, 1)
                self.assertIn("响应不完整, ConnectionResetError: [Errno 104] connection reset by peer", str(caught.exception))

    def test_truncated_chunked_answer_is_an_error(self):
        for body in (b"5\r\nhel", b"5\r\nhello\r\n", b"5\r\nhello\r\n7\r\nabc"):
            with self.subTest(body=body):
                with self.assertRaisesRegex(OSError, "响应不完整"):
                    self.read(CHUNKED_HEAD + body, RESET)

    def test_silence_before_a_framed_answer_is_complete_is_an_error(self):
        silence = [socket.timeout("timed out")] * 3
        with self.assertRaisesRegex(OSError, "响应不完整, 连续 3 次等待超时"):
            self.read(LENGTH_HEAD + b"0123", *silence)
        # A server that answers and then keeps the connection open is not a failure.
        self.assertEqual(self.read(LENGTH_HEAD + b"0123456789", *silence), LENGTH_HEAD + b"0123456789")

    def test_answer_cut_short_by_a_clean_close_is_an_error_too(self):
        """The common case: the peer simply closes (or its close looks clean to TLS) before the end."""
        for answer in (LENGTH_HEAD + b"01234", b"HTTP/1.1 200 OK\r\nContent-Len", b""):
            with self.subTest(answer=answer):
                with self.assertRaisesRegex(OSError, "响应不完整, 对端关闭了连接"):
                    self.read(answer, b"")

    def test_last_chunk_requires_the_final_empty_line(self):
        end = CHUNKED_HEAD + b"2\r\n{}\r\n0\r\n"
        for suffix in (b"", b"\r", b"X-Test: partial", b"X-Test: ok\r\n"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(OSError, "响应不完整"):
                self.read(end + suffix, b"")
        complete = end + b"X-Test: ok\r\n\r\n"
        self.assertEqual(self.read(complete, RESET), complete)

    def test_close_delimited_body_requires_eof(self):
        head = b"HTTP/1.1 200 OK\r\n\r\n"
        self.assertEqual(self.read(head + b"{}", b""), head + b"{}")     # clean close
        with self.assertRaisesRegex(OSError, "响应不完整"):
            self.read(head + b"partial", RESET)
        with self.assertRaisesRegex(OSError, "响应不完整"):
            self.read(head + b"partial", *([socket.timeout()] * 3))

    def test_bodiless_success_statuses_carry_no_body_to_wait_for(self):
        self.assertEqual(self.read(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n", b""),
                         b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n")

    def session(self, *pieces):
        nas = COMMON.Nas.__new__(COMMON.Nas)
        nas.ip, nas.server_name = "nas.example.test", "nas.90000123.abcd.0"
        nas.ctx = MagicMock(wrap_socket=lambda raw, **_kwargs: ScriptedSocket(*pieces))
        return nas, patch.object(socket, "create_connection", return_value=MagicMock())

    def test_api_answer_cut_off_midway_is_a_network_failure_not_bad_json(self):
        answer = b'{"code":0,"data":{"webDAV":{"username":"u1"'
        nas, connect = self.session(CHUNKED_HEAD + b"%x\r\n" % len(answer) + answer, RESET)
        with connect:
            with self.assertRaises(COMMON.ApiError) as caught:
                nas.api("filemgr/get_pool_info", {"selector": ["webDAV"]})
        message = str(caught.exception)
        self.assertIn("filemgr/get_pool_info 网络异常（响应不完整", message)
        self.assertIn("connection reset by peer", message)

    def test_download_cut_off_midway_is_not_returned_as_a_shorter_file(self):
        nas, connect = self.session(LENGTH_HEAD + b"01234", RESET)
        with connect:
            with self.assertRaises(OSError):
                nas.request(5000, "GET", "/pool0/plugin/pluginsrc/xunlei/ui/xunlei.cgi")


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


@unittest.skipUnless(tls_fixture.OPENSSL, "OpenSSL generates temporary test certificates")
class NasTlsTest(unittest.TestCase):
    """Nas's certificate handling against a loopback mTLS server whose CA has Xiaomi's defect:
    CA:TRUE without the critical flag, which the strict verification of Python 3.13+ rejects."""

    def setUp(self):
        self.pki = tls_fixture.XiaomiStylePki()
        self.addCleanup(self.pki.cleanup)

    def test_strict_default_accepts_a_ca_without_critical_basic_constraints(self):
        with self.pki.serving("0"):
            nas = COMMON.Nas("nas.example.test", str(self.pki.cert_dir))
        self.assertEqual((nas.uid, nas.server_name), ("90000123", "nas.90000123.abcd.0"))

    def test_server_name_outside_the_candidates_is_rejected_with_the_cause(self):
        with self.pki.serving("9"):
            with self.assertRaises(COMMON.ToolError) as caught:
                COMMON.Nas("nas.example.test", str(self.pki.cert_dir))
        self.assertIn("Hostname mismatch", str(caught.exception))


@unittest.skipUnless(tls_fixture.OPENSSL, "OpenSSL generates temporary test certificates")
class ResponseOverTlsTests(unittest.TestCase):
    """The read loop against a real TLS peer, ended the ways a server can end a connection."""

    BODY = json.dumps({"code": 0, "data": {"webDAV": {"username": "u90000123", "password": "fixture"}}}).encode()
    LENGTH = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(BODY)
    CHUNKED = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n" % len(BODY)

    def setUp(self):
        self.pki = tls_fixture.XiaomiStylePki()
        self.addCleanup(self.pki.cleanup)

    def api(self, answer, ending):
        with self.pki.serving("0", tls_fixture.answering(answer, ending)):
            nas = COMMON.Nas.__new__(COMMON.Nas)
            nas.ip, nas.server_name = "nas.example.test", "nas.90000123.abcd.0"
            nas.ctx = COMMON.tls_context(str(self.pki.cert_dir / "ca_chain.pem"),
                                         str(self.pki.cert_dir / "90000123_abcd_cert.pem"),
                                         str(self.pki.cert_dir / "90000123_abcd_private_key.pem"))
            return nas.api("filemgr/get_pool_info", {"selector": ["webDAV"]})

    def test_complete_answer_survives_a_close_without_close_notify(self):
        for answer in (self.LENGTH + self.BODY, self.CHUNKED + self.BODY + b"\r\n0\r\n\r\n"):
            for ending in (tls_fixture.clean, tls_fixture.abrupt):
                with self.subTest(answer=answer[:34], ending=ending.__name__):
                    response = self.api(answer, ending)
                    self.assertEqual(response["data"]["webDAV"]["username"], "u90000123")

    def test_close_delimited_answer_requires_clean_tls_shutdown(self):
        answer = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + self.BODY
        self.assertEqual(self.api(answer, tls_fixture.clean)["code"], 0)
        with self.assertRaisesRegex(COMMON.ApiError, "响应不完整"):
            self.api(answer, tls_fixture.abrupt)

    def test_answer_cut_off_midway_is_a_network_failure_naming_the_cause(self):
        answers = (self.LENGTH + self.BODY[:20], self.CHUNKED + self.BODY[:20],
                   b"HTTP/1.1 200 OK\r\nContent-Len")
        for ending in (tls_fixture.clean, tls_fixture.abrupt, tls_fixture.reset):
            for answer in answers:
                with self.subTest(ending=ending.__name__, answer=answer[:34]):
                    with self.assertRaises(COMMON.ApiError) as caught:
                        self.api(answer, ending)
                    self.assertIn("filemgr/get_pool_info 网络异常（响应不完整", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
