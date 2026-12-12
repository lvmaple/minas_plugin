#!/usr/bin/env python3
"""
minas_tool_common.py — xiaomi-nas-root-tool 1.0.10.499 的传输层与 root payload

被同目录的 xiaomi-nas-root.py 使用（两个文件需放在同一目录）。本文件提供:
    Nas            客户端证书定位后的 mTLS 会话（LuCI API / WebDAV / 插件入口）
    root_payload   以 root 身份执行的 payload（socat root shell + SSH 公钥，幂等）
    ssh_key_path   本机 SSH 密钥（~/.ssh/id_ed25519_minas，不存在则生成）
    verify_shell   连接 socat root shell 端口确认通道可用

单独运行没有效果。
"""
import base64
import html
import json
import os
import re
import shlex
import socket
import ssl
import subprocess
import sys
import time
import urllib.parse

SHELL_PORT = 2323

CERT_SEARCH = [
    os.path.expandvars(r"%LOCALAPPDATA%\minasCert") if os.name == "nt" else None,
    os.path.expanduser("~/AppData/Local/minasCert"),
    "/Applications/小米智能存储.app/Contents/Resources/extraResources/cert",
]

STEP = [0]

# WebDAV 按状态码判断: PUT/DELETE/MOVE 成功是 2xx, PROPFIND 成功是 207, 资源不存在是 404
DAV_OK = (200, 201, 204)
DAV_FOUND = (200, 207)


class ToolError(RuntimeError):
    """可预期的失败: main 以失败码退出并打印原因, 不输出堆栈。"""


class ApiError(ToolError):
    """LuCI 接口调用失败（网络、HTTP 状态或响应格式）。"""


def log(kind, msg):
    colors = {"ok": "\033[32m", "warn": "\033[33m", "fail": "\033[31m", "info": ""}
    reset = "\033[0m"
    if kind == "step":
        STEP[0] += 1
        print("\n\033[1m[%02d] %s\033[0m" % (STEP[0], msg))
        return
    color = colors.get(kind, "")
    print("     %s%s: %s%s" % (color, kind.upper(), msg, reset))


def die(msg):
    log("fail", msg)
    sys.exit(1)


def find_cert_dir(explicit):
    if explicit:
        return explicit if os.path.isdir(explicit) else None
    for d in CERT_SEARCH:
        if d and os.path.isdir(d):
            if [f for f in os.listdir(d) if f.endswith("_cert.pem")]:
                return d
    # Windows 上再做一次宽泛查找
    for base in (os.path.expandvars(r"%LOCALAPPDATA%"), os.path.expandvars(r"%APPDATA%")):
        if not base or "%" in base or not os.path.isdir(base):
            continue
        cand = os.path.join(base, "minasCert")
        if os.path.isdir(cand):
            return cand
    return None


def dechunk(body):
    """剥离 HTTP/1.1 chunked 编码（长度行是字节数, 必须在字节层处理）。"""
    out = bytearray()
    pos = 0
    while True:
        end = body.find(b"\r\n", pos)
        if end < 0:
            break
        try:
            size = int(body[pos:end].split(b";", 1)[0].strip(), 16)
        except ValueError:
            break
        if size == 0:
            break
        start = end + 2
        out += body[start:start + size]
        pos = start + size + 2
    return bytes(out)


def _looks_chunked(body):
    return bool(re.match(rb"[0-9a-fA-F]{1,8}\r\n", body)) and body.rstrip().endswith(b"0\r\n\r\n")


def split_response(raw):
    """原始 HTTP/1.1 响应 → (状态码, 头块, 正文)，正文已解除 chunked。"""
    sep = raw.find(b"\r\n\r\n")
    if sep < 0:
        raise OSError("HTTP 响应不完整")
    head, body = raw[:sep], raw[sep + 4:]
    try:
        code = int(head.split(b"\r\n", 1)[0].split(b" ", 2)[1])
    except (IndexError, ValueError):
        raise OSError("HTTP 状态行无法解析: %r" % head[:60])
    if re.search(br"(?im)^transfer-encoding:\s*chunked", head) or _looks_chunked(body):
        body = dechunk(body)
    return code, head, body


