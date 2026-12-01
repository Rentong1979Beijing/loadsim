# REST API

Base path `/api/v1`. Requests and responses are JSON (`Content-Type: application/json`).
The same API serves the web console and the `loadsim` CLI.

```bash
curl -k -c /tmp/c.txt -X POST https://HOST:8443/api/v1/auth/login \
     -H 'Content-Type: application/json' \
     -d '{"username":"admin","password":"..."}'

curl -k -b /tmp/c.txt https://HOST:8443/api/v1/health
```

## Authentication

Three ways in, in order of precedence:

| Method | Header | Notes |
| --- | --- | --- |
| Session cookie | `Cookie: loadsim_sid=...` | set by `/auth/login`; `HttpOnly`, `SameSite=Strict`, TTL `api.session_ttl_min` (default 480) |
| API token | `Authorization: Bearer <api.token>` | static token from `loadsim.yaml`; not rate limited, not subject to roles |
| Local request | — | when `api.host` is loopback and no credentials are configured (development only) |

State-changing requests made with a session cookie also require the CSRF token returned by
`/auth/login` in the `X-CSRF-Token` header. Cross-site `Origin` values are rejected.

Failed logins are rate limited per source IP (5 attempts / 5 minutes).

### Roles

| Role | Read | Write (start/stop/create/export/template/users) |
| --- | --- | --- |
| `admin` | yes | yes, plus user management |
| `operator` | yes | yes |
| `viewer` | yes | **no** — rejected with `403 PERMISSION_DENIED` in the request handler |

`POST /auth/logout` and `POST /auth/password` are exempt from the write check so a read-only account
can still end its own session and change its own password. Tokens bypass role checks entirely —
treat `api.token` as an admin credential.

## Endpoints

### Service

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | liveness, database size, retention, uptime |
| `GET` | `/version` | package and API version |
| `GET` | `/system` | platform profile, CPU topology, page size, NUMA, frequency source |
| `GET` | `/system/live` | current CPU / memory / disk / network with load-vs-other attribution |
| `GET` | `/tls` | certificate state, SAN list, fingerprint |
| `GET` | `/templates` | built-in scenario templates |

### Auth and users

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/auth/login` | `{username, password}` → session cookie + CSRF token + role |
| `POST` | `/auth/logout` | end session |
| `GET` | `/auth/status` | current session, role, allowed networks |
| `GET` | `/auth/me` | current user record |
| `POST` | `/auth/password` | change own password |
| `GET/POST/PUT/DELETE` | `/users[/{id}]` | user management (admin only) |

### Runs

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/runs?limit=N` | run list with status, scenario, start/end |
| `POST` | `/runs` | create a run from a scenario body or `{scenario_id}` |
| `GET` | `/runs/{id}` | run detail, tasks, targets and actuals |
| `DELETE` | `/runs/{id}` | delete a run and its samples |
| `POST` | `/runs/{id}/start\|stop\|pause\|resume` | lifecycle |
| `POST` | `/runs/{id}/targets` | retune at runtime: `{"tasks":[{"task_id":"cpu-1","target":{"cpu_util_percent":70}}]}` |
| `GET` | `/runs/{id}/tasks` | per-task target, actual, workers, state |
| `GET` | `/runs/{id}/samples` | raw samples, `from`/`to`/`metric`/`limit` |
| `GET` | `/runs/{id}/series` | downsampled series for charts (`granularity`, `metrics`) |
| `GET` | `/runs/{id}/utilization` | resource utilisation, three series per resource (load / other / total) |
| `GET` | `/runs/{id}/freq` | frequency series, optionally per core |
| `GET` | `/runs/{id}/workunits` | unit-level statistics by type |
| `GET` | `/runs/{id}/stats` | period statistics (`period`, `from`, `to`) |
| `GET` | `/runs/{id}/events` | run event log |
| `GET` | `/runs/{id}/unit-count` | completed unit counts for 5m / 1h / 12h / 24h / 1w / custom |
| `GET` | `/runs/active` | currently running runs |

### Segments and comparison

| Method | Path | Purpose |
| --- | --- | --- |
| `GET/POST` | `/runs/{id}/segments` | list / add a comparison segment |
| `DELETE` | `/segments/{sid}` | remove a segment |
| `GET` | `/runs/{id}/compare` | synchronous comparison (small ranges only) |
| `POST` | `/runs/{id}/compare` | asynchronous comparison → `{job_id}` |

### Exports

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/exports` | both lanes: concurrency and queue depth |
| `POST` | `/runs/{id}/exports` | `{"formats":["csv","xlsx","docx","json"], "sections":[...], "template":{...}}` → `{export_id}` |
| `GET` | `/runs/{id}/exports` | exports for a run |
| `GET` | `/exports/{id}` | status, stage, progress, error, file name, size |
| `GET` | `/exports/{id}/download` | stream the file |
| `POST` | `/exports/{id}/resume\|stop` | continue an interrupted export, or stop a running one |
| `DELETE` | `/exports/{id}` | delete the record and file |

`docx` is routed to the **report** lane, `csv`/`xlsx`/`json` to the **data** lane, so a large export
never delays a report.

### Jobs

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/jobs?run_id=...&limit=N` | job list plus lane status |
| `GET` | `/jobs/lanes` | `default` and `compare` lanes: workers, queue depth, running |
| `GET` | `/jobs/{id}` | job detail, stage, percentage |
| `POST` | `/jobs/{id}/stop` | cancel |

### Report template

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/report/template` | effective template (saved merged over defaults) |
| `PUT` | `/report/template` | save (validated; invalid values are coerced and reported in `issues`) |
| `DELETE` | `/report/template` | restore defaults |

## Errors

Errors return a JSON body with `code`, `message`, and optional `field` / `detail`:

```json
{"code": "RUN_STATE_INVALID", "message": "运行 srv-perf-001 当前状态为 stopped，不能暂停"}
```

| Code | HTTP | Meaning |
| --- | --- | --- |
| `AUTH_REQUIRED` | 401 | no or expired session/token |
| `PERMISSION_DENIED` | 403 | role does not allow this write |
| `CFG_VALIDATION_FAILED` | 400 | scenario failed validation (`detail` lists issues) |
| `CFG_PARSE_FAILED` | 400 | YAML/JSON syntax error |
| `RUN_NOT_FOUND` | 404 | unknown run id |
| `RUN_STATE_INVALID` | 409 | illegal lifecycle transition |
| `IO_DIR_INVALID` | 400 | IO test directory is unsafe or not absolute |
| `RESOURCE_LIMIT_EXCEEDED` | 429 | too many concurrent exports/jobs |
| `EXPORT_FAILED` | 500 | export worker failed (see `detail`) |
| `TARGET_UNREACHABLE` | 502 | the target host did not answer |
| `INTERNAL_ERROR` | 500 | unexpected server error, see the log |

The full mapping lives in `loadsim/errors.py`.

## Conventions

- Timestamps are epoch seconds (`ts_unix`) plus an ISO string in the run's scenario timezone
  (`ts`). Charts and reports use the timezone-labelled form.
- Percentages are `0`–`100` floats, not fractions.
- Units: latency in seconds, memory in MiB, IO in KiB/s and IOPS, network in Mbit/s.
- Lists are capped (`limit`, default 20–500 depending on endpoint); use `from`/`to` to page.
