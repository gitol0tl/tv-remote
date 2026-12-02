import argparse
import io
import json
import threading
import unittest
import urllib.error
import urllib.request

from tv_remote import power
from tv_remote.cli import build_parser, parse_listen
from tv_remote.server import App, Auth, serve
from tv_remote.tv import NotConnected, receiver_payload, ssh_command


class FakeTV:
    def __init__(self, connected=True, state='Active'):
        self.connected, self.state, self.sent = connected, state, []

    def _check(self):
        if not self.connected:
            raise NotConnected()

    def send(self, line):
        self._check(); self.sent.append(line)

    def tap(self, code):
        self.send('t %d' % code)

    def power_state(self):
        self._check(); return {'state': self.state}

    def apps(self):
        self._check(); return {'apps': [], 'inputs': [], 'fg': ''}

    def launch(self, app_id):
        self.send('a ' + app_id); return True

    def point(self, x, y, click=True):
        self.send('P %d %d %d' % (x, y, int(click)))

    def screenshot(self, width=640):
        return b'jpg'

    def icon(self, app_id):
        return None

    def screen_on(self):
        self.sent.append('O'); return True

    def wiggle(self):
        self.send('m 1 0\nm -1 0')

    def youtube(self, app_id, q):
        self.send('y %s %s' % (app_id, q)); return True


class Calls:
    def __init__(self):
        self.n = 0

    def __call__(self):
        self.n += 1


class ReceiverTest(unittest.TestCase):
    def test_payload_fits_dropbear_limit(self):
        self.assertLess(len(ssh_command('tv')[-1]), 8500)

    def test_payload_compiles(self):
        import base64, zlib
        compile(zlib.decompress(base64.b64decode(receiver_payload())), 'receiver', 'exec')

    def test_ssh_options(self):
        cmd = ssh_command('tv', 'root', 2222, key='/k', known_hosts='/kh', strict_host_key='yes')
        self.assertIn('StrictHostKeyChecking=yes', cmd)
        self.assertIn('UserKnownHostsFile=/kh', cmd)
        self.assertEqual(cmd[cmd.index('-p') + 1], '2222')
        self.assertIn('root@tv', cmd)


class PowerTest(unittest.TestCase):
    def test_magic_packet(self):
        p = power.magic_packet('AA:bb-CC:dd:ee:01')
        self.assertEqual(len(p), 102)
        self.assertEqual(p[:6], b'\xff' * 6)
        self.assertEqual(p[6:12], bytes.fromhex('aabbccddee01'))
        with self.assertRaises(ValueError):
            power.magic_packet('zz')

    def test_webhook_expands_env(self):
        w = power.Webhook('https://ha.example/api/webhook/${HOOK}', headers=['Authorization: Bearer ${TOK}'], body='{}')
        r = w.request({'HOOK': 'abc', 'TOK': 'secret'})
        self.assertEqual(r.full_url, 'https://ha.example/api/webhook/abc')
        self.assertEqual(r.get_header('Authorization'), 'Bearer secret')
        self.assertEqual(r.get_header('Content-type'), 'application/json')

    def test_webhook_error_hides_secret(self):
        w = power.Webhook('https://127.0.0.1:1/x', headers=['Authorization: Bearer ${TOK}'])
        import os
        os.environ['TOK'] = 'sup3rsecret\n'
        try:
            w()
        except power.PowerOnError as e:
            self.assertNotIn('sup3rsecret', str(e))
        finally:
            del os.environ['TOK']
        self.assertEqual(w.request({'TOK': 'abc\n'}).get_header('Authorization'), 'Bearer abc')
        bad = power.Webhook('https://127.0.0.1:1/x', headers=['Authorization: Bearer ${TOK}'])
        os.environ['TOK'] = 'a\nb'
        try:
            with self.assertRaises(power.PowerOnError) as cm:
                bad()
            self.assertNotIn('a\nb', str(cm.exception))
        finally:
            del os.environ['TOK']

    def test_webhook_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            power.Webhook('http://ha.local/x', headers=['Authorization: Bearer x'])
        power.Webhook('http://ha.local/api/webhook/x')
        with self.assertRaises(ValueError):
            power.Webhook('file:///etc/passwd')
        with self.assertRaises(ValueError):
            power.Webhook('https://x', headers=['no-colon'])

    def test_command_failure(self):
        with self.assertRaises(power.PowerOnError):
            power.Command('false')()
        power.Command('true')()


