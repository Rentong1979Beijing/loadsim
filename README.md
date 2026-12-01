<div align="center">

<img src="docs/assets/banner.svg" alt="loadsim — server load simulation and performance recording" width="100%">

# loadsim

**Server load simulation and performance recording, in one zero-dependency Python tool.**
Point it at a bare-metal server, get a defensible report out.

[![CI](https://github.com/Rentong1979Beijing/loadsim/actions/workflows/ci.yml/badge.svg)](https://github.com/Rentong1979Beijing/loadsim/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.8%2B-blue.svg)](https://www.python.org/)
[![Tests](https://img.shields.io/badge/tests-357%20passed-brightgreen.svg)](tests/)
[![Dependencies](https://img.shields.io/badge/dependencies-none-success.svg)](#why-another-load-generator)
[![Platform](https://img.shields.io/badge/platform-x86__64%20%7C%20aarch64-lightgrey.svg)](#platform-support)
[![Offline](https://img.shields.io/badge/install-fully%20offline-informational.svg)](#quick-start)

[English](README.md) | [简体中文](README.zh-CN.md)

</div>

---

## Why another load generator?

`stress-ng`, `sysbench`, `fio` and `wrk` each answer one question: *how fast is this box?*
But when you have to **accept** a server — or prove a regression to someone who was not in the room —
you need four things those tools do not give you together:

| | `stress-ng` / `sysbench` / `fio` / `wrk` | **loadsim** |
| --- | --- | --- |
| Workload types | one per tool | **compute + memory + IO + network in one run** |
| Load shape | "as fast as it goes" | **fixed rate you specify**, held by a closed loop |
| Attribution — who used the CPU? | no | **simulated load vs. everything else**, measured separately |
| Stored time series | no (stdout only) | 3 s samples, rolled up to 1 min / 3 min / 1 h |
| Deliverable | numbers in a terminal | **DOCX report with charts, tables and a conclusion** |
| Install on an air-gapped box | needs build deps | **untar, `./install.sh`, done — stdlib only** |

loadsim is built for the boring, high-stakes case: a rack of new servers, no internet,
a change window at 2 a.m., and an acceptance document that has to survive review six months later.

## Features

**Load**
- Four workload types — compute, memory, IO, network — mixed in a single run, each with its own rate.
- **Open-loop fixed rate** with a token bucket: the target is units/second, not "run flat out". If the machine slows down, the rate does not sag; in-flight count, latency and timeouts rise instead — which is what you actually want to measure.
- **Steady-state declaration with explicit tolerances**: a target counts as met only after the measured value stays inside tolerance for `settle_sec` (CPU ±5 points, memory `max(5%, 64 MiB)`, IO and network ±10%). Shortfalls are classified (too few cores, cgroup quota, page cache, disk saturation, link bandwidth) instead of reported as a bare number.
- Safety ceilings (`safety.max_cpu_percent`, `max_memory_mib`) clamp any rate that would exceed the configured envelope.
- Per-task worker processes, optional NUMA-aware pinning, CPU affinity, `O_DIRECT` IO with automatic block alignment.
- Ramp-up, weekday/weekend windows, and absolute or recurring schedules (including windows that cross midnight).

**Measurement**
- Real CPU frequency from **MSR `IA32_APERF`/`IA32_MPERF` deltas** — not the `cpuinfo` value that sits at nominal forever on servers without a scaling driver. Falls back in a documented order (MSR → scaling driver → cpuinfo) and says which source it used.
- **Resource attribution**: CPU, memory, disk and network are split into *this tool's load* vs. *everything else*, so "50% CPU but the load was only 5 units/s" stops being a mystery.
- Unit-level latency (mean / P50 / P90 / P95 / P99 / max), throughput, in-flight, dropped and timed-out counts, sampled every second and stored every 3 s.
- Three-level rollups (1 min / 3 min / 1 h) so a 30-million-row history still draws a 1-week curve in **0.27 s**.

**Output**
- Web console (no plugins, no CDN, works in an isolated network) for create / start / pause / stop, live tuning, curves, comparison and export.
- **DOCX report**: cover, hardware and platform, configuration, per-section statistics, frequency analysis, frequency-vs-latency correlation, per-period curves, and a **self-overhead appendix** that answers "is the measurement tool itself the bottleneck?".
- Charts are rendered as **16×16 bitmap glyphs inside a 691-character Chinese font subset** — a self-contained rasteriser with no font files, no Cairo, no matplotlib. Reports come out in Chinese on a minimal install, offline.
- CSV (Excel-friendly BOM), XLSX (6 sheets), JSON, DOCX.

**Operations**
- Authentication on by default (PBKDF2-HMAC-SHA256, 200k iterations), session cookies, CSRF tokens, per-IP login rate limiting, network allow-list, audit log, and role-based write gating enforced **server-side** on every route.
- HTTPS with a self-signed certificate whose SAN covers the host IP, plus a plain HTTP port for REST clients and certificate download.
- Upgrade script **backs up the SQLite database before it stops anything** (`conn.backup` + `PRAGMA quick_check`), aborts if the backup is not verifiable, and keeps the last three copies. A failed upgrade leaves the running service untouched.
- Bounded disk usage: retention window, rollup pruning, streaming export with keyset pagination.

## Screenshots

| Overview — live system metrics, attribution, recent runs | Run control — tasks, tuning, live curves |
| --- | --- |
| ![overview](screenshots/02-overview.png) | ![run control](screenshots/03-control.png) |
| **Wizard — pick types, get calibrated suggestions** | **Reports — sections, per-period curves, DOCX export** |
| ![wizard](screenshots/05-wizard-filled.png) | ![reports](screenshots/08-reports.png) |
| **Live curve with hover readout** | **Segment comparison** |
| ![curve](screenshots/11-curve-hover.png) | ![compare](screenshots/15-segment-compare.png) |

More in [`screenshots/`](screenshots/).

## What the report looks like

This is one period out of a real report — every label, legend and axis is rendered by the in-process
bitmap rasteriser, with no font installed on the machine that produced it:

<img src="docs/assets/report-chart.png" alt="Report chart with Chinese labels: CPU, CPU frequency, memory, disk, network, unit throughput, unit latency" width="720">

## Quick start

Requirements: Linux (RHEL/CentOS 7.6+, openEuler, Kylin V10, Ubuntu 18.04+, Debian 10+), Python 3.8+, root to install.
Nothing else — no pip, no compiler, no runtime dependency outside the standard library.

```bash
git clone https://github.com/Rentong1979Beijing/loadsim.git
cd loadsim
sudo ./install.sh                  # listens on 0.0.0.0:8088, generates an admin password
loadsim doctor                     # environment self-check; 0 failures means go
sudo systemctl start loadsimd
```

The installer prints the LAN URL; open it from any machine in the same network:

```
  Browser:  https://192.168.1.20:8443/
  User:     admin
  Password: see /etc/loadsim/admin-password
```

Or drive it entirely from the CLI:

```bash
loadsim validate -f examples/scenario_mixed.yaml          # parse and check, no load
loadsim run -f examples/scenario_mixed.yaml --note baseline
loadsim status --detail                                   # target vs. actual per task
loadsim export --run srv-perf-001 --format csv xlsx docx
loadsim stop srv-perf-001
```

No git and no internet on the target? Ship `loadsim-<ver>.tar.gz` (built with `packaging/build_dist.sh`)
or the `noarch` RPM (`packaging/build_rpm.sh`), copy it over, `tar -xzf && sudo ./install.sh`.

## The four workload types

Each unit of work is deliberately large enough to be measurable and small enough to be schedulable —
the point is a *stable* unit cost, not a micro-benchmark.

| Type | One unit is | Typical target |
| --- | --- | --- |
| `compute` | 1M modular multiply-accumulate iterations, integer + float, with an anti-optimisation write-back, shardable across cores | `cpu_util_percent: 50–90`, `workers: N` |
| `memory` | one full sequential read+write sweep of a 100 MiB block | `mem_target_mib`, access pattern |
| `io` | 1000 × 4 KiB random writes (or `O_DIRECT`, page-aligned) | `iops`, `bandwidth_mbps` |
| `network` | one complete HTTP GET (8 KiB request / 32 KiB response, keep-alive) | `requests_per_sec`, or units/s where 1 unit = 2000 requests |

Everything is rate-based and integer-counted, so "20 units/s" means 20 completed units per second —
comparable across runs, architectures and kernel versions, which is exactly what an acceptance report needs.

### Why the rate is open-loop

`unit_rate` is the number of units **offered** per second, dispatched on a 10 ms token bucket. loadsim
does not "run as fast as it can" and then report an average. If the machine slows down, the rate holds
and the degradation shows up where it matters: latency, in-flight count, dropped units, timeouts.

That is the only way two runs are comparable — across firmware updates, kernel versions, or an
x86_64 baseline and an aarch64 candidate. A closed-loop "hold CPU at 70%" controller would silently
lower the offered load whenever the machine got slower, which is precisely the signal you are trying
to measure.

`max_in_flight` caps concurrency (excess is counted as `Dropped`), `request_timeout_ms` bounds each
unit, and `safety.max_cpu_percent` stops a configuration that would push the box past its envelope.

> `cpu_util_percent` is still accepted for backwards compatibility, but it only converts to a rate at
> validation time — it is no longer a control variable.

## Scenario file

One YAML or JSON file describes the whole run. Eight ready-made examples live in [`examples/`](examples/).

```yaml
scenario_id: demo-min
name: "Minimal example"
timezone: Asia/Shanghai
schedule:
  mode: always

tasks:
  - task_id: cpu-1
    type: compute
    target:
      unit_rate: 4          # 4 compute units per second
      workers: 4            # 0 = one worker per core
      max_in_flight: 64
      request_timeout_ms: 60000
    work_unit:
      unit_ops: 1000000     # 1M multiply-accumulate iterations

  - task_id: net-1
    type: network
    target:
      protocol: http
      role: client
      remote_host: 127.0.0.1
      remote_port: 9000
      unit_rate: 2          # 1 unit = 2000 HTTP requests, so 4000 req/s
    work_unit:
      unit_reqs: 2000
```

Steady state is declared only when the measured value stays inside tolerance for `settle_sec`
(default 60 s): CPU ±5 points, memory `max(5%, 64 MiB)`, IO and network ±10%.

## Web console

Four tabs, all served from the daemon itself:

| Tab | What it does |
| --- | --- |
| **Overview** | live CPU / memory / disk / network with load-vs-other attribution, one-click start, recent runs |
| **Run control** | create from template / library / YAML, start / pause / resume / stop, drag sliders to retune live, live curves, segment comparison |
| **Records & reports** | per-run statistics, CSV / XLSX / DOCX export, report template, event and audit log |
| **System & access** | platform info, LAN address, session state, network allow-list, password change, storage usage |

Multiple operators can open the console at once; every mutation lands in the audit table.
`viewer` accounts are read-only **enforced in the request handler**, not merely hidden in the UI.

## Reports

A DOCX report is assembled from selectable sections and configurable template fields:

- Cover — organisation, document number, logo, prepared / reviewed / approved
- Hardware and platform, frequency source and calibration, scenario configuration
- Per-section statistics and **per-period curves** (1 h / 12 h / 24 h / 1 week, auto-coarsened above 24 sections)
- CPU frequency trend, frequency-vs-latency correlation (Pearson, +100 MHz sensitivity, quartile comparison)
- **Self-overhead appendix** — batch write latency and its share of the sampling period, rows/s ingested,
  this tool's CPU and RSS, process count, database size, and the resulting disk-usage projection
- Up to eight free-text blocks, attachable to the cover, after any section, or at the end

Everything is timezone-normalised to the run's scenario timezone and printed with an explicit UTC offset,
so a report can never disagree with the page it came from by eight hours.

## Architecture

```mermaid
flowchart LR
    B[Browser] -->|HTTPS 8443 / REST| API[HTTP API + auth + roles]
    CLI[loadsim CLI] --> API
    API --> RT[Runtime / scheduler]
    RT -->|rate + control| W1[worker process]
    RT --> W2[worker process]
    RT --> Wn[worker process ...]
    W1 --> Q[(shared queue)]
    W2 --> Q
    Wn --> Q
    RT -->|sample 1 s / store 3 s| DB[(SQLite WAL)]
    DB --> RU[rollups 1 min / 3 min / 1 h]
    DB --> EX[export lanes: report | data]
    RU --> CH[chart renderer: ASCII 5x7 + CJK 16x16]
    EX --> CH
    CH --> DOCX[DOCX / CSV / XLSX / JSON]
```

- Daemon (`loadsimd`) owns scheduling, sampling, control and storage; workers only execute units and report back.
- Controller is proportional + PID with anti-windup and a warm-up window, so a cold start does not collapse the control variable.
- Unit latency uses a monotonic clock, immune to NTP steps.
- Two independent export lanes (report / data) and two job lanes (default / compare) so a large CSV export cannot starve a report, and a multi-period comparison cannot block the UI.
- SQLite in WAL mode, `schema_version` migrations on start, crash recovery of unfinished runs.

## Performance

Measured on a 64-core x86_64 server, 30 million stored samples, single node:

| Operation | Result |
| --- | --- |
| Health check on a 30M-row database | 2–4 ms |
| 1-week curve, 7 zoom levels | 0.002 – 0.31 s |
| Backfill of 16.5M rows into rollups (first start after upgrade) | ~2 min, resumable |
| DOCX report, 26 h / 8 sections / 13 periods | 6.0 s, 439 KiB, 46 tables, 36 charts |
| CSV export, 1M rows | ~47 s (keyset pagination, streaming) |
| Self-overhead: batch write | 3.9 ms per batch = **0.08%** of a 5 s sampling period |

## Platform support

| | x86_64 | aarch64 (Kunpeng 920 / Phytium) |
| --- | --- | --- |
| Profile detection | `generic_x86_64` | `kunpeng920` (implementer `0x48`, part `0xd01`) |
| NUMA pinning | off by default | round-robin across nodes when partially populated |
| Compute unit | calibrated at start-up to ~20 ms | same, no manual `iterations` |
| IO alignment | 4 KiB | follows page size (4 KiB / 64 KiB), `O_DIRECT` block size raised automatically |
| Frequency source | MSR → scaling driver → cpuinfo | same |

Same code, same scenario files, both architectures. `scripts/tune_kunpeng.sh` prints (and optionally applies)
the usual tuning: fixed frequency, THP, no automatic NUMA balancing.

## Documentation

| Document | Contents |
| --- | --- |
| [`docs/architecture.md`](docs/architecture.md) | process model, control loop, storage schema, rollups, export lanes |
| [`docs/api.md`](docs/api.md) | REST surface, auth, roles, error codes |
| [`docs/scenarios.md`](docs/scenarios.md) | every scenario field, defaults, tolerances |
| [`docs/reporting.md`](docs/reporting.md) | report sections, template config, self-overhead appendix |
| [`docs/operations.md`](docs/operations.md) | install, upgrade, backup/rollback, retention, troubleshooting |
| [`CHANGELOG.md`](CHANGELOG.md) | release history |
| Release assets | formal SRS, design and operations manuals as DOCX/PDF (Chinese) |

## Development

```bash
python3 -m unittest discover -s tests -q          # 357 tests (skips 3 when OpenSSL is absent)
python3 tools/e2e_demo.py --duration 180 --out ./samples   # end-to-end demo, writes samples
python3 tools/make_cnfont.py                      # regenerate the CJK bitmap font subset
```

The test suite covers the control loop, storage and rollups, export lanes, auth and role gating,
report templating, the chart rasteriser, upgrade and health-check logic. No network access required.

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

## License

Apache License 2.0 — see [LICENSE](LICENSE). Copyright © 2026 Rentong (任彤).

<div align="center">
<sub>Built for acceptance testing on air-gapped, mixed-architecture server fleets.</sub>
</div>
