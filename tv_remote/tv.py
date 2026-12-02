"""SSH link to the TV: starts the receiver, reconnects when the connection drops."""
import base64
import json
import logging
import subprocess
import threading
import time
import zlib
from importlib import resources

log = logging.getLogger(__name__)


class NotConnected(Exception):
    pass


def receiver_payload():
    """Receiver source, zlib-compressed and base64-encoded.

    dropbear on the TV only accepts commands up to about 9000 characters."""
    code = resources.files(__package__).joinpath('receiver.py').read_text(encoding='utf-8')
    return base64.b64encode(zlib.compress(code.encode(), 9)).decode()


def ssh_command(host, user='root', port=22, key=None, known_hosts=None, strict_host_key='accept-new', extra=()):
    cmd = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'ServerAliveInterval=15',
           '-o', 'ServerAliveCountMax=2', '-o', 'StrictHostKeyChecking=' + strict_host_key, '-p', str(port)]
    if key:
        cmd += ['-i', key, '-o', 'IdentitiesOnly=yes']
    if known_hosts:
        cmd += ['-o', 'UserKnownHostsFile=' + known_hosts]
    cmd += list(extra)
    cmd += ['%s@%s' % (user, host),
            "python3 -u -c 'import base64,sys,zlib;exec(zlib.decompress(base64.b64decode(sys.argv[1])))' "
            + receiver_payload()]
    return cmd


class TV:
    """Keeps one SSH session to the TV and turns the line protocol into blocking calls."""

    def __init__(self, cmd, retry_min=2, retry_max=30):
        self.cmd = cmd
        self.retry_min, self.retry_max = retry_min, retry_max
        self.proc = None
        self.ready = False
        self.lock = threading.Lock()      # one writer at a time
        self.frame_lock = threading.Lock()  # one screenshot at a time
        self.cond = threading.Condition()
        self.state = {'list': None, 'list_gen': 0, 'icons': {}, 'launched': {}, 'frame': b'', 'frame_gen': 0,
                      'power': None, 'power_gen': 0, 'screen': None, 'screen_gen': 0}
        self.stopping = False
        self.last_error = ''

    # connection handling -------------------------------------------------
    def start(self):
        threading.Thread(target=self._run, name='tv-link', daemon=True).start()

    def stop(self):
        self.stopping = True
        p = self.proc
        if p and p.poll() is None:
            try:
                self.send('q'); p.stdin.close()
                p.wait(timeout=3)
            except (NotConnected, OSError, ValueError, subprocess.TimeoutExpired):
                p.terminate()

    @property
    def connected(self):
        p = self.proc
        return self.ready and p is not None and p.poll() is None

    def _run(self):
        delay = self.retry_min
        while not self.stopping:
            started = time.monotonic()
            try:
                self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, text=True, bufsize=1)
            except OSError as e:
                self.last_error = str(e)
                log.error('cannot start ssh: %s', e)
                time.sleep(self.retry_max)
                continue
            threading.Thread(target=self._stderr, args=(self.proc,), daemon=True).start()
            self._read(self.proc)
            self.proc.wait()
            with self.cond:
                was_ready, self.ready = self.ready, False
                self.cond.notify_all()
            if self.stopping:
                break
            if was_ready:
                log.warning('connection to TV closed (exit %s), reconnecting', self.proc.returncode)
            if time.monotonic() - started > 60:
                delay = self.retry_min
            time.sleep(delay)
            delay = min(self.retry_max, delay * 2)

    def _stderr(self, proc):
        for line in proc.stderr:
            line = line.strip()
            if line:
                self.last_error = line
                log.debug('ssh: %s', line)

    def _read(self, proc):
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            with self.cond:
                t, s = msg.get('type'), self.state
                if t == 'ready':
                    self.ready = True
                    s['icons'].clear()
                    log.info('connected to TV')
                elif t == 'list':
                    s['list'] = msg; s['list_gen'] += 1
                elif t == 'icon':
                    s['icons'][msg['id']] = base64.b64decode(msg['png']) if msg.get('png') else b''
                elif t == 'frame':
                    s['frame'] = base64.b64decode(msg['jpg']) if msg.get('jpg') else b''
                    s['frame_gen'] += 1
                elif t == 'launched':
                    s['launched'][msg['id']] = msg.get('ok')
                elif t == 'power':
                    s['power'] = msg; s['power_gen'] += 1
                elif t == 'screen':
                    s['screen'] = msg; s['screen_gen'] += 1
                self.cond.notify_all()

    # protocol ------------------------------------------------------------
    def send(self, line):
        if not self.connected:
            raise NotConnected()
        with self.lock:
            try:
                self.proc.stdin.write(line if line.endswith('\n') else line + '\n')
                self.proc.stdin.flush()
            except (OSError, ValueError) as e:
                raise NotConnected() from e

    def _wait(self, pred, timeout):
        with self.cond:
            return self.cond.wait_for(lambda: pred() or not self.ready, timeout) and self.ready and pred()

    def _gen_request(self, line, key, timeout):
        with self.cond:
            gen = self.state[key]
        self.send(line)
        return self._wait(lambda: self.state[key] > gen, timeout)

    def apps(self):
        return self.state['list'] if self._gen_request('L', 'list_gen', 15) else None

    def power_state(self):
        return self.state['power'] if self._gen_request('W', 'power_gen', 8) else None

    def screen_on(self):
        return bool(self._gen_request('O', 'screen_gen', 8) and self.state['screen'].get('ok'))

    def wiggle(self):
        self.send('m 1 0\nm -1 0')

    def screenshot(self, width=640):
        with self.frame_lock:
            if not self._gen_request('S %d' % width, 'frame_gen', 5):
                return None
            return self.state['frame']

    def icon(self, app_id):
        if app_id not in self.state['icons']:
            self.send('I ' + app_id)
            self._wait(lambda: app_id in self.state['icons'], 10)
        return self.state['icons'].get(app_id)

    def _launch_request(self, app_id, line, timeout):
        with self.cond:
            self.state['launched'].pop(app_id, None)
        self.send(line)
        return bool(self._wait(lambda: app_id in self.state['launched'], timeout)
                    and self.state['launched'][app_id])

    def launch(self, app_id):
        return self._launch_request(app_id, 'a ' + app_id, 15)

    def youtube(self, app_id, query_plus):
        return self._launch_request(app_id, 'y %s %s' % (app_id, query_plus), 20)

    def tap(self, code):
        self.send('t %d' % code)

    def point(self, x, y, click=True):
        self.send('P %d %d %d' % (x, y, 1 if click else 0))
