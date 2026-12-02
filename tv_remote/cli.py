"""Command line: 'tv-remote' (local web UI) and 'tv-remote serve' (server for containers/Kubernetes)."""
import argparse
import atexit
import logging
import os
import secrets
import shutil
import signal
import stat
import sys
import tempfile
import threading
import webbrowser

from . import __version__, power
from .server import LOOPBACK_HOSTS, App, Auth, serve
from .tv import TV, ssh_command

log = logging.getLogger('tv-remote')


def env(name, default=None):
    return os.environ.get('TV_REMOTE_' + name, default)


def env_list(name):
    v = env(name)
    return [x.strip() for x in v.splitlines() if x.strip()] if v else []


def parse_listen(spec, default_auth):
    """'[HOST:]PORT[/AUTH]' or 'unix:PATH[/AUTH]', e.g. '8080', '127.0.0.1:8080/none', '[::]:8081/token',
    'unix:/run/tv-remote/app.sock/none'. Returns (host, port, auth); host is 'unix:PATH' for sockets."""
    addr, sep, mode = spec.rpartition('/')
    if not sep or mode not in ('none', 'token'):
        addr, mode = spec, default_auth
    if addr.startswith('unix:'):
        if len(addr) < 6:
            raise argparse.ArgumentTypeError('invalid listen address: %r' % spec)
        return addr, 0, mode
    host, sep, port = addr.rpartition(':')
    if not sep:
        host, port = '0.0.0.0', addr
    host = host.strip('[]') or '0.0.0.0'
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise argparse.ArgumentTypeError('invalid listen address: %r' % spec)
    return host, int(port), mode


def read_tokens(paths):
    tokens = []
    for p in paths:
        with open(p, encoding='utf-8') as f:
            tokens += [l.strip() for l in f if l.strip() and not l.startswith('#')]
    return tokens


