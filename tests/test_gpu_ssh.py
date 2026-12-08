"""Workers reach the team's GPU machines from inside a sandbox whose only way out is an HTTP proxy."""
import base64
import json
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from roster import gpu  # noqa: E402
from roster.agents import claude  # noqa: E402

CONNECT = Path(gpu.__file__).resolve().parent / 'ssh_connect.py'
AUTH = 'Basic ' + base64.b64encode(b'srt.user:secret').decode()


class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        while True:
            data = self.request.recv(65536)
            if not data:
                return
            self.request.sendall(data.upper())


class Proxy(socketserver.StreamRequestHandler):
    """A CONNECT proxy like the sandbox's: credentials required, only the allowed host:port let through."""
    allowed = set()

    def handle(self):
        lines = []
        while True:
            line = self.rfile.readline().decode().strip()
            if not line:
                break
            lines.append(line)
        method, target = lines[0].split()[:2]
        ok = method == 'CONNECT' and target in self.allowed and 'Proxy-Authorization: ' + AUTH in lines
        if not ok:
            self.wfile.write(b'HTTP/1.1 403 Forbidden\r\n\r\n'); return
        host, port = target.rsplit(':', 1)
        up = socket.create_connection((host, int(port)))
        self.wfile.write(b'HTTP/1.1 200 Connection established\r\n\r\n'); self.wfile.flush()
        back = threading.Thread(target=lambda: [self.request.sendall(d) for d in iter(lambda: up.recv(65536), b'')],
                                daemon=True)
        back.start()
        for d in iter(lambda: self.request.recv(65536), b''):
            up.sendall(d)
        up.shutdown(socket.SHUT_WR)
        back.join(10)


def serve(handler):
    srv = socketserver.ThreadingTCPServer(('127.0.0.1', 0), handler); srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class SshConnectTests(unittest.TestCase):
    def setUp(self):
        self.echo, self.proxy = serve(Echo), serve(Proxy)
        for s in (self.echo, self.proxy):
            self.addCleanup(s.shutdown); self.addCleanup(s.server_close)
        self.port = self.echo.server_address[1]

    def run_connect(self, env):
        return subprocess.run([sys.executable, str(CONNECT), '127.0.0.1', str(self.port)], input=b'hello gpu',
                              capture_output=True, timeout=20, env=env)

    def test_through_the_sandbox_proxy(self):
        Proxy.allowed = {'127.0.0.1:%d' % self.port}
        r = self.run_connect({'HTTPS_PROXY': 'http://srt.user:secret@127.0.0.1:%d' % self.proxy.server_address[1]})
        self.assertEqual((r.returncode, r.stdout), (0, b'HELLO GPU'), r.stderr)

    def test_a_host_the_sandbox_does_not_allow_is_named(self):
        Proxy.allowed = set()
        r = self.run_connect({'HTTPS_PROXY': 'http://srt.user:secret@127.0.0.1:%d' % self.proxy.server_address[1]})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b'not among the allowed', r.stderr)

    def test_directly_without_a_proxy(self):
        r = self.run_connect({})
        self.assertEqual((r.returncode, r.stdout), (0, b'HELLO GPU'), r.stderr)


class ConfigTests(unittest.TestCase):
    def test_ssh_config_uses_the_connector_and_the_sandbox_allows_any_host(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(gpu, 'DIR', Path(d)):
            gpu.save('lab', {'gpu1': {'host': '203.0.113.10', 'user': 'root', 'port': 2222}})
            cfg = gpu.config('lab').read_text()
            self.assertIn('ProxyCommand /usr/bin/env python3 %s %%h %%p' % (Path(d) / 'ssh_connect.py'), cfg)
            self.assertEqual((Path(d) / 'ssh_connect.py').read_text(), CONNECT.read_text())
        settings = json.loads(claude.settings('/w', {}, [], []))
        self.assertEqual(settings['sandbox']['network']['allowedDomains'], ['*'])   # the proxy lets the GPU host through


if __name__ == '__main__':
    unittest.main()
