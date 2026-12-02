# tv-remote receiver: runs on the TV (python3 -c, nothing is written to disk).
# Reads one command per line on stdin, answers with JSON lines on stdout.
# Pointer: socket of LG's phone app; keys: events written to the "LGE Network Input" device;
# apps/inputs/power: luna-send (needs a TTY, and the TV's Python has no pty module, hence os.openpty).
import base64, json, os, re, socket, struct, sys, time


def luna(uri, payload='{}', wait=5000):
    mfd, sfd = os.openpty()
    pid = os.fork()
    if pid == 0:
        os.setsid(); os.close(mfd)
        for f in (0, 1, 2):
            os.dup2(sfd, f)
        os.execvp('luna-send', ['luna-send', '-n', '1', '-w', str(wait), uri, payload])
    os.close(sfd)
    out = b''
    try:
        while True:
            d = os.read(mfd, 65536)
            if not d:
                break
            out += d
    except OSError:
        pass
    os.waitpid(pid, 0)
    os.close(mfd)
    try:
        s = out.decode(errors='ignore')
        return json.loads(s[s.index('{'):s.rindex('}') + 1])
    except ValueError:
        return {}


def reply(obj):
    sys.stdout.write(json.dumps(obj) + '\n'); sys.stdout.flush()


path = luna('luna://com.webos.service.networkinput/getPointerInputSocket').get('socketPath', '/tmp/netinput.pointer.sock')
sock = None


def ptr(msg):
    global sock
    b = msg.encode()
    for _ in range(2):
        try:
            if sock is None:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); sock.connect(path)
            sock.sendall(struct.pack('>I', len(b)) + b); return
        except OSError:
            sock = None


def step(dx, dy):
    ptr('type:move\ndx:%d\ndy:%d\ndown:0\n\n' % (dx, dy))


here = {'pos': None, 't': 0}  # last known pointer position (units of 2 px) after point()