def private_key(path):
    """ssh refuses keys readable by others; Kubernetes Secret mounts often are (fsGroup). Copy such a key."""
    if not path or not os.stat(path).st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        return path
    fd, tmp = tempfile.mkstemp(prefix='tv-remote-key-')
    atexit.register(os.unlink, tmp)
    with os.fdopen(fd, 'wb') as out, open(path, 'rb') as src:
        shutil.copyfileobj(src, out)
    return tmp


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    g = common.add_argument_group('TV connection')
    g.add_argument('--host', default=env('TV_HOST', os.environ.get('TV_HOST')),
                   help='IP or hostname of the TV (env TV_REMOTE_TV_HOST)')
    g.add_argument('--ssh-user', default=env('SSH_USER', 'root'))
    g.add_argument('--ssh-port', type=int, default=int(env('SSH_PORT', '22')))
    g.add_argument('--ssh-key', default=env('SSH_KEY'), help='private key file (default: ssh agent / ~/.ssh)')
    g.add_argument('--known-hosts', default=env('KNOWN_HOSTS'), help='known_hosts file with the TV host key')
    g.add_argument('--strict-host-key', choices=('yes', 'accept-new', 'no'), default=env('STRICT_HOST_KEY', 'accept-new'))
    g.add_argument('--youtube-app', default=env('YOUTUBE_APP', 'youtube.leanback.v4'))
    p = common.add_argument_group('power on (a TV in standby cannot run anything itself)')
    p.add_argument('--power-on', choices=('none', 'wol', 'webhook', 'command'), default=env('POWER_ON', 'none'))
    p.add_argument('--tv-mac', default=env('TV_MAC'), help='for wol: MAC address of the TV')
    p.add_argument('--wol-broadcast', default=env('WOL_BROADCAST', '255.255.255.255'))
    p.add_argument('--wol-port', type=int, default=int(env('WOL_PORT', '9')))
    p.add_argument('--webhook-url', default=env('WEBHOOK_URL'), help='for webhook; ${VAR} is taken from the environment')
    p.add_argument('--webhook-method', default=env('WEBHOOK_METHOD', 'POST'))
    p.add_argument('--webhook-header', action='append', default=env_list('WEBHOOK_HEADERS') or None,
                   metavar='"NAME: VALUE"', help='repeatable; e.g. "Authorization: Bearer ${HA_TOKEN}"')
    p.add_argument('--webhook-body', default=env('WEBHOOK_BODY'))
    p.add_argument('--power-on-command', default=env('POWER_ON_COMMAND'), help='for command: program to run')
    common.add_argument('-v', '--verbose', action='store_true', default=bool(env('VERBOSE')))

    ap = argparse.ArgumentParser(prog='tv-remote', description='Control a rooted LG webOS TV from a browser.')
    ap.add_argument('--version', action='version', version='%(prog)s ' + __version__)
    sub = ap.add_subparsers(dest='cmd')
    ui = sub.add_parser('ui', parents=[common], help='local web UI on 127.0.0.1 (default)')
    ui.add_argument('--port', type=int, default=0, help='local port (default: random)')
    ui.add_argument('--no-browser', action='store_true', help='only print the URL')
    sv = sub.add_parser('serve', parents=[common], help='serve UI and API, e.g. in a container')
    sv.add_argument('--listen', action='append', default=env_list('LISTEN') or None, metavar='[HOST:]PORT[/AUTH]',
                    help='repeatable; also unix:PATH[/AUTH]. AUTH is token (default) or none. none is only for a '
                         'Unix socket or loopback behind an authenticating proxy. Default: 0.0.0.0:8080/token')
    sv.add_argument('--allowed-host', action='append', default=env_list('ALLOWED_HOSTS') or None,
                    help='extra Host header accepted on TCP listeners with auth none (default: loopback names only)')
    sv.add_argument('--api-token-file', action='append', default=env_list('API_TOKEN_FILE') or None,
                    help='file with one API token per line (also env TV_REMOTE_API_TOKENS, one per line)')
    return ap


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in ('ui', 'serve', '-h', '--help', '--version'):
        argv.insert(0, 'ui')
    a = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s' if a.cmd == 'serve' else 'tv-remote: %(message)s')
    if not a.host:
        raise SystemExit('tv-remote: --host (or TV_REMOTE_TV_HOST) is required')
    try:
        power_on = power.from_args(a)
    except ValueError as e:
        raise SystemExit('tv-remote: %s' % e)

    tv = TV(ssh_command(a.host, a.ssh_user, a.ssh_port, private_key(a.ssh_key), a.known_hosts, a.strict_host_key))
    app = App(tv, power_on, a.youtube_app)

    if a.cmd == 'serve':
        tokens = env_list('API_TOKENS') + read_tokens(a.api_token_file or [])
        listeners = []
        for spec in a.listen or ['0.0.0.0:8080/token']:
            try:
                host, port, mode = parse_listen(spec, 'token')
                hosts = None
                if mode == 'none' and not host.startswith('unix:'):
                    hosts = list(LOOPBACK_HOSTS) + (a.allowed_host or [])
                listeners.append((host, port, Auth(mode, tokens, hosts)))
            except (ValueError, argparse.ArgumentTypeError) as e:
                raise SystemExit('tv-remote: %s (API tokens: TV_REMOTE_API_TOKENS or --api-token-file)' % e)
            log.info('listening on %s (auth: %s)', host if host.startswith('unix:') else '%s:%d' % (host, port), mode)
        serve(app, listeners)
    else:
        token = secrets.token_urlsafe(24)
        srv = serve(app, [('127.0.0.1', a.port, Auth('token', [token]))], quiet=True)[0]
        # the token travels in the URL fragment, which the browser never sends to a server
        url = 'http://127.0.0.1:%d/#token=%s' % (srv.server_address[1], token)
        print('tv-remote: %s (Ctrl+C to quit)' % url, flush=True)
        if not a.no_browser:
            threading.Timer(0.3, webbrowser.open, [url]).start()

    tv.start()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    tv.stop()


if __name__ == '__main__':
    main()
