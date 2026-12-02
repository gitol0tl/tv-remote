# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versions follow [Semantic Versioning](https://semver.org/).

## [0.1.0]

First public release.

- Web UI: pointer (pointer lock), keyboard, LG keys, volume/media keys, app and input launcher, YouTube search,
  live preview of the screen, click into the preview to point and click there.
- Clicks into the preview move fast and remember the pointer position for following clicks.
- Two modes: `tv-remote` (local UI on 127.0.0.1 with a one-time token) and `tv-remote serve` (container/server).
- REST API (`/api/v1`) for automation, e.g. Home Assistant: power on/off, keys, apps, inputs, pointer, screenshot.
- Power on from standby via Wake-on-LAN, an HTTP webhook (e.g. an IR blaster in Home Assistant) or a command.
- Authentication: static API tokens, or OIDC login (Keycloak, Authentik, ...) via an oauth2-proxy sidecar.
- Automatic reconnect when the TV is switched off and on again.
- Container image and Helm chart.
