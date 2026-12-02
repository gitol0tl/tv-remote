# Security

tv-remote controls a rooted TV over SSH as `root`. Treat access to tv-remote like root access to the TV
(which can see the screen and control everything on it).

- Never expose `tv-remote serve` without authentication. Use API tokens (`--listen …/token`) or put it behind an
  authenticating proxy and bind it to loopback (`127.0.0.1:8080/none`), as the Helm chart does with oauth2-proxy.
- Use a dedicated SSH key for tv-remote, and restrict it on the TV in `authorized_keys`, e.g.
  `from="10.0.0.0/24",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA… tv-remote`.
- Pin the TV host key (`--known-hosts`, Helm `tv.knownHosts`).
- Keep secrets (API tokens, webhook tokens) in files or environment variables from a secret store,
  not on the command line.

## Reporting a vulnerability

Please report vulnerabilities privately via GitHub's
[security advisories](https://github.com/gitol0tl/tv-remote/security/advisories/new) instead of public issues.
