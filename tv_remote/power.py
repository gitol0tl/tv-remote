"""Turning the TV on. A TV in standby cannot run anything, so this needs an outside helper:
Wake-on-LAN, an HTTP webhook (e.g. Home Assistant driving an IR blaster) or a local command."""
import logging
import os
import re
import shlex
import socket
import string
import http.client
import subprocess
import urllib.error
import urllib.request

log = logging.getLogger(__name__)


class PowerOnError(Exception):
    pass


def expand(value, env=None):
    """Replace ${VAR} with environment values, so secrets can come from env vars (e.g. a Kubernetes Secret)."""
    return string.Template(value).safe_substitute(os.environ if env is None else env)


def magic_packet(mac):
    digits = re.sub(r'[^0-9a-fA-F]', '', mac)
    if len(digits) != 12:
        raise ValueError('invalid MAC address: %r' % mac)
    return b'\xff' * 6 + bytes.fromhex(digits) * 16


class WakeOnLan:
    def __init__(self, mac, broadcast='255.255.255.255', port=9):
        self.packet = magic_packet(mac)
        self.broadcast, self.port = broadcast, port

    def __call__(self):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                for _ in range(3):
                    s.sendto(self.packet, (self.broadcast, self.port))
        except OSError as e:
            raise PowerOnError('Wake-on-LAN failed: %s' % e) from e
        log.info('sent Wake-on-LAN packet to %s:%d', self.broadcast, self.port)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never forward headers (tokens) to another location


_opener = urllib.request.build_opener(_NoRedirect)


class Webhook:
    def __init__(self, url, method='POST', headers=(), body=None, timeout=10):
        if not re.match(r'https?://', url):
            raise ValueError('webhook URL must start with http:// or https://')
        if headers and not url.startswith('https://'):
            raise ValueError('webhook headers (tokens) are only sent over https://')
        self.url, self.method, self.body, self.timeout = url, method.upper(), body, timeout
        self.headers = []
        for h in headers:
            name, sep, value = h.partition(':')
            if not sep or not name.strip():
                raise ValueError('header must look like "Name: value": %r' % h)
            self.headers.append((name.strip(), value.strip()))

    def request(self, env=None):
        data = expand(self.body, env).encode() if self.body is not None else None
        req = urllib.request.Request(expand(self.url, env), data=data, method=self.method)
        for name, value in self.headers:
            req.add_header(name, expand(value, env).strip())  # secrets from files often end with a newline
        if data is not None and not req.has_header('Content-type'):
            req.add_header('Content-Type', 'application/json')
        return req

    def __call__(self):
        # Error messages must not contain header values (they may hold tokens).
        try:
            with _opener.open(self.request(), timeout=self.timeout) as r:
                log.info('power-on webhook answered %s', r.status)
        except urllib.error.HTTPError as e:
            raise PowerOnError('webhook answered HTTP %s' % e.code) from None
        except urllib.error.URLError as e:
            raise PowerOnError('webhook failed: %s' % type(e.reason).__name__) from None
        except (ValueError, http.client.HTTPException, OSError) as e:
            raise PowerOnError('webhook failed: %s' % type(e).__name__) from None


class Command:
    def __init__(self, command, timeout=15):
        self.argv = shlex.split(command)
        if not self.argv:
            raise ValueError('empty power-on command')
        self.timeout = timeout

    def __call__(self):
        try:
            r = subprocess.run(self.argv, timeout=self.timeout, capture_output=True, text=True)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise PowerOnError('command failed: %s' % e) from e
        if r.returncode:
            raise PowerOnError('command exited with %d: %s' % (r.returncode, r.stderr.strip()[:200]))


def from_args(a):
    """Build the power-on helper from parsed CLI arguments (None if not configured)."""
    kind = a.power_on
    if not kind or kind == 'none':
        return None
    if kind == 'wol':
        if not a.tv_mac:
            raise SystemExit('--power-on wol needs --tv-mac')
        return WakeOnLan(a.tv_mac, a.wol_broadcast, a.wol_port)
    if kind == 'webhook':
        if not a.webhook_url:
            raise SystemExit('--power-on webhook needs --webhook-url')
        return Webhook(a.webhook_url, a.webhook_method, a.webhook_header or (), a.webhook_body)
    if kind == 'command':
        if not a.power_on_command:
            raise SystemExit('--power-on command needs --power-on-command')
        return Command(a.power_on_command)
    raise SystemExit('unknown --power-on: %s' % kind)
