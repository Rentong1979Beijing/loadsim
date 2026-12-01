# Scenario reference

A scenario is one YAML or JSON file describing a run: which workloads, at what rate, on what
schedule, with which safety limits. `loadsim validate -f FILE` checks it without producing load;
the same validator runs on `POST /api/v1/runs`, so an invalid field is rejected before anything starts.

Eight ready-to-run examples live in [`../examples/`](../examples/).

## Top level

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `scenario_id` | string | required | unique key, also used in export file names |
| `name` | string | `""` | human-readable title |
| `timezone` | string | host timezone | IANA name (`Asia/Shanghai`); every timestamp in the UI and report is rendered in it |
| `host_id` | string | `""` | label for the machine under test |
| `sample_interval_sec` | int | `1` | counter sampling period |
| `control_interval_sec` | int | `5` | how often targets are re-evaluated against measurements |
| `aggregate_interval_sec` | int | `60` | bucket size for `stat_buckets` |
| `retention_days` | int | `30` | data retention for this run |

## `schedule`

| Mode | Fields |
| --- | --- |
| `always` | none — runs until stopped |
| `absolute` | `start_time`, `end_time` (ISO 8601, local to `timezone`) |
| `recurring_weekly` | `days` (`Mon`…`Sun`), `start_time`, `end_time` (`"HH:MM"`), `cross_midnight`, `tick_sec` |

With `cross_midnight: true`, a window such as `22:00–06:00` spans two calendar days and is evaluated
as one interval, not two.

## `safety`

| Field | Default | Meaning |
| --- | --- | --- |
| `max_cpu_percent` | `90` | validation fails if any task's configured rate would exceed this |
| `max_memory_mib` | `0` (off) | hard ceiling for memory footprint |
| `allow_remote_network` | `false` | network tasks must confirm explicitly before hitting a remote host |

## `export`

| Field | Default | Meaning |
| --- | --- | --- |
| `formats` | `[csv]` | `csv`, `xlsx`, `docx`, `json` |
| `auto_export` | `false` | export automatically when the run stops |

## `tasks[]`

Common fields, all types:

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `task_id` | string | required | unique within the scenario |
| `type` | enum | required | `compute`, `memory`, `io`, `network` |
| `enabled` | bool | `true` | disabled tasks are validated but not started |
| `target` | map | required | see per-type tables |
| `work_unit` | map | per type | the fixed cost of one unit |
| `control` | map | `period_sec: 5`, `tolerance: 10`, `settle_sec: 60` | steady-state judgement |

### `target` — common

| Field | Range | Default | Meaning |
| --- | --- | --- | --- |
| `unit_rate` | > 0 | required | **units offered per second** (the hard target) |
| `ramp_sec` | ≥ 0 | `300` | linear ramp from zero to `unit_rate` |
| `workers` | 0–1024 | `0` | worker processes; `0` = one per core (compute) or a type default |
| `max_in_flight` | ≥ 1 | `64` | concurrency ceiling; beyond it units are counted as `Dropped` |
| `request_timeout_ms` | 10–3600000 | `30000` | per-unit timeout |

### `compute`

| Field | Default | Meaning |
| --- | --- | --- |
| `mode` | `mixed` | integer / float / mixed arithmetic in the unit |
| `threads` | `1` | execution threads per worker process |
| `shards` | `0` | intra-unit shards; `0` = automatic when a single worker exists |
| `spread_cores` | `true` | let the OS spread workers |
| `affinity` | `[]` | explicit CPU list, e.g. `[0,1,2,3]` |
| `cpu_util_percent` | — | **legacy**; converted to a rate at validation, not a control variable |
| `work_unit.unit_ops` | `1000000` | multiply-accumulate iterations per unit |

### `memory`

| Field | Default | Meaning |
| --- | --- | --- |
| `block_kib` | `64` | working-set block size |
| `concurrency` | `1` | parallel traversal threads |
| `access_mode` | `sequential` | `sequential` / `random` |
| `work_unit.unit_bytes` | `209715200` | bytes touched per unit (200 MiB) |

### `io`

| Field | Default | Meaning |
| --- | --- | --- |
| `directory` | `/var/lib/loadsim/iotest` | **must be absolute and outside system directories** |
| `pattern` | `random` | `random` / `sequential` |
| `block_kib` | `4` | block size; raised automatically on 64 KiB-page systems |
| `read_write_ratio` | `"0:100"` | e.g. `"70:30"` |
| `fsync_ratio` | `0` | fraction of writes forced to disk |
| `direct_io` | `false` | `O_DIRECT` |
| `file_size_mib` | `1024` | size of each test file |
| `concurrency` | `4` | in-flight IO operations |
| `work_unit.unit_ops` | `1000` | operations per unit |

`safety.cleanup: true` under a task deletes the generated test files when the run stops.

### `network`

| Field | Default | Meaning |
| --- | --- | --- |
| `protocol` | `http` | `http` only |
| `role` | required | `client` (generates load) or `server` (answers) |
| `remote_host`, `remote_port` | — | target for `client` |
| `bind_host` | `0.0.0.0` | listen address for `server` |
| `request_bytes`, `response_bytes` | `8192` / `32768` | payload sizes |
| `connections` | `8` | keep-alive connections |
| `path` | `/` | request path |
| `work_unit.unit_reqs` | `2000` | requests per unit |

A `server` task has no `unit_rate`: it answers whatever arrives and counts one unit per 2000
responses, so client and server report the same unit semantics.

> Remote targets require `safety.allow_remote_network: true`. The API returns `CONFIRM_REQUIRED`
> otherwise, so a typo cannot flood an unrelated host.

## `control`

| Field | Default | Meaning |
| --- | --- | --- |
| `period_sec` | `5` | comparison window |
| `tolerance` | `10` | percentage tolerance (CPU uses a ±5-point absolute band) |
| `settle_sec` | `60` | how long the value must stay in band before steady state is declared |

## Validation

`loadsim validate` and `POST /api/v1/runs` share one validator (`loadsim/config.py`). It returns every
problem at once, with a path and a hint:

```json
{
  "code": "CFG_VALIDATION_FAILED",
  "message": "场景配置校验失败：2 处问题",
  "detail": [
    {"path": "tasks[1].target.directory", "message": "必须是绝对路径"},
    {"path": "tasks[0].target.unit_rate", "message": "取值应在 0.001 ~ 1000000 之间"}
  ]
}
```

Defaults are filled in before execution, so a minimal file with only `scenario_id`, `schedule` and one
task is valid.
