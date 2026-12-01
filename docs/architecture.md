# Architecture

loadsim is a single Python process (`loadsimd`) plus worker processes it spawns, a SQLite database,
and static assets for the web console. There is no message broker, no external cache, no build step
for the front end, and no dependency outside the standard library.

```
                    ┌─────────────────────────────────────────────┐
  browser ──HTTPS──▶│ HTTP server (ThreadingHTTPServer)           │
  CLI     ──REST───▶│  auth → role gate → router → handlers        │
                    └───────────────┬─────────────────────────────┘
                                    │
                    ┌───────────────▼─────────────────────────────┐
                    │ Runtime                                      │
                    │  scheduler │ 1 s tick │ sampler │ controller │
                    └───┬───────────────────────┬─────────────────┘
                        │ spawn + control       │ store
        ┌───────────────▼──────────┐   ┌────────▼──────────────────┐
        │ worker processes (per    │   │ SQLite (WAL)              │
        │ task): compute / memory  │   │  samples  3 s             │
        │ / io / network           │   │  rollups  1m / 3m / 1h    │
        └───────────────┬──────────┘   │  work_units, cpu_freq     │
                        │ results      │  unit_bins, stat_buckets  │
                        └─────────────▶│  self_metrics, audit      │
                                       └────────┬──────────────────┘
                                                │
                          ┌─────────────────────▼─────────────────────┐
                          │ ExportService: lane "report" (docx)       │
                          │                lane "data" (csv/xlsx/json)│
                          │ JobManager:    lane "default" / "compare" │
                          └─────────────────────┬─────────────────────┘
                                                │
                                     charts.py rasteriser → PNG → DOCX
```

## Process model

| Component | Role |
| --- | --- |
| `daemon.py` | composition root: config, store, runtime, export service, job manager, HTTP server |
| `runtime.py` | one tick per second: sample, control, adjust, persist; owns run state transitions |
| `engines/` | one module per workload type, all implementing `engines/base.py` |
| `engines/runner.py` | worker entry point: pull a unit, execute, report latency to the shared queue |
| `collector.py` | reads `/proc` for CPU, memory, disk, network, per-process CPU and PSS |
| `control.py` | `PID`, `HybridController`, `StabilityTracker`, tolerance helpers |
| `store.py` | schema, migrations, all SQL, rollups, retention |
| `api.py` | HTTP server, auth, role gate, routing |
| `exporters/` | DOCX / XLSX / CSV / JSON writers plus the queue service |
| `charts.py` | pure-Python rasteriser: ASCII 5×7 + CJK 16×16 glyphs, line and panel charts |
| `webui/` | static console served from the package |

Worker processes are spawned per task and receive their configuration through a serialised payload.
They never touch SQLite directly — results go back over a bounded queue, and the parent process does
all writes. This keeps the database single-writer and makes it impossible for a worker to hold a lock
while blocked on IO.

## Load generation: open loop, with a closed-loop option

**Rate mode (open loop).** A token bucket refills every 10 ms to the configured units/second rate.
Units are dispatched regardless of how long they take; concurrency is capped by `max_in_flight`, and
units beyond the cap are counted as `Dropped`. Each unit has `request_timeout_ms`, after which it is
counted as timed out and abandoned. This measures capacity *at a fixed offered load*, which is the
only way to get comparable numbers across runs.

The rate is deliberately **not** closed-loop. A controller that lowers the offered load when the
machine slows down destroys the very signal being measured, and makes two runs incomparable. Instead,
`StabilityTracker` declares steady state only after the measured value stays inside tolerance for
`settle_sec` (CPU ±5 points, memory `max(5%, 64 MiB)`, IO and network ±10%), and
`classify_shortfall()` produces the human-readable reason when a target cannot be reached (too few
cores, cgroup quota, page cache, disk saturation, link bandwidth).

`control.py` also contains a `HybridController` (proportional coarse stage + PID fine stage,
anti-windup) that is retained for tooling but is **not** wired into the engines; `cpu_util_percent` in
a scenario is converted to a rate at validation time and is no longer a control variable. Safety
ceilings (`safety.max_cpu_percent`, `max_memory_mib`) clamp configurations that would exceed the
declared envelope.

## Measurement path

A single runtime thread ticks once per second:

1. Read counters from `/proc` (CPU jiffies, memory info, diskstats, netdev) and from the process tree
   (per-process CPU time and PSS for attribution).
2. Drain the worker result queue; compute per-task throughput, in-flight, dropped, timeouts and
   latency percentiles.
3. Apply the controller, push new rates to workers if the target changed.
4. Append samples to an in-memory buffer.

Every third tick the buffer is written to `samples` (3-second cadence), and the same transaction
maintains the rollup layers. Latency uses `time.monotonic()` throughout, so NTP steps cannot produce
negative or inflated values.