class CliTest(unittest.TestCase):
    def test_parse_listen(self):
        self.assertEqual(parse_listen('8080', 'token'), ('0.0.0.0', 8080, 'token'))
        self.assertEqual(parse_listen('127.0.0.1:8080/none', 'token'), ('127.0.0.1', 8080, 'none'))
        self.assertEqual(parse_listen('[::]:8081/token', 'none'), ('::', 8081, 'token'))
        self.assertEqual(parse_listen('unix:/run/t/app.sock/none', 'token'), ('unix:/run/t/app.sock', 0, 'none'))
        self.assertEqual(parse_listen('unix:/run/t/app.sock', 'token'), ('unix:/run/t/app.sock', 0, 'token'))
        for bad in ('x', '1:99999', '1:80/basic', 'unix:'):
            with self.assertRaises(argparse.ArgumentTypeError):
                parse_listen(bad, 'token')

    def test_power_from_args(self):
        a = build_parser().parse_args(['serve', '--host', 'tv', '--power-on', 'wol', '--tv-mac', '00:11:22:33:44:55'])
        self.assertIsInstance(power.from_args(a), power.WakeOnLan)
        a = build_parser().parse_args(['serve', '--host', 'tv', '--power-on', 'webhook'])
        with self.assertRaises(SystemExit):
            power.from_args(a)