def _incomplete(raw, *, eof):
    """有明确长度或分块时检查完整边界，否则必须收到 EOF，超时和读取错误不能视为结束。"""
    head, sep, body = raw.partition(b"\r\n\r\n")
    if not sep:
        return True
    fields = head.split(b"\r\n", 1)[0].split(b" ", 2)      # HTTP/1.1 204 No Content
    if len(fields) >= 2 and fields[1] in (b"204", b"304"):  # 没有正文的成功状态
        return False
    length = re.search(br"(?im)^content-length:\s*(\d+)\s*$", head)
    if length:
        return len(body) < int(length.group(1))
    if re.search(br"(?im)^transfer-encoding:\s*chunked", head):
        pos = 0
        while True:
            end = body.find(b"\r\n", pos)
            if end < 0:
                return True
            try:
                size = int(body[pos:end].split(b";", 1)[0].strip(), 16)
            except ValueError:
                return True
            if size == 0:
                # 零块之后还可能有 trailer，最后的空行才是消息结束位置。
                return body.find(b"\r\n\r\n", end) < 0
            data_end = end + 2 + size
            if size < 0 or body[data_end:data_end + 2] != b"\r\n":
                return True
            pos = data_end + 2
    return not eof


def _read_response(sock, timeout):
    """读到对端关闭连接为止。收到的响应若按自身分帧确定没收全, 以 OSError 报出读取是
    怎么结束的, 不把半截响应当作完整结果返回。"""
    chunks = []
    idle = 0
    ended = None
    eof = False
    sock.settimeout(timeout)
    while True:
        try:
            data = sock.recv(65536)
        except socket.timeout:
            # Connection: close 语义下服务器发完才关连接; 超时多为网络慢, 空转三次才放弃
            idle += 1
            if idle < 3:
                continue
            ended = "连续 %d 次等待超时" % idle
        except OSError as exc:
            ended = "%s: %s" % (type(exc).__name__, exc)
        else:
            if data:
                idle = 0
                chunks.append(data)
                continue
            eof = True
            ended = "对端关闭了连接"
        break
    raw = b"".join(chunks)
    if _incomplete(raw, eof=eof):
        raise OSError("响应不完整, %s" % ended)
    return raw


def dav_path(*parts):
    """拼 WebDAV/插件入口路径: 每一段单独 URL 编码, 分隔用的 '/' 保持原样。"""
    return "/" + "/".join(urllib.parse.quote(part, safe="") for part in parts if part)


def propfind_entries(body):
    """PROPFIND 207 正文里的全部 href（已做 URL 与 HTML 实体解码）。"""
    return [href for href, _is_dir in propfind_items(body)]


def propfind_items(body):
    """PROPFIND 207 正文 → [(href, 是否目录)]。href 已做 URL 与 HTML 实体解码, 目录保留尾斜杠。"""
    items = []
    text = body.decode("utf-8", "replace")
    for block in re.findall(r"<[A-Za-z]*:?response(?:\s[^>]*)?>(.*?)</[A-Za-z]*:?response>", text, re.S):
        match = re.search(r"<[A-Za-z]*:?href>(.*?)</[A-Za-z]*:?href>", block, re.S)
        if match:
            href = html.unescape(urllib.parse.unquote(match.group(1).strip()))
            items.append((href, href.endswith("/") or
                          bool(re.search(r"<[A-Za-z]*:?collection\s*/?>", block))))
    return items


def list_dir(nas, url):
    """WebDAV 列目录 (PROPFIND Depth 1): 返回 url 下一层的 [(名称, 是否目录)], 不含 url 自身。"""
    code, body = nas.dav("PROPFIND", url.rstrip("/") + "/", extra={"Depth": "1"})
    if code not in DAV_FOUND:
        raise ToolError("WebDAV 读取目录 %s/ 失败 (HTTP %d)" % (url, code))
    prefix = url.rstrip("/") + "/"
    return [(href[len(prefix):].rstrip("/"), is_dir)
            for href, is_dir in propfind_items(body) if href.rstrip("/") != prefix[:-1]
            and href.startswith(prefix)]