**Frequency.** With MSR access, `(ΔAPERF / ΔMPERF) × base_frequency` gives the real core frequency,
including turbo and down-clocking. The fallback order is MSR → scaling driver → `/proc/cpuinfo`, and
the chosen source is recorded and printed. A "constant source" detector flags data that never changes
so a flat line is never presented as a measurement.

**Resource attribution.** For each resource, load and non-load are computed separately:

| Resource | "Simulated load" | "Other" |
| --- | --- | --- |
| CPU | process-tree CPU time ÷ elapsed | total − load |
| Memory | process-tree PSS | total used − load |
| Disk | write/read bytes issued by load, apportioned by busy time | busy time − load |
| Network | measured throughput ÷ link bandwidth | total − load |

## Storage

SQLite in WAL mode, `synchronous=NORMAL`. Schema version 2.

| Table | Contents | Growth control |
| --- | --- | --- |
| `runs`, `tasks`, `segments`, `scenarios` | metadata | bounded by retention |
| `samples` | system metrics every 3 s per run | retention window |
| `metric_rollups` | 1 min / 3 min / 1 h aggregates keyed by watermark | pruned with samples |
| `work_units` | per-unit latency records used for percentiles | sampled / capped |
| `cpu_freq` | frequency every 5 s, per core when enabled | retention window |
| `unit_bins` | 5-minute completed-unit counts per task and type | retention window |
| `stat_buckets` | pre-aggregated statistics per metric and period | retention window |
| `self_metrics` | one row per 60 s: write latency, rows/s, CPU, RSS, pids, db size | retention window |
| `exports`, `events`, `audit` | task queue, event log, audit trail | records capped |

Migrations run on start; `schema_version` is bumped inside a transaction. A database created by an
older version is upgraded in place — nothing is dropped, and columns added later are `NULL`-tolerant
so old rows still render (a run without `self_metrics` simply gets the short form of the report appendix).

**Why rollups.** A 30-million-row history cannot be charted from raw samples — the query alone would
take seconds and the point count would be unrenderable. Each level is stored as a watermark-keyed
aggregate whose partial cells are filled from the raw table, so a curve read from the 1-minute layer is
point-for-point identical to one computed from raw samples. Selecting a layer is a function of the span
(≤1 h → raw, ≤1 day → 1 min, ≤1 week → 3 min, longer → 1 h).

## Concurrency and queueing

| Lane set | Lanes | Config | Why |
| --- | --- | --- | --- |
| `ExportService` | `report` (docx), `data` (csv/xlsx/json) | `export.report_workers`, `export.data_workers` (1–4, default 1) | a report is CPU-bound and slow; a CSV is IO-bound. Sharing one worker means a 1M-row export delays every report behind it |
| `JobManager` | `default`, `compare` | `jobs.workers`, `jobs.compare_workers` (1–4, default 1) | a multi-period comparison can run for a minute; it must not block page operations |

Claiming a task is atomic: the worker takes the mutex, selects the oldest `queued` row for its lane,
and sets it to `running` inside the same critical section. `_run_task` therefore never sets state —
this removes the classic double-claim race where two workers both see `queued`.

Reads use a separate read-only connection pool so a slow analytical query cannot block health checks
or the write path.

## Charts

`charts.py` draws directly into an RGB buffer and writes PNG with `zlib` — no Pillow, no matplotlib, no
font files. Text is composed from two glyph sets: ASCII 5×7 scaled by an integer factor, and CJK 16×16
from a generated subset (`cnfont_data.py`, 691 glyphs, 54,917 bytes). Real advance widths are measured
per glyph, so mixed Chinese/English text lays out without overlap; titles containing CJK drop one size
step and are emboldened by re-drawing offset by one pixel.

The subset is produced at development time by `tools/make_cnfont.py`, which renders with Pillow and a
system CJK font, normalises each glyph's ink box, and emits the table. Missing glyphs fall back to `?`
rather than a blank space, so a gap is visible during review instead of silently absent.

## Upgrade path

`upgrade.sh` performs, in order:

1. Verify the package checksum.
2. Create `code_backup` of the installed tree.
3. **Back up the database** with `sqlite3.Connection.backup()` to `/var/lib/loadsim/backup-<ts>.db`,
   then `PRAGMA quick_check`. Any failure exits with code 15 *before* the service is stopped.
4. Stop `loadsimd`, replace code, restore configuration, apply MSR permissions.
5. Start the service, wait for `/health`, verify code features.
6. On failure, roll back the code and restart the previous version.

The backup uses the online backup API rather than `VACUUM INTO` because the latter requires SQLite
3.27+, while CentOS 7 and Kylin V10 ship 3.7.17.
