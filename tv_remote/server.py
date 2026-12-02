"""HTTP server: web UI and REST API in front of the TV link."""
import hmac
import http.server
import json
import logging
import os
import re
import socket
import socketserver
import threading
import urllib.parse
from importlib import resources

from .power import PowerOnError
from .tv import NotConnected

log = logging.getLogger(__name__)

KEYS = {
    'power': 116, 'home': 773, 'back': 412, 'settings': 139, 'quickmenu': 793, 'inputs': 1023,
    'up': 103, 'down': 108, 'left': 105, 'right': 106, 'ok': 28, 'enter': 28,
    'volumeup': 115, 'volumedown': 114, 'mute': 113,
    'play': 207, 'pause': 119, 'stop': 128,
}
APP_ID = re.compile(r'[\w.\-]{1,128}')
EVENT_LINE = re.compile(r'(m -?\d{1,5} -?\d{1,5}|c|w -?\d{1,3}|b \d{1,4} [012]|t \d{1,4}|r|P \d{1,4} \d{1,4} [01])')
MAX_BODY = 65536
LOOPBACK_HOSTS = ('127.0.0.1', 'localhost', '[::1]', '::1')


class App:
    """Everything the handlers need: TV link, power-on helper, settings."""

    def __init__(self, tv, power_on=None, youtube_app='youtube.leanback.v4'):
        self.tv, self.power_on, self.youtube_app = tv, power_on, youtube_app
        self.page = resources.files(__package__).joinpath('static/index.html').read_bytes()

    def power_state(self):
        if not self.tv.connected:
            return 'unreachable'
        try:
            r = self.tv.power_state()
        except NotConnected:
            return 'unreachable'
        return (r or {}).get('state') or 'unknown'

    # webOS power states (com.webos.service.tvpower): the TV is on in all of these
    ON_STATES = ('Active', 'Screen Saver', 'Screen Off')

    def turn_on(self):
        state = self.power_state()
        if state == 'Active':
            return 'already on'
        if state == 'Screen Saver':
            self.tv.wiggle()
            return 'screen saver dismissed'
        if state == 'Screen Off':
            if not self.tv.screen_on():
                raise PowerOnError('could not turn the screen on')
            return 'screen turned on'
        if state == 'Active Standby':
            self.tv.tap(KEYS['power'])  # reachable in standby (quick start): the power key wakes it
            return 'power key sent'
        if state != 'unreachable':
            # Unknown answer: a toggling power-on helper (e.g. an IR power key) could turn the TV off.
            raise PowerOnError('TV is reachable but its power state is unknown (%s); not sending anything' % state)
        if not self.power_on:
            raise PowerOnError('TV is unreachable and no power-on method is configured (see --power-on)')
        self.power_on()
        return 'power-on requested'

    def turn_off(self):
        state = self.power_state()
        if state == 'unreachable' or state == 'Active Standby':
            return 'already off'
        if state not in self.ON_STATES:
            raise PowerOnError('power state is unknown (%s); not sending the power key' % state)
        self.tv.tap(KEYS['power'])
        return 'power key sent'


class Auth:
    """'none' (only on a Unix socket or loopback behind an authenticating proxy) or 'token' (Authorization: Bearer).

    allowed_hosts: for 'none' on TCP, the Host header must be one of these (protects against DNS rebinding)."""

    def __init__(self, mode, tokens=(), allowed_hosts=None):
        if mode not in ('none', 'token'):
            raise ValueError('auth must be none or token')
        self.mode = mode
        self.tokens = [t.encode() for t in tokens if t]
        if mode == 'token' and not self.tokens:
            raise ValueError('auth "token" needs at least one API token')
        self.allowed_hosts = None if allowed_hosts is None else {h.lower() for h in allowed_hosts}

    def host_ok(self, host):
        if self.allowed_hosts is None:
            return True
        host = (host or '').strip().lower()
        if host.startswith('['):
            name = host[:host.find(']') + 1] if ']' in host else host
        else:
            name = host.split(':', 1)[0]
        return name in self.allowed_hosts

    def check(self, headers):
        if self.mode == 'none':
            return True
        h = headers.get('Authorization', '')
        if not h.lower().startswith('bearer '):
            return False
        given = h[7:].strip().encode()
        ok = False
        for t in self.tokens:  # compare against all tokens, constant time
            ok |= hmac.compare_digest(given, t)
        return ok