def move(dx, dy):
    # split large jumps, the service drops fast movements otherwise
    here['pos'] = None
    n = max(1, (max(abs(dx), abs(dy)) + 19) // 20)
    sx = sy = 0
    for i in range(1, n + 1):
        x, y = dx * i // n, dy * i // n
        step(x - sx, y - sy); sx, sy = x, y


def glide(total, horizontal):
    # 4-unit steps move exactly 1 unit = 2 px each (1920x1080), independent of timing; smaller steps are damped,
    # larger ones accelerated by the TV.
    sign = -1 if total < 0 else 1
    total = abs(total)
    done = 0
    while done < total:
        n = min(4, total - done)
        step(sign * n, 0) if horizontal else step(0, sign * n)
        done += n; time.sleep(0.002)


def point(x, y, click):
    # Absolute positioning (mrcu/cursor/setPosition) requires a real Magic Remote, and absolute events on the
    # M-RCU input device only reach the system UI, not apps. So push the pointer into the top left corner,
    # then glide; the position is remembered for following clicks.
    ux, uy = max(0, min(1919, x)) // 2, max(0, min(1079, y)) // 2
    pos = here['pos']
    if pos is None or time.time() - here['t'] > 60:
        for _ in range(40):
            step(-60, -60); time.sleep(0.005)
        time.sleep(0.15)
        pos = (0, 0)
    glide(ux - pos[0], True)
    glide(uy - pos[1], False)
    here['pos'], here['t'] = (ux, uy), time.time()
    if click:
        time.sleep(0.15); ptr('type:click\n\n')
    reply({'type': 'pointed', 'x': x, 'y': y})


txt = open('/proc/bus/input/devices').read()
node = ['/dev/input/' + re.search(r'(event\d+)', b).group(1) for b in txt.split('\n\n') if 'Name="LGE Network Input"' in b][0]
kfd = os.open(node, os.O_WRONLY)
pressed = set()


def key(c, v):
    s = time.time(); t = (int(s), int((s % 1) * 1e6))
    os.write(kfd, struct.pack('llHHi', t[0], t[1], 1, c, v) + struct.pack('llHHi', t[0], t[1], 0, 0, 0))
    if v == 1:
        pressed.add(c)
    elif v == 0:
        pressed.discard(c)


icons = {}


def listing():
    lp = luna('luna://com.webos.applicationManager/listLaunchPoints').get('launchPoints', [])
    apps = []
    for a in lp:
        if a.get('hidden'):
            continue
        icons[a['id']] = a.get('icon') or a.get('largeIcon') or ''
        apps.append({'id': a['id'], 'title': a.get('title', a['id']), 'color': a.get('bgColor') or a.get('iconColor') or ''})
    ins = [{'id': d.get('appId'), 'label': d.get('label'), 'connected': bool(d.get('connected'))}
           for d in luna('luna://com.webos.service.eim/getAllInputStatus').get('devices', [])]
    fg = luna('luna://com.webos.applicationManager/getForegroundAppInfo').get('appId', '')
    reply({'type': 'list', 'apps': apps, 'inputs': ins, 'fg': fg})


def launch(aid, params=None):
    r = luna('luna://com.webos.applicationManager/launch', json.dumps({'id': aid, 'params': params or {}}))
    reply({'type': 'launched', 'id': aid, 'ok': bool(r.get('returnValue'))})


reply({'type': 'ready'})
try:
    for line in sys.stdin:
        p = line.split()
        try:
            if not p:
                continue
            c = p[0]
            if c == 'm':
                move(int(p[1]), int(p[2]))
            elif c == 'c':
                ptr('type:click\n\n')
            elif c == 'w':
                ptr('type:scroll\ndx:0\ndy:%d\n\n' % int(p[1]))
            elif c == 'b':
                key(int(p[1]), int(p[2]))
            elif c == 't':
                key(int(p[1]), 1); time.sleep(0.04); key(int(p[1]), 0)
            elif c == 'r':
                for k in list(pressed):
                    key(k, 0)
            elif c == 'L':
                listing()
            elif c == 'a' and re.fullmatch(r'[\w.\-]+', p[1]):
                launch(p[1])
            elif c == 'y' and len(p) == 3 and re.fullmatch(r'[\w.\-]+', p[1]) and re.fullmatch(r'[\w.%\-+~]+', p[2]):
                # YouTube ignores typed text and launch parameters while running: close it, relaunch with the query
                luna('luna://com.webos.applicationManager/closeByAppId', json.dumps({'id': p[1]}))
                time.sleep(2.5)
                launch(p[1], {'contentTarget': 'https://www.youtube.com/tv#/search?q=' + p[2]})
            elif c == 'P':
                point(int(p[1]), int(p[2]), len(p) > 3 and p[3] == '1')
            elif c == 'S':
                w = max(160, min(1280, int(p[1]) if len(p) > 1 else 640))
                r = luna('luna://com.webos.service.capture/executeOneShot', json.dumps(
                    {'path': '/tmp/tv-remote-frame.jpg', 'method': 'DISPLAY', 'format': 'JPEG', 'width': w, 'height': w * 9 // 16}), 3000)
                data = ''
                if r.get('returnValue'):
                    with open('/tmp/tv-remote-frame.jpg', 'rb') as f:
                        data = base64.b64encode(f.read()).decode()
                reply({'type': 'frame', 'jpg': data})
            elif c == 'I' and p[1] in icons:
                f = icons[p[1]]
                data = base64.b64encode(open(f, 'rb').read()).decode() if f and os.path.getsize(f) < 400000 else ''
                reply({'type': 'icon', 'id': p[1], 'png': data})
            elif c == 'O':
                r = luna('luna://com.webos.service.tvpower/power/turnOnScreen')
                reply({'type': 'screen', 'ok': bool(r.get('returnValue'))})
            elif c == 'W':
                r = luna('luna://com.webos.service.tvpower/power/getPowerState')
                reply({'type': 'power', 'state': r.get('state', ''), 'processing': r.get('processing', '')})
            elif c == 'q':
                break
        except (ValueError, IndexError, OSError):
            pass
finally:
    for k in list(pressed):
        key(k, 0)
