#!/usr/bin/env python3
"""Minimal LAN HTTP proxy for sharing this Mac's network with an iPhone.

Supports plain HTTP requests and HTTPS via CONNECT. Optionally chains to an
upstream HTTP proxy, e.g. --upstream http://127.0.0.1:7890.
"""

import argparse
import ipaddress
import select
import socket
import socketserver
import subprocess
import sys
import urllib.parse

BUFSIZE = 65536
HOP_HEADERS = {b"proxy-connection", b"proxy-authorization"}


def split_target(url):
    """Parse an absolute URL into (host, port, path)."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "http":
        raise ValueError("unsupported scheme: %s" % parts.scheme)
    host = parts.hostname
    if not host:
        raise ValueError("missing host")
    port = parts.port or 80
    path = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
    return host, port, path


def parse_hostport(value, default_port):
    """Parse 'host:port' (IPv6 in brackets) into (host, port)."""
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    elif value.count(":") == 1:
        host, _, port = value.partition(":")
    else:
        host, port = value, ""
    return host, int(port) if port else default_port


def read_head(fh, limit=32768):
    """Read request/response head up to the blank line."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = fh.read(1)
        if not chunk:
            break
        data += chunk
        if len(data) > limit:
            raise ValueError("header too large")
    return data


class ProxyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, handler, upstream=None, allow_any=False, verbose=False):
        self.upstream = upstream
        self.allow_any = allow_any
        self.verbose = verbose
        super().__init__(addr, handler)

    def verify_request(self, request, client_address):
        host = client_address[0]
        if self.allow_any:
            return True
        try:
            return ipaddress.ip_address(host.split("%")[0]).is_private
        except ValueError:
            return False

    def log(self, message):
        if self.verbose:
            print(message, flush=True)


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        server = self.server
        try:
            head = read_head(self.rfile)
            if not head:
                return
            lines = head.split(b"\r\n")
            method, target, version = lines[0].split(b" ", 2)
            method = method.decode("ascii")
            target = target.decode("latin-1")
            headers = [line for line in lines[1:] if line]

            server.log("%s %s" % (self.client_address[0], target))

            if method.upper() == "CONNECT":
                host, port = parse_hostport(target, 443)
                self.tunnel(host, port, version)
                return

            host, port, path = split_target(target)
            self.forward(method, host, port, path, version, headers)
        except (ValueError, OSError) as exc:
            server.log("error: %s" % exc)
            self.reply(400, "Bad Request")

    def reply(self, code, text):
        try:
            self.wfile.write(
                ("HTTP/1.1 %d %s\r\nContent-Length: 0\r\n\r\n" % (code, text)).encode()
            )
            self.wfile.flush()
        except OSError:
            pass

    def connect(self, host, port):
        """Open a direct connection, or a CONNECT tunnel via the upstream proxy."""
        if not self.server.upstream:
            sock = socket.create_connection((host, port), timeout=30)
            sock.settimeout(None)
            return sock

        up_host, up_port = self.server.upstream
        sock = socket.create_connection((up_host, up_port), timeout=30)
        sock.settimeout(30)
        sock.sendall(
            (
                "CONNECT %s:%d HTTP/1.1\r\nHost: %s:%d\r\n\r\n"
                % (host, port, host, port)
            ).encode("latin-1")
        )
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(1)
            if not chunk:
                raise OSError("upstream closed the connection")
            resp += chunk
        status_line = resp.split(b"\r\n", 1)[0]
        if b" 200 " not in status_line + b" ":
            raise OSError("upstream refused: %s" % status_line.decode("latin-1"))
        sock.settimeout(None)
        return sock

    def tunnel(self, host, port, version):
        try:
            upstream = self.connect(host, port)
        except OSError as exc:
            self.server.log("connect %s:%d failed: %s" % (host, port, exc))
            self.reply(502, "Bad Gateway")
            return

        self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        self.wfile.flush()
        self.relay(upstream, self.connection)

    def forward(self, method, host, port, path, version, headers):
        lines = [b"%s %s %s" % (method.encode(), path.encode("latin-1"), version)]
        for line in headers:
            name = line.split(b":", 1)[0].strip().lower()
            if name in HOP_HEADERS:
                continue
            lines.append(line)
        body = b"\r\n".join(lines) + b"\r\n\r\n"

        try:
            upstream = self.connect(host, port)
        except OSError as exc:
            self.server.log("connect %s:%d failed: %s" % (host, port, exc))
            self.reply(502, "Bad Gateway")
            return

        try:
            upstream.sendall(body)
            self.relay(upstream, self.connection)
        finally:
            upstream.close()

    def relay(self, sock, client):
        peers = {sock: client, client: sock}
        try:
            while True:
                readable, _, _ = select.select(list(peers), [], [], 300)
                if not readable:
                    break
                for src in readable:
                    data = src.recv(BUFSIZE)
                    if not data:
                        return
                    peers[src].sendall(data)
        except OSError:
            pass
        finally:
            sock.close()


def lan_ip():
    """Primary non-tunnel IPv4 address, following the default route."""
    try:
        route = subprocess.check_output(
            ["route", "-n", "get", "default"], stderr=subprocess.DEVNULL
        ).decode()
        iface = next(
            line.split(":", 1)[1].strip()
            for line in route.splitlines()
            if line.strip().startswith("interface:")
        )
        ip = subprocess.check_output(
            ["ipconfig", "getifaddr", iface], stderr=subprocess.DEVNULL
        ).decode().strip()
        if ip:
            return ip
    except (OSError, subprocess.SubprocessError, StopIteration):
        pass

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.168.255.255", 1))
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def main():
    parser = argparse.ArgumentParser(description="LAN HTTP proxy for iPhone")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8888)
    parser.add_argument("--upstream", help="upstream HTTP proxy, e.g. http://127.0.0.1:7890")
    parser.add_argument("--allow-any", action="store_true", help="accept non-private clients")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    upstream = None
    if args.upstream:
        parts = urllib.parse.urlsplit(args.upstream)
        if not parts.hostname:
            parser.error("invalid --upstream: %s" % args.upstream)
        upstream = (parts.hostname, parts.port or 80)

    server = ProxyServer(
        (args.host, args.port),
        Handler,
        upstream=upstream,
        allow_any=args.allow_any,
        verbose=not args.quiet,
    )

    ip = args.host if args.host != "0.0.0.0" else lan_ip()
    print("proxy listening on %s:%d" % (args.host, args.port), flush=True)
    if not args.quiet:
        print("iPhone Wi-Fi proxy: %s : %d" % (ip, args.port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    sys.exit(main())
