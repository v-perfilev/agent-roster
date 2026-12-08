#!/usr/bin/env python3
"""ssh ProxyCommand for a team's GPU machines (stdlib only): `ssh_connect.py HOST PORT`.

A worker's sandbox may have no network of its own, only an HTTP proxy that lets through the hosts it allows (Claude
Code's sandbox: HTTPS_PROXY inside it). There this connects through that proxy with CONNECT; anywhere else directly.
The harness copies this file next to the team's ssh_config, where workers can read it.
"""
import base64
import os
import select
import socket
import sys
from urllib.parse import unquote, urlsplit


def open_tunnel(host, port, proxy):
    u = urlsplit(proxy)
    s = socket.create_connection((u.hostname, u.port or 80), 15)
    target = '[%s]:%d' % (host, port) if ':' in host else '%s:%d' % (host, port)
    auth = ''
    if u.username:
        token = base64.b64encode(('%s:%s' % (unquote(u.username), unquote(u.password or ''))).encode()).decode()
        auth = 'Proxy-Authorization: Basic %s\r\n' % token
    s.sendall(('CONNECT %s HTTP/1.1\r\nHost: %s\r\n%s\r\n' % (target, target, auth)).encode())
    head = b''
    while b'\r\n\r\n' not in head:
        chunk = s.recv(4096)
        if not chunk or len(head) > 65536:
            sys.exit('ssh_connect: the proxy closed the connection to %s' % target)
        head += chunk
    head, rest = head.split(b'\r\n\r\n', 1)
    status = head.split(b'\r\n', 1)[0].decode('latin-1')
    if status.split()[1:2] != ['200']:
        sys.exit('ssh_connect: the sandbox proxy refused %s (%s): the host is not among the allowed ones'
                 % (target, status))
    return s, rest


def pump(s, rest):
    out = sys.stdout.fileno()
    if rest:
        os.write(out, rest)
    open_in = True
    while True:
        ready, _, _ = select.select([s, 0] if open_in else [s], [], [])
        if 0 in ready:
            data = os.read(0, 65536)
            if data:
                s.sendall(data)
            else:
                open_in = False
                s.shutdown(socket.SHUT_WR)
        if s in ready:
            data = s.recv(65536)
            if not data:
                return
            view = memoryview(data)
            while view:
                view = view[os.write(out, view):]


def main():
    host, port = sys.argv[1], int(sys.argv[2])
    proxy = os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy') or ''
    if proxy.startswith('http://'):
        s, rest = open_tunnel(host, port, proxy)
    else:
        s, rest = socket.create_connection((host, port), 15), b''
    try:
        pump(s, rest)
    except (BrokenPipeError, ConnectionResetError):
        pass


if __name__ == '__main__':
    main()
