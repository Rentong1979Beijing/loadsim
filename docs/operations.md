# Operations

## Install

```bash
tar -xzf loadsim-1.10.0.tar.gz
cd loadsim-1.10.0
sudo ./install.sh
```

Common options:

| Option | Effect |
| --- | --- |
| `--port 9090` | HTTP port (default 8088) |
| `--tls-port 8443` | HTTPS port |
| `--no-tls` | HTTP only |
| `--local-only` | bind 127.0.0.1, authentication disabled (single-user workstation only) |
| `--data-dir /data/loadsim` | data directory (default `/var/lib/loadsim`) |
| `--password '...'` | set the initial admin password instead of generating one |
| `--allowed-networks 192.168.0.0/16` | restrict source networks |
| `--no-firewall`, `--no-systemd` | skip those integration steps |

The installer creates the `loadsim` system account, installs to `/usr/lib/loadsim`, writes
`/etc/loadsim/loadsim.yaml`, generates the admin password into `/etc/loadsim/admin-password` (0600),
sets up MSR read permissions, and enables `loadsimd`.

RPM (openEuler / Kylin):

```bash
./packaging/build_rpm.sh
sudo rpm -ivh dist/RPMS/noarch/loadsim-1.10.0-1.*.noarch.rpm
sudo systemctl enable --now loadsimd
```

The `noarch` RPM is identical on x86_64 and aarch64.

## Paths

| Purpose | Path |
| --- | --- |
| Commands | `/usr/bin/loadsim`, `/usr/bin/loadsimd` |
| Package | `/usr/lib/loadsim/loadsim/` |
| Config | `/etc/loadsim/loadsim.yaml` |
| Credentials | `/var/lib/loadsim/auth.json` (0600) |
| Initial password note | `/etc/loadsim/admin-password` (0600) |
| Database | `/var/lib/loadsim/loadsim.db` |
| Backups | `/var/lib/loadsim/backup-<YYYYmmdd-HHMMSS>.db` |
| Exports | `/var/lib/loadsim/exports/` |
| IO test files | `/var/lib/loadsim/iotest/` |
| Logs | `/var/log/loadsim/` |

Uninstall: `sudo ./uninstall.sh` keeps data; `--purge` removes data and logs as well.

## Upgrade

```bash
sudo bash upgrade_1.10.0.sh            # over SSH to the hosts listed, or:
sudo bash upgrade_1.10.0.sh local      # run on the host itself
```

Order of operations, and why it is this order:

1. **Verify the package checksum.** A truncated tarball must never reach the install step.
2. **Back up the database** — before anything is stopped.
   `sqlite3.Connection.backup()` copies `loadsim.db` to `backup-<timestamp>.db` while the service is
   still running (the backup API is safe with a live WAL database), then `PRAGMA quick_check` verifies
   the copy. Any failure exits with **code 15**, the service keeps running, and the installed code is
   untouched.
3. **Keep three backups**, oldest removed: `ls -1t backup-*.db | tail -n +4 | rm`.
4. Stop `loadsimd`, back up the code tree, replace the code, restore local configuration.
5. Re-apply MSR permissions, start the service, wait for `/health`, verify the new code features.
6. On failure, restore the code backup and restart the previous version.

`LOADSIM_NO_BACKUP=1` skips step 2 — only for cases where the database is already backed up elsewhere.
Linux OOM is not a substitute for a backup; do not skip it on a box with 30 days of test data.

> The backup uses `Connection.backup()`, not `VACUUM INTO`. `VACUUM INTO` requires SQLite 3.27+, while
> CentOS 7 and Kylin V10 ship 3.7.17 where it is a syntax error. The `backup()` API has existed since
> 3.7.11.

**Disk space:** a backup takes roughly the size of the database. Check free space in
`/var/lib/loadsim` before upgrading a large instance — a failed backup aborts the upgrade, which is the
intended behaviour but is inconvenient during a change window.

### Rollback

```bash
sudo systemctl stop loadsimd
sudo cp -a "$(ls -1t /var/lib/loadsim/backup-*.db | head -1)" /var/lib/loadsim/loadsim.db
sudo cp -a /usr/lib/loadsim.bak.<timestamp>/* /usr/lib/loadsim/     # code backup made by the script
sudo systemctl start loadsimd
```

The schema only moves forward. A 1.10.0 database opened by 1.9.x works for existing tables
(`self_metrics` is simply ignored), but always prefer restoring the matching backup.

## Retention and disk

`retention_days` (default 30) is enforced by a periodic cleanup that deletes samples, rollups,
frequency rows, unit bins and statistics older than the window, then lets SQLite reuse pages.