def foreign_entries(body, allowed):
    """PROPFIND 列出的条目里不在 allowed（已解码路径集合）中的那些, 用来保护用户自己的目录。"""
    keep = {item.rstrip("/") for item in allowed}
    return sorted(href.rstrip("/") for href, _is_dir in propfind_items(body)
                  if href.rstrip("/") not in keep)


def tls_context(ca, cert, key):
    """mTLS 用的 SSLContext: 信任 ca 里的 CA 链, 加载客户端证书与私钥。

    Python 3.13 起 create_default_context 默认带 VERIFY_X509_STRICT, 而小米 CA 不满足其中的
    RFC 5280 一致性要求（basicConstraints 没标 critical）, 每次握手都会失败。这里只关掉这一层
    检查: CA 链签名、有效期与主机名校验保持默认强度。
    """
    ctx = ssl.create_default_context(cafile=ca)
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    ctx.load_cert_chain(cert, key)
    return ctx


class Nas:
    """一次 mTLS 会话。uid 取自客户端证书 CN（nas.<uid>.<did>.<角色>）。"""

    def __init__(self, ip, cert_dir):
        self.ip = ip
        self.cert_dir = cert_dir
        pems = sorted(f for f in os.listdir(cert_dir) if f.endswith("_cert.pem"))
        if not pems:
            raise ToolError("证书目录里没有 *_cert.pem: %s" % cert_dir)
        base = pems[0][:-len("_cert.pem")]
        self.ca = os.path.join(cert_dir, "ca_chain.pem")
        cert = os.path.join(cert_dir, pems[0])
        key = os.path.join(cert_dir, base + "_private_key.pem")
        der = base64.b64decode(b"".join(open(cert, "rb").read().splitlines()[1:-1]))
        match = re.search(rb"nas\.[0-9]+\.[0-9a-f]+", der)
        if not match:
            raise ToolError("无法从证书解析 CN 前缀")
        prefix = match.group(0).decode()
        # 服务器 SNI：nas.<uid>.<did>.<角色>。角色段不在客户端证书里，逐候选做完整校验
        # （含主机名）后取可用值，不关闭主机名校验。
        self.ctx = tls_context(self.ca, cert, key)
        self.server_name = None
        last_error = None
        for role in ("0", "00", "1", "2", "20"):
            candidate = "%s.%s" % (prefix, role)
            raw = None
            try:
                raw = socket.create_connection((ip, 443), timeout=8)
                with self.ctx.wrap_socket(raw, server_hostname=candidate):
                    pass
                self.server_name = candidate
                break
            except Exception as exc:
                last_error = exc
                if raw is not None:
                    try:
                        raw.close()
                    except OSError:
                        pass
        if not self.server_name:
            raise ToolError("没有可用的服务器 CN（已试 .0/.00/.1/.2/.20 后缀；最后一次失败: %s）" % last_error)
        self.uid = prefix.split(".")[1]
        self._webdav_auth = None
        self.webdav_user = None

    def request(self, port, method, path, headers=None, body=None, timeout=15):
        """发一个 HTTP/1.1 请求，返回 (状态码, 正文)。连接层异常以 OSError 抛出。"""
        raw = socket.create_connection((self.ip, port), timeout=timeout)
        try:
            # 让读取层区分 TLS 异常断开与正常 EOF，避免接受不确定长度的残缺响应。
            sock = self.ctx.wrap_socket(raw, server_hostname=self.server_name, suppress_ragged_eofs=False)
        except Exception:
            raw.close()
            raise
        try:
            fields = {"Host": "n", "Connection": "close"}
            fields.update(headers or {})
            if body is not None and "Content-Length" not in fields:
                fields["Content-Length"] = str(len(body))
            head = "%s %s HTTP/1.1\r\n" % (method, path)
            head += "".join("%s: %s\r\n" % item for item in fields.items()) + "\r\n"
            sock.sendall(head.encode())
            if body is not None:
                sock.sendall(body)
            code, _head, payload = split_response(_read_response(sock, timeout))
            return code, payload
        finally:
            sock.close()

    def api(self, path, payload=None, timeout=15):
        """POST JSON 到 /cgi-bin/luci/<path>（payload 为 None 时 POST 空对象），返回解析后的 dict。"""
        headers = {"Content-Type": "application/json"}
        body = json.dumps({} if payload is None else payload).encode()
        try:
            code, data = self.request(443, "POST", "/cgi-bin/luci/" + path, headers, body, timeout)
        except OSError as exc:
            raise ApiError("%s 网络异常（%s）" % (path, exc)) from exc
        if code != 200:
            raise ApiError("%s HTTP %d" % (path, code))
        try:
            parsed = json.loads(data.decode("utf-8", "replace"))
        except ValueError:
            raise ApiError("%s 返回的不是 JSON" % path)
        if not isinstance(parsed, dict):
            raise ApiError("%s 返回格式异常" % path)
        return parsed

    def webdav_auth(self):
        """经 mTLS 调 get_pool_info 现场获取 WebDAV 凭据: 只在内存里保存, 不落盘不显示。"""
        if self._webdav_auth is None:
            response = self.api("filemgr/get_pool_info", {"selector": ["webDAV"]})
            webdav = (response.get("data") or {}).get("webDAV") or {}
            if not webdav.get("username") or not webdav.get("password"):
                raise ApiError("get_pool_info 没有返回 WebDAV 凭据 (code=%s)" % response.get("code"))
            self._webdav_auth = "Basic " + base64.b64encode(
                ("%s:%s" % (webdav["username"], webdav["password"])).encode()).decode()
            self.webdav_user = webdav["username"]
        return self._webdav_auth

    def dav(self, method, path, body=None, extra=None, timeout=20):
        """WebDAV 请求（端口 5000, TLS + Basic 账号密码; 服务器不校验客户端证书），返回 (状态码, 正文)。"""
        headers = {"Authorization": self.webdav_auth()}
        headers.update(extra or {})
        return self.request(5000, method, path, headers, body, timeout)


