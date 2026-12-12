"""TLS fixture for the tools that talk to the NAS with the desktop app's client certificate.

XiaomiStylePki is a throwaway PKI whose CA has Xiaomi's defect (basicConstraints CA:TRUE without the
critical flag), plus a loopback mTLS server. `openssl` generates the certificates; tests skip without it.
"""
import contextlib
import re
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

OPENSSL = shutil.which("openssl")
CREATE_DEFAULT_CONTEXT = ssl.create_default_context


def python_313_context(*args, **kwargs):
    """ssl.create_default_context() as Python 3.13+ builds it, so that default can be exercised on any interpreter."""
    context = CREATE_DEFAULT_CONTEXT(*args, **kwargs)
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    return context


def read_request(tls):
    """Read one HTTP/1.1 request, body included."""
    data = b""
    while b"\r\n\r\n" not in data:
        data += tls.recv(65536)
    head, _, body = data.partition(b"\r\n\r\n")
    length = re.search(br"(?im)^content-length:\s*(\d+)", head)
    remaining = int(length.group(1)) - len(body) if length else 0
    while remaining > 0:
        chunk = tls.recv(65536)
        if not chunk:
            break
        remaining -= len(chunk)
    return data


def clean(tls):
    """TLS close_notify, then EOF: how a well-behaved server ends a response."""
    try:
        tls.unwrap()
    except OSError:
        pass                      # the client closes without answering our close_notify


def abrupt(tls):
    """Close without close_notify: the client sees UNEXPECTED_EOF_WHILE_READING, not a clean EOF."""
    pass                          # the with-block around the responder closes the socket


def reset(tls):
    """Abort with a TCP reset: the client sees ConnectionResetError."""
    tls.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))


def answering(answer, ending):
    """A responder for XiaomiStylePki.serving(): read one request, send `answer`, end with `ending`."""
    def respond(tls):
        read_request(tls)
        tls.sendall(answer)
        ending(tls)
    return respond


class XiaomiStylePki:
    """Certificates under a CA that has Xiaomi's defect; cert_dir is laid out like the app's minasCert directory."""

    CLIENT_CN = "nas.90000123.abcd.2"        # the app issues nas.<uid>.<did>.<role>

    def __init__(self):
        self.temp = tempfile.TemporaryDirectory(prefix="minas-tls-")
        self.cert_dir = Path(self.temp.name)
        self.peer_dir = self.cert_dir / "peer"     # the server's identity, outside the *_cert.pem listing
        self.peer_dir.mkdir()
        # The OpenSSL default would mark basicConstraints critical; Xiaomi's CA leaves it non-critical.
        self.openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=Test Root",
                     "-keyout", "ca.key", "-out", "ca_chain.pem", "-addext", "basicConstraints=CA:TRUE")
        self.issue(self.cert_dir, "90000123_abcd", self.CLIENT_CN, "clientAuth")

    def cleanup(self):
        self.temp.cleanup()

    def openssl(self, *args, cwd=None):
        subprocess.run(["openssl", *args], cwd=cwd or self.cert_dir, check=True, capture_output=True, timeout=15)

    def issue(self, directory, name, cn, usage):
        """Have the CA sign an end-entity certificate <name>_cert.pem with key <name>_private_key.pem."""
        self.openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + cn,
                     "-keyout", name + "_private_key.pem", "-out", name + ".csr", cwd=directory)
        (directory / (name + ".ext")).write_text("extendedKeyUsage=" + usage + "\nsubjectAltName=DNS:" + cn + "\n")
        self.openssl("x509", "-req", "-in", name + ".csr", "-CA", str(self.cert_dir / "ca_chain.pem"),
                     "-CAkey", str(self.cert_dir / "ca.key"), "-CAcreateserial", "-days", "1",
                     "-extfile", name + ".ext", "-out", name + "_cert.pem", cwd=directory)

    @contextlib.contextmanager
    def serving(self, role, responder=None):
        """Serve mTLS on the loopback interface as nas.<uid>.<did>.<role>. Inside the block
        socket.create_connection() reaches that server instead of the real port 443, and
        ssl.create_default_context() behaves as it does on Python 3.13+. `responder(tls)` answers
        each connection; without it only the handshake is served."""
        self.issue(self.peer_dir, "peer", self.CLIENT_CN.rsplit(".", 1)[0] + "." + role, "serverAuth")
        address, stop = self.listen(responder)
        connect = socket.create_connection
        try:
            with patch.object(ssl, "create_default_context", python_313_context), \
                    patch.object(socket, "create_connection",
                                 side_effect=lambda *_args, **_kwargs: connect(address, timeout=3)):
                yield address
        finally:
            stop()

    def listen(self, responder=None):
        """A loopback server that requires a client certificate. Returns (address, stop)."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(self.peer_dir / "peer_cert.pem"), str(self.peer_dir / "peer_private_key.pem"))
        context.load_verify_locations(cafile=str(self.cert_dir / "ca_chain.pem"))
        context.verify_mode = ssl.CERT_REQUIRED
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(.1)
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
                    with context.wrap_socket(raw, server_side=True) as tls:
                        if responder:
                            responder(tls)
                except (ssl.SSLError, OSError):
                    raw.close()

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()

        def close():
            stop.set()
            listener.close()
            worker.join(3)

        return listener.getsockname(), close