Sizing rule of thumb per run: roughly **1 row per 3 s for system metrics**, plus one row per completed
work unit, plus rollup rows at about 6% of the raw volume. A 64-core box under load for 30 days lands in
the low single-digit GiB range; the self-overhead appendix prints the actual growth rate and projects
the retention window.

`loadsim cleanup --dir PATH` clears generated IO test files; `--purge-days N` purges data older than N
days immediately.

## Curves and the 24-period ceiling

Curve granularities are `realtime` (5 min), `1h`, `1d`, `1w`, `whole run`, plus per-period charts in
the report. The report coarsens the period length above **24 periods** by an integer multiple, so a
month of data yields 24 readable sections instead of 700 pages. If you need per-hour detail for a month,
export CSV for the range and chart it externally — the UI will not render it either.

Reading a week of data uses the 3-minute rollup, a month uses the hourly rollup. Both layers are
point-for-point identical to raw samples; the layer is an implementation detail, not a different
measurement.

## Frequency sampling prerequisites

Real frequency requires reading MSR registers. Without that access loadsim falls back to the scaling
driver, then `/proc/cpuinfo` — both of which can report a constant nominal value on servers with the
frequency governor pinned to `performance`, producing a flat line that looks like a failed measurement.

| Requirement | How |
| --- | --- |
| `msr` kernel module loaded | `modprobe msr`, plus `/etc/modules-load.d/loadsim-msr.conf` (installer does this) |
| `/dev/cpu/*/msr` readable by the service | udev rule granting group `msr` read access (installer does this) |
| `CAP_SYS_RAWIO` for the unit | `AmbientCapabilities=CAP_SYS_RAWIO` and `SupplementaryGroups=msr` in the systemd unit |
| Verify | `loadsim freq --count 3` and `loadsim doctor` → "主频实测权限" |

When permissions are fixed while the daemon is running, it switches back to the measured source within
60 seconds — no restart needed. The page and the report always state which source was used.

On virtual machines MSR is usually unavailable; frequency data degrades and says so.

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| Browser cannot reach the host | check `systemctl status loadsimd`, `api.host`, and the firewall (`firewall-cmd --add-port={8088,8443}/tcp` or `ufw allow 8088/tcp`) |
| "Connection is not secure" | use `https://IP:8443/` and import the certificate from `http://IP:8088/loadsim.crt` into the trusted root store; diagnose with `loadsim tls info` |
| "Cannot connect to loadsimd" page banner | service down or port taken; `journalctl -u loadsimd -n 50` |
| Wrong username or password | read `/etc/loadsim/admin-password`, or `sudo loadsim passwd` then restart |
| Too many failed logins | 5 attempts / 5 minutes per IP; wait or check for scanning |
| Service refuses to start, asks for credentials | a non-loopback bind requires a password or token: `sudo loadsim passwd` |
| Actual value stays below target | verify cores/memory/disk capacity, `workers`, `affinity`, cgroup quota; the shortfall classification names the likely cause |
| `IO_DIR_INVALID` | the IO directory must be absolute and outside system paths |
| `EINVAL` with `O_DIRECT` on a 64 KiB-page host | block size is auto-aligned; if it still fails set `direct_io: false` |
| CPU utilisation swings on Kunpeng | `scripts/tune_kunpeng.sh --apply` to pin frequency; check `numa_aware: auto` |
| Utilisation low after pinning | cgroup `cpuset` conflicts with affinity; test with `numa_aware: off` |
| `EXPORT_FAILED` | check free space and export directory permissions |
| Reports missing the overhead appendix on old runs | expected — `self_metrics` only exists for runs after 1.10.0 |

Logs: `/var/log/loadsim/loadsim.log`, `/var/log/loadsim/loadsim-error.log`, `journalctl -u loadsimd -f`.

## Health checks and monitoring

- `GET /api/v1/health` — cheap, uses a separate read-only connection, safe to poll every 30 s.
- `loadsim doctor --json` — machine-readable environment report: architecture, page size, NUMA,
  frequency source, MSR access, disk space, database integrity.
- `GET /api/v1/exports` and `/api/v1/jobs/lanes` — queue depth per lane, useful for spotting a stuck
  export worker.

## Tuning

```yaml
export:
  report_workers: 1        # raise to 2 only if the box has spare cores and you generate reports often
  data_workers: 2          # raise when CSV exports are the bottleneck and the disk is fast
jobs:
  workers: 1
  compare_workers: 1       # keep separate so comparisons never block page operations
```

Both are 1–4. Raising them beyond the number of physical disks or cores in use turns latency into
contention. On a shared test server, leave them at 1.
