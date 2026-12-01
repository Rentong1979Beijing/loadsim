# Security policy

## Supported versions

| Version | Supported |
| --- | --- |
| 1.10.x | yes |
| < 1.10 | no (upgrade — the upgrade script takes a verified database backup first) |

## Reporting a vulnerability

Please **do not** open a public issue for a security problem.

Report it privately through GitHub Security Advisories ("Report a vulnerability" on the Security tab)
or by e-mail to the maintainer listed in the repository profile. Include:

- affected version(s) and platform,
- a description of the issue and its impact,
- reproduction steps or a proof of concept,
- any suggested mitigation.

You can expect an acknowledgement within a few working days and a status update within two weeks.
Credit will be given in the release notes unless you ask otherwise.

## Threat model

loadsim is an **operator tool for an internal network**. It is expected to be deployed on a server
that is being tested, reachable from a management LAN, and driven by trusted operators. It is *not*
hardened for exposure to the public internet.

Within that model the project does care about the following, and treats regressions as security bugs:

- **Authentication bypass** — reaching any authenticated endpoint or action without a valid session,
  token, or with an expired/invalid one.
- **Authorization bypass** — a `viewer` account performing a write, or any role check performed only
  in the browser. All write gating must happen in the request handler.
- **CSRF** — state-changing requests accepted without a valid CSRF token or with a cross-site Origin.
- **Credential handling** — passwords must be stored only as PBKDF2-HMAC-SHA256 (200k iterations,
  per-user random salt); the daemon must refuse to start on a non-loopback address without credentials.
- **Injection** — SQL injection through API parameters, path traversal through export/download or
  logo paths, command injection through scenario fields.
- **Unsafe IO targets** — an IO task pointed at a system directory, or `O_DIRECT` writes outside the
  configured test directory.

## Explicitly out of scope

- Running loadsim as root on a host you do not control, or exposing port 8088/8443 directly to the
  internet.
- Self-signed certificate warnings on the HTTPS port. Certificate trust is a deployment decision;
  the certificate is downloadable for import, and a reverse proxy is the recommended production setup.
- Denial of service caused by deliberately configuring very high load rates against a host you are
  authorised to test.
- The audit log being mutable by someone with root on the machine — loadsim does not claim tamper
  evidence against a local root attacker.

## Hardening checklist for deployment

1. Set `api.allowed_networks` to the management subnet.
2. Import the self-signed certificate into the client trust store and enable HTTPS redirect, or
   terminate TLS at a reverse proxy with `cookie_secure: true` and `trust_forwarded_for: true`.
3. Run the daemon as the unprivileged `loadsim` account (the installer does this); grant only
   `CAP_SYS_RAWIO` through the systemd unit when frequency sampling from MSR is required.
4. Change the generated admin password on first login and create per-operator accounts with the
   narrowest role that works.
5. Keep `retention_days` bounded and monitor `/var/lib/loadsim` free space — an upgrade takes a full
   copy of the database as a backup.