def make_handler(app, auth, quiet=False):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        server_version = 'tv-remote'
        timeout = 60
        sys_version = ''

        def address_string(self):
            return self.client_address[0] if isinstance(self.client_address, tuple) and self.client_address else 'unix'

        def log_message(self, fmt, *args):
            if not quiet:
                log.info('%s %s', self.address_string(), fmt % args)

        def send(self, code, body=b'', ctype='application/json', cache=False):
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'private, max-age=3600' if cache else 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            if code >= 400:
                self.send_header('Connection', 'close')  # the request body may be unread
                self.close_connection = True
            if ctype.startswith('text/html'):
                self.send_header('X-Frame-Options', 'DENY')
                self.send_header('Content-Security-Policy',
                                 "default-src 'self'; img-src 'self' blob: data:; style-src 'unsafe-inline'; "
                                 "script-src 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)

        def error(self, code, message):
            self.send(code, {'error': message})

        def same_origin(self):
            origin = self.headers.get('Origin')
            if not origin:
                return True
            host = self.headers.get('X-Forwarded-Host') or self.headers.get('Host', '')
            return urllib.parse.urlparse(origin).netloc == host.split(',')[0].strip()

        def allowed(self):
            if not auth.host_ok(self.headers.get('Host')):
                self.error(403, 'host not allowed (see --allowed-host)')
                return False
            # A custom header (or a bearer token) forces a CORS preflight in browsers, which we never answer,
            # so other websites cannot send requests with the user's cookies (e.g. of an auth proxy).
            if not (self.headers.get('Authorization') or self.headers.get('X-TV-Remote')):
                self.error(403, 'missing X-TV-Remote header')
                return False
            if not self.same_origin():
                self.error(403, 'cross-origin request')
                return False
            if not auth.check(self.headers):
                self.send_response(401)
                self.send_header('WWW-Authenticate', 'Bearer')
                self.send_header('Content-Type', 'application/json')
                body = b'{"error": "unauthorized"}'
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Connection', 'close')
                self.close_connection = True
                self.end_headers()
                self.wfile.write(body)
                return False
            return True

        def body(self):
            n = int(self.headers.get('Content-Length') or 0)
            if n < 0 or n > MAX_BODY:
                raise ValueError('invalid body length')
            return self.rfile.read(n).decode(errors='replace') if n else ''

        def route(self):
            u = urllib.parse.urlparse(self.path)
            return [urllib.parse.unquote(p) for p in u.path.split('/') if p], urllib.parse.parse_qs(u.query)

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            parts, q = self.route()
            if parts in ([], ['index.html']):
                if not auth.host_ok(self.headers.get('Host')):
                    return self.error(403, 'host not allowed (see --allowed-host)')
                return self.send(200, app.page, 'text/html; charset=utf-8')
            if parts in (['healthz'], ['readyz']):
                return self.send(200, {'ok': True})
            if parts[:2] != ['api', 'v1']:
                return self.error(404, 'not found')
            if not self.allowed():
                return
            p = parts[2:]
            try:
                if p == ['status']:
                    return self.send(200, {'connected': app.tv.connected, 'power': app.power_state(),
                                           'powerOn': type(app.power_on).__name__ if app.power_on else None})
                if p == ['apps']:
                    data = app.tv.apps()
                    return self.send(200, data) if data else self.error(504, 'TV did not answer')
                if len(p) == 3 and p[0] == 'apps' and p[2] == 'icon' and APP_ID.fullmatch(p[1]):
                    data = app.tv.icon(p[1])
                    return self.send(200, data, 'image/png', cache=True) if data else self.error(404, 'no icon')
                if p == ['screenshot']:
                    try:
                        w = int(q.get('width', ['640'])[0])
                    except ValueError:
                        w = 640
                    data = app.tv.screenshot(max(160, min(1280, w)))
                    return self.send(200, data, 'image/jpeg') if data else self.error(503, 'no picture')
            except NotConnected:
                return self.error(503, 'TV not connected')
            self.error(404, 'not found')

        def do_POST(self):
            parts, q = self.route()
            if parts[:2] != ['api', 'v1']:
                return self.error(404, 'not found')
            if not self.allowed():
                return
            p = parts[2:]
            try:
                data = self.body()
                if p == ['power', 'on']:
                    return self.send(200, {'result': app.turn_on()})
                if p == ['power', 'off']:
                    return self.send(200, {'result': app.turn_off()})
                if p == ['events']:
                    lines = [l.strip() for l in data.splitlines() if EVENT_LINE.fullmatch(l.strip())]
                    if lines:
                        app.tv.send('\n'.join(lines))
                    return self.send(204)
                if len(p) == 2 and p[0] == 'keys':
                    code = KEYS.get(p[1].lower()) or (int(p[1]) if p[1].isdigit() and int(p[1]) < 2048 else None)
                    if code is None:
                        return self.error(400, 'unknown key, use one of: ' + ', '.join(sorted(KEYS)))
                    app.tv.tap(code)
                    return self.send(204)
                if len(p) == 2 and p[0] == 'launch' and APP_ID.fullmatch(p[1]):
                    return self.send(204) if app.tv.launch(p[1]) else self.error(502, 'launch failed')
                if p == ['pointer']:
                    j = json.loads(data or '{}')
                    x, y = int(j['x']), int(j['y'])
                    if not (0 <= x < 1920 and 0 <= y < 1080):
                        return self.error(400, 'x/y outside 1920x1080')
                    app.tv.point(x, y, bool(j.get('click', True)))
                    return self.send(204)
                if p == ['youtube']:
                    term = q.get('q', [''])[0]
                    if not term and data.startswith('{'):
                        term = json.loads(data).get('q', '')
                    if not isinstance(term, str):
                        return self.error(400, 'q must be a string')
                    term = term.strip()[:200]
                    if not term:
                        return self.error(400, 'missing q')
                    ok = app.tv.youtube(app.youtube_app, urllib.parse.quote_plus(term))
                    return self.send(204) if ok else self.error(502, 'YouTube launch failed')
            except NotConnected:
                return self.error(503, 'TV not connected')
            except PowerOnError as e:
                return self.error(502, str(e))
            except (ValueError, KeyError, TypeError, OverflowError, AttributeError) as e:
                return self.error(400, 'bad request: %s' % e)
            self.error(404, 'not found')

    return Handler


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Server6(Server):
    address_family = socket.AF_INET6


class UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def server_bind(self):
        try:
            os.unlink(self.server_address)
        except FileNotFoundError:
            pass
        old = os.umask(0o117)  # socket rw for owner and group (e.g. an auth proxy sidecar)
        try:
            super().server_bind()
        finally:
            os.umask(old)


def serve(app, listeners, quiet=False):
    """listeners: list of (host, port, Auth); host 'unix:' + path for a Unix socket (port ignored)."""
    servers = []
    for host, port, auth in listeners:
        handler = make_handler(app, auth, quiet)
        if host.startswith('unix:'):
            srv, name = UnixServer(host[5:], handler), host
        else:
            srv, name = (Server6 if ':' in host else Server)((host, port), handler), '%s:%d' % (host, port)
        threading.Thread(target=srv.serve_forever, name='http-' + name, daemon=True).start()
        servers.append(srv)
    return servers
