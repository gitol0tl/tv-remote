# tv-remote

Control a **rooted LG webOS TV** from a browser, like LG's Magic Remote in the phone app: pointer, clicks and
scrolling, keyboard, LG keys (Home, Back, volume …), every app and HDMI input, YouTube search and a live preview of
the screen. Comes with a REST API for home automation (e.g. "turn the TV on" from Home Assistant), a container image
and a Helm chart.

> Requires root on the TV (e.g. via [webOS Homebrew Channel](https://github.com/webosbrew/webos-homebrew-channel)).
> Not affiliated with LG. Use at your own risk.

## Features

- **Local UI** with no dependencies besides Python 3 and `ssh`: `tv-remote` opens a page on 127.0.0.1.
- **Pointer lock**: click the pad to capture mouse and keyboard, Esc releases them. Right click = Back,
  middle click = Home, Windows key = Home.
- **Click into the live preview** to move the pointer there and click; following clicks continue from the last position.
- **Apps and inputs** launcher, **YouTube search** (relaunches YouTube with the query, as it ignores typed text).
- **Server mode** (`tv-remote serve`) for a container or Kubernetes, reconnects when the TV comes back.
- **Power on from standby** via Wake-on-LAN, a webhook (e.g. an IR blaster in Home Assistant) or a command.
- **Auth**: API tokens, or OIDC login (Keycloak, Authentik, Authelia, Dex, …) through oauth2-proxy.

## Quick start (local)

```bash
# needs: python3, ssh, and an SSH key that root on the TV accepts
curl -LO https://github.com/gitol0tl/tv-remote/releases/latest/download/tv-remote.pyz
python3 tv-remote.pyz --host 192.168.1.50        # opens the browser, Ctrl+C quits
python3 tv-remote.pyz --host 192.168.1.50 --no-browser
```

Or from a checkout: `./tv-remote --host …`, or `pip install .` for a `tv-remote` command.
`TV_REMOTE_TV_HOST` can replace `--host`. The page URL contains a one-time token in the fragment
(`#token=…`), which the browser never sends to a server.

## Server mode

```bash
export TV_REMOTE_API_TOKENS="$(openssl rand -hex 32)"
tv-remote serve --host 192.168.1.50 --listen 0.0.0.0:8080/token --ssh-key ./tv_key --known-hosts ./known_hosts
```

`--listen [HOST:]PORT[/AUTH]` can be given several times. `AUTH` is `token` (`Authorization: Bearer …`,
the UI asks for the token once) or `none`, which is only meant for a Unix socket (`unix:/path/app.sock/none`) or
loopback behind an authenticating proxy (only loopback `Host` headers are accepted, see `--allowed-host`).
Every option has an environment variable `TV_REMOTE_<OPTION>` (e.g. `TV_REMOTE_LISTEN`, one entry per line);
see `tv-remote serve --help`.

### Container

```bash
docker run -d --name tv-remote -p 8080:8080 \
  -e TV_REMOTE_TV_HOST=192.168.1.50 -e TV_REMOTE_API_TOKENS=change-me \
  -e TV_REMOTE_SSH_KEY=/keys/tv_key -v ./tv_key:/keys/tv_key:ro --user "$(id -u)" \
  ghcr.io/gitol0tl/tv-remote:latest
```

The image runs as uid 10001 by default; `--user "$(id -u)"` lets it read a key that only you can read.

### Helm

```bash
kubectl create secret generic tv-remote-ssh --from-file=ssh-privatekey=./tv_key
kubectl create secret generic tv-remote-tokens --from-literal=tokens="$(openssl rand -hex 32)"
helm install tv-remote oci://ghcr.io/gitol0tl/charts/tv-remote \
  --set tv.host=192.168.1.50 \
  --set tv.sshKey.existingSecret=tv-remote-ssh \
  --set auth.apiTokens.existingSecret=tv-remote-tokens \
  --set-string tv.knownHosts="$(ssh-keyscan -t ed25519 192.168.1.50 2>/dev/null)"
```

With `oauth2Proxy.enabled=true` (plus `oidcIssuerUrl`, `clientId` and a secret with `client-secret` and
`cookie-secret`) the UI is behind an OIDC login, and bearer JWTs from the same issuer are accepted too. The app then
only listens on a Unix socket inside the pod. Restrict who may log in (`oauth2Proxy.extraArgs: ["--allowed-group=tv"]`
or `emailDomains`), otherwise every account of your identity provider can control the TV. If `auth.apiTokens` is set as well, a second service port (8081) accepts
API tokens for automation. All values: [charts/tv-remote/values.yaml](charts/tv-remote/values.yaml).

## Turning the TV on

A TV in standby cannot run anything, so switching it on needs outside help. `POST /api/v1/power/on` does nothing
when the TV is on, dismisses the screen saver, turns the screen on (`Screen Off`), presses the power key in
`Active Standby` (quick start), refuses on an unknown state, and only uses `--power-on` when the TV is unreachable:

| Method | Options | Notes |
|---|---|---|
| `wol` | `--tv-mac`, `--wol-broadcast`, `--wol-port` | Enable "Turn on via Wi-Fi" / "Mobile TV On" on the TV. In Kubernetes usually needs `hostNetwork: true`. |
| `webhook` | `--webhook-url`, `--webhook-method`, `--webhook-header "Name: value"`, `--webhook-body` | `${VAR}` is replaced from the environment, so tokens can come from secrets. Headers are only sent over https, redirects are not followed. |
| `command` | `--power-on-command` | e.g. `irsend SEND_ONCE lg KEY_POWER_ON` |

If only SSH fails while the TV is on, tv-remote cannot tell it apart from "off". Prefer a discrete power-on code
(not a power toggle) for IR, so a power-on request can never switch the TV off.

Home Assistant examples: a webhook trigger needs no token, the webhook id is the secret.

```bash
tv-remote serve … --power-on webhook --webhook-url 'https://ha.example/api/webhook/tv-power-on'
# or call a script with a long-lived access token:
TV_REMOTE_HA_TOKEN=… tv-remote serve … --power-on webhook \
  --webhook-url https://ha.example/api/services/script/tv_power_on \
  --webhook-header 'Authorization: Bearer ${TV_REMOTE_HA_TOKEN}'
```

## REST API

All endpoints are below `/api/v1` and need `Authorization: Bearer <token>` on token listeners. Browser
requests without a token must send `X-TV-Remote: 1` (protection against cross-site requests).

| Method | Path | |
|---|---|---|
| GET | `/status` | `{"connected": true, "power": "Active", "powerOn": "Webhook"}` |
| POST | `/power/on`, `/power/off` | see above |
| POST | `/keys/{name or code}` | `home back settings quickmenu inputs up down left right ok volumeup volumedown mute play pause stop power` or a Linux key code |
| POST | `/launch/{appId}` | apps and inputs, e.g. `com.webos.app.hdmi1`, `netflix` |
| GET | `/apps` | launch points, inputs, foreground app |
| GET | `/apps/{appId}/icon` | PNG |
| POST | `/pointer` | `{"x": 960, "y": 540, "click": true}` (1920×1080 coordinates) |
| POST | `/youtube?q=…` | open YouTube search |
| GET | `/screenshot?width=640` | JPEG (protected content may be black) |
| POST | `/events` | raw input lines used by the UI |

`/healthz` answers without authentication.

```yaml
# Home Assistant configuration.yaml
rest_command:
  tv_power_on:
    url: http://tv-remote.example:8081/api/v1/power/on
    method: post
    headers:
      authorization: !secret tv_remote_bearer   # "Bearer <token>"
```

## How it works

tv-remote opens one SSH session to the TV and starts a small Python receiver there
([tv_remote/receiver.py](tv_remote/receiver.py)); it is passed as a compressed argument, nothing is installed.

| Part | Way on the TV |
|---|---|
| Pointer, click, scroll | Socket of LG's phone app: `luna://com.webos.service.networkinput/getPointerInputSocket` → `/tmp/netinput.pointer.sock`; every message is prefixed with its length (4 bytes, big-endian), e.g. `type:move\ndx:5\ndy:0\ndown:0\n\n` |
| Keys | Input events written to the device "LGE Network Input" (`/dev/input/eventN`) |
| Apps, inputs, power state | luna: `applicationManager/listLaunchPoints`, `service.eim/getAllInputStatus`, `applicationManager/launch`, `tvpower/power/getPowerState` |
| YouTube search | YouTube accepts no typed text, so it is closed and relaunched with `params.contentTarget = https://www.youtube.com/tv#/search?q=…` |
| Preview | `luna://com.webos.service.capture/executeOneShot` (`method: DISPLAY`, JPEG), a few frames per second |

Findings that may help others:

- LG key codes (Linux key codes) are in `/etc/webos-profile/common/profile_keymap.json` (`im_keycodes`),
  e.g. Home 773, Back 412, Settings 139, Quick menu 793, Inputs 1023.
- dropbear on the TV only accepts commands up to about 9000 characters, hence the compressed receiver.
- `luna-send` only prints with a TTY; the TV's Python has no `pty` module, `os.openpty` works.
- Absolute pointer positioning (`mrcu/cursor/setPosition`) needs a real Magic Remote, and absolute events on the
  M-RCU input device only reach the system UI, not apps. So a click into the preview pushes the pointer into the
  corner and moves from there: steps of 4 units move exactly 8 px each, independent of timing (smaller steps are
  damped, larger ones accelerated).
- A uinput mouse moves the pointer but does not show it.

## Development

```bash
python3 -m unittest discover -s tests -t .
helm lint charts/tv-remote -f charts/tv-remote/ci/token-values.yaml
```

No runtime dependencies on purpose: the standard library is enough, and the receiver must run on the TV's Python 3.10.

Releases: the public `main` branch only contains one signed commit per release
([scripts/release.sh](scripts/release.sh)); a signed tag `vX.Y.Z` builds and signs image, chart and the
single-file app in GitHub Actions. Verify an image with
`cosign verify ghcr.io/gitol0tl/tv-remote:X.Y.Z --certificate-identity-regexp 'https://github.com/gitol0tl/tv-remote/' --certificate-oidc-issuer https://token.actions.githubusercontent.com`.

## License

[MIT](LICENSE)