class AuthTest(unittest.TestCase):
    def test_token(self):
        a = Auth('token', ['one', 'two'])
        self.assertTrue(a.check({'Authorization': 'Bearer two'}))
        self.assertTrue(a.check({'Authorization': 'bearer one'}))
        self.assertFalse(a.check({'Authorization': 'Bearer three'}))
        self.assertFalse(a.check({}))
        with self.assertRaises(ValueError):
            Auth('token', [])
        self.assertTrue(Auth('none').check({}))

    def test_host_allowlist(self):
        a = Auth('none', allowed_hosts=['127.0.0.1', 'localhost', '[::1]'])
        for ok in ('127.0.0.1:8080', 'localhost', '[::1]:80', 'LOCALHOST:1'):
            self.assertTrue(a.host_ok(ok), ok)
        for bad in ('evil.example', 'evil.example:8080', '', '127.0.0.1.evil.example'):
            self.assertFalse(a.host_ok(bad), bad)
        self.assertTrue(Auth('none').host_ok('anything'))


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tv = FakeTV()
        self.hook = Calls()
        self.app = App(self.tv, self.hook)
        self.srv = serve(self.app, [('127.0.0.1', 0, Auth('token', ['secret'])),
                                    ('127.0.0.1', 0, Auth('none', allowed_hosts=['127.0.0.1']))], quiet=True)
        self.tok = 'http://127.0.0.1:%d' % self.srv[0].server_address[1]
        self.open = 'http://127.0.0.1:%d' % self.srv[1].server_address[1]

    def tearDown(self):
        for s in self.srv:
            s.shutdown(); s.server_close()

    def req(self, url, method='GET', headers=None, body=None):
        r = urllib.request.Request(url, method=method, headers=headers or {}, data=body)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read()

    def test_index_and_health_without_auth(self):
        self.assertEqual(self.req(self.tok + '/')[0], 200)
        self.assertEqual(self.req(self.tok + '/healthz')[0], 200)

    def test_auth_required(self):
        self.assertEqual(self.req(self.tok + '/api/v1/status')[0], 403)
        self.assertEqual(self.req(self.tok + '/api/v1/status', headers={'X-TV-Remote': '1'})[0], 401)
        code, body = self.req(self.tok + '/api/v1/status', headers={'Authorization': 'Bearer secret'})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)['power'], 'Active')

    def test_none_listener_needs_csrf_header(self):
        self.assertEqual(self.req(self.open + '/api/v1/power/off', 'POST')[0], 403)
        self.assertEqual(self.req(self.open + '/api/v1/status', headers={'X-TV-Remote': '1'})[0], 200)
        self.assertEqual(self.req(self.open + '/api/v1/status', headers={'X-TV-Remote': '1', 'Origin': 'http://evil.example'})[0], 403)

    def test_none_listener_rejects_foreign_host(self):
        h = {'X-TV-Remote': '1', 'Host': 'evil.example'}
        self.assertEqual(self.req(self.open + '/api/v1/status', headers=h)[0], 403)
        self.assertEqual(self.req(self.open + '/', headers={'Host': 'evil.example'})[0], 403)

    def test_negative_content_length(self):
        import socket
        port = self.srv[0].server_address[1]
        with socket.create_connection(('127.0.0.1', port), timeout=5) as s:
            s.sendall(b'POST /api/v1/events HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer secret\r\nContent-Length: -1\r\n\r\n')
            data = b''
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.assertIn(b' 400 ', data)

    def test_events_are_filtered(self):
        h = {'Authorization': 'Bearer secret'}
        self.assertEqual(self.req(self.tok + '/api/v1/events', 'POST', h, b'm 1 2\nq\nL\nt 773\nP 1 2 1; rm\n')[0], 204)
        self.assertEqual(self.tv.sent, ['m 1 2\nt 773'])

    def test_keys_launch_pointer(self):
        h = {'Authorization': 'Bearer secret'}
        self.assertEqual(self.req(self.tok + '/api/v1/keys/home', 'POST', h)[0], 204)
        self.assertEqual(self.req(self.tok + '/api/v1/keys/bogus', 'POST', h)[0], 400)
        self.assertEqual(self.req(self.tok + '/api/v1/launch/com.webos.app.hdmi1', 'POST', h)[0], 204)
        self.assertEqual(self.req(self.tok + '/api/v1/launch/bad%20id', 'POST', h)[0], 404)
        self.assertEqual(self.req(self.tok + '/api/v1/pointer', 'POST', h, b'{"x": 10, "y": 20}')[0], 204)
        self.assertEqual(self.tv.sent, ['t 773', 'a com.webos.app.hdmi1', 'P 10 20 1'])

    def test_power_states(self):
        h = {'Authorization': 'Bearer secret'}
        on = lambda: self.req(self.tok + '/api/v1/power/on', 'POST', h)
        off = lambda: self.req(self.tok + '/api/v1/power/off', 'POST', h)
        self.assertEqual(json.loads(on()[1])['result'], 'already on')
        self.tv.state = 'Screen Off'
        on(); self.assertEqual(self.tv.sent[-1], 'O')
        self.tv.state = 'Screen Saver'
        on(); self.assertEqual(self.tv.sent[-1], 'm 1 0\nm -1 0')
        self.tv.state = 'Active Standby'
        on(); self.assertEqual(self.tv.sent[-1], 't 116')
        self.assertEqual(json.loads(off()[1])['result'], 'already off')
        for s in ('Active', 'Screen Saver', 'Screen Off'):
            self.tv.state = s; self.tv.sent.clear()
            off(); self.assertEqual(self.tv.sent, ['t 116'])
        self.tv.state = 'Suspend?'; self.tv.sent.clear()
        self.assertEqual(on()[0], 502)
        self.assertEqual(off()[0], 502)
        self.assertEqual((self.tv.sent, self.hook.n), ([], 0))  # unknown state: nothing is sent

    def test_power_on_paths(self):
        h = {'Authorization': 'Bearer secret'}
        self.tv.connected = False
        code, body = self.req(self.tok + '/api/v1/power/on', 'POST', h)
        self.assertEqual((code, self.hook.n), (200, 1))
        self.app.power_on = None
        self.assertEqual(self.req(self.tok + '/api/v1/power/on', 'POST', h)[0], 502)

    def test_not_connected(self):
        self.tv.connected = False
        h = {'Authorization': 'Bearer secret'}
        self.assertEqual(self.req(self.tok + '/api/v1/keys/home', 'POST', h)[0], 503)


class ListenerTest(unittest.TestCase):
    def test_unix_and_ipv6(self):
        import os, socket, tempfile
        path = os.path.join(tempfile.mkdtemp(), 'app.sock')
        listeners = [('unix:' + path, 0, Auth('none'))]
        if socket.has_ipv6:
            listeners.append(('::1', 0, Auth('token', ['t'])))
        srv = serve(App(FakeTV()), listeners, quiet=True)
        try:
            with socket.socket(socket.AF_UNIX) as s:
                s.connect(path)
                s.sendall(b'GET /api/v1/status HTTP/1.1\r\nHost: tv.example\r\nX-TV-Remote: 1\r\n\r\n')
                self.assertIn(b' 200 ', s.recv(200))
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), '0o660')
            if len(srv) > 1:
                r = urllib.request.Request('http://[::1]:%d/healthz' % srv[1].server_address[1])
                with urllib.request.urlopen(r, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
        finally:
            for s in srv:
                s.shutdown(); s.server_close()


if __name__ == '__main__':
    unittest.main()