def ssh_key_path():
    p = os.path.expanduser("~/.ssh/id_ed25519_minas")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if not os.path.exists(p):
        try:
            r = subprocess.run(["ssh-keygen", "-t", "ed25519", "-f", p, "-N", "", "-C", "minas-root"],
                               capture_output=True)
        except FileNotFoundError:
            die("ssh-keygen 不可用：请安装/启用 OpenSSH 客户端后重跑"
                "（或手动生成 ed25519 密钥对 %s 与 %s.pub）" % (p, p))
        if r.returncode != 0:
            die("ssh-keygen failed: %s" % r.stderr.decode(errors="replace"))
        log("ok", "generated new key %s" % p)
    return p


def root_payload(pubkey, shell_port, done_path, tag):
    """以 root 身份执行的 payload（POSIX sh）。

    产物与 1.0.9.462 工具一致: socat root shell + root 的 SSH 公钥认证 + dropbear.socket,
    都是本机会话性质——不做挂载钩子、不做开机自启。幂等: socat 已在监听、公钥已在位时为空操作。
    最后把一行完成标记写到 done_path, 供电脑一侧在没有 root 的情况下确认执行成功。
    """
    fields = pubkey.split()
    if ("\n" in pubkey or "\r" in pubkey or len(fields) < 2
            or not re.fullmatch(r"[A-Za-z0-9+/=]+", fields[1]) or "'" in pubkey):
        raise ValueError("invalid public key")
    key_id = " ".join(fields[:2])  # 类型 + 密钥正文（不含注释）: 判断公钥是否已在位
    quoted = shlex.quote(pubkey)
    return "\n".join([
        "#!/bin/sh",
        "# xiaomi-nas-root-tool 1.0.10.499 (%s) — session-only root payload" % tag,
        "export PATH=/usr/sbin:/usr/bin:/sbin:/bin",
        'RH="$(getent passwd root | cut -d: -f6)"',
        '[ -n "$RH" ] || RH=/root',
        "# 出厂 root 的 home 是只读根文件系统上的 /root, 放不下 ~/.ssh/authorized_keys;",
        "# 仅当它不可写时才把 home 改到 /home/rootx, shell 字段不动。",
        'if ! (mkdir -p "$RH/.ssh" && touch "$RH/.ssh/.rwtest") 2>/dev/null; then',
        "    RH=/home/rootx",
        '    mkdir -p "$RH" && chmod 700 "$RH"',
        r'    sed -i -E "s#^(root:[^:]*:0:0:[^:]*:)[^:]*:#\1$RH:#" /etc/passwd',
        "fi",
        'rm -f "$RH/.ssh/.rwtest"',
        'mkdir -p "$RH/.ssh" /etc/dropbear',
        "grep -qF -- %s \"$RH/.ssh/authorized_keys\" 2>/dev/null || echo %s >> \"$RH/.ssh/authorized_keys\""
        % (shlex.quote(key_id), quoted),
        "grep -qF -- %s /etc/dropbear/authorized_keys 2>/dev/null || echo %s >> /etc/dropbear/authorized_keys"
        % (shlex.quote(key_id), quoted),
        'chmod 700 "$RH/.ssh" /etc/dropbear',
        'chmod 600 "$RH/.ssh/authorized_keys" /etc/dropbear/authorized_keys',
        "timeout 20 systemctl start dropbear.socket 2>/dev/null",
        'pgrep -f "TCP-LISTEN:%d" >/dev/null || nohup socat TCP-LISTEN:%d,reuseaddr,fork '
        'EXEC:"/bin/bash -li",pty,stderr,setsid,sigint,sane >/dev/null 2>&1 </dev/null &'
        % (shell_port, shell_port),
        'logger -t minas-root "%s: root shell enabled (home=$RH)"' % tag,
        'echo "ok uid=$(id -u) home=$RH" > %s' % shlex.quote(done_path),
    ])


def verify_shell(ip, port, timeout=6):
    """连接 socat root shell 端口。返回 (端口是否可连, 是否读到 root 提示符)。"""
    try:
        sock = socket.create_connection((ip, port), timeout=timeout)
    except OSError:
        return False, False
    try:
        sock.settimeout(timeout)
        sock.sendall(b"\n")
        text = ""
        deadline = time.time() + timeout
        while time.time() < deadline and "root@" not in text:
            try:
                data = sock.recv(4096)
            except (socket.timeout, OSError):
                break
            if not data:
                break
            text += data.decode("utf-8", "replace")
        return True, "root@" in text
    finally:
        sock.close()


def report_shell(ip, port, key_path, prompt_seen):
    log("ok" if prompt_seen else "warn",
        "root shell %d: %s" % (port, "OPEN, root 提示符已确认" if prompt_seen else "端口已开, 未读到提示符"))
    print()
    print("\033[1m✅ root 获取完成\033[0m")
    print("   root shell:  nc %s %d   (或 wsl: wsl bash -c 'nc %s %d')" % (ip, port, ip, port))
    print("   SSH:        ssh -i %s root@%s   (公钥已注入; 本固件 dropbear 有 exec bug——认证可用但远程命令无输出)"
          % (key_path, ip))
    print("   会话性质:   未做重启持久化——socat shell 与 dropbear.socket 重启后消失, 需要时重新运行;")
    print("               SSH 公钥有意保留 (~/.ssh/authorized_keys 与 /etc/dropbear/authorized_keys);")
    print("               出厂设备上 root 的 home 同时被改到 /home/rootx (原值 /root 只读, 放不了公钥)。")
    print("               如需彻底移除: 删除这两处公钥行并把 passwd 中 root 的 home 改回 /root。")
