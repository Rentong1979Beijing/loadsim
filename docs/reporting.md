# Reports

`loadsim` produces a DOCX report rather than a screenshot of a dashboard. The reason is practical:
a dashboard answers "what is happening now", a report has to answer "what did we measure, under what
conditions, and why should you believe it" — six months later, to someone who was not in the room.

## Sections

Sections are opt-in. The order below is fixed; anything unchecked is skipped (and its attached text
blocks are skipped with it).

| Key | Title | Contents |
| --- | --- | --- |
| `hardware` | 本服务器主要配置情况 — *server configuration* | CPU model, cores, NUMA, memory, disks, OS, kernel, page size, frequency source |
| `config` | 本次模拟负载的配置详情 — *scenario configuration* | every task: type, rate, workers, unit cost, control settings |
| `periods` | 分时段业务表现与 CPU 运行主频 — *per-period performance and frequency* | full-interval summary, then one table + one chart per unit period |
| `freq_stats` | 设备 CPU 主频变化情况统计分析 — *frequency statistics* | mean / min / max / σ / P5-P50-P95, full-vs-low time share, per-core breakdown, trend |
| `freq_corr` | 业务单元平均完成耗时与 CPU 主频关联性分析 — *frequency vs. latency* | Pearson per minute slice, sensitivity per +100 MHz, quartile comparison, scatter with fitted line |
| `curves_live` | 实时曲线（运行控制 / 测试向导） — *metric curves* | every metric visible in the console, grouped by resource, with a statistics table |
| `curves_res` | 资源利用率实时曲线（概览） — *resource utilisation* | four panels, three series each (load / other / total) |
| `overhead` | 附录：测试软件自身开销与数据规模 — *self-overhead appendix* | see below |

**Period length.** `1h` / `12h` / `24h` / `1w`. Above 24 periods the length is coarsened by an integer
multiple (1→2→3→4→6→8→12→24) so a month of data cannot produce a several-hundred-page document.
Each period header, table caption and figure caption prints the real start and end of that period, to
the second — never the nominal grid.

**Timezone.** Every timestamp — report generation, statistics interval, task start/end, axis ticks —
is converted through the run's scenario timezone and printed with an explicit UTC offset on the cover,
e.g. `时间标准：Asia/Shanghai（UTC+08:00）`. This is why the report and the page can no longer disagree
by eight hours.

**Empty periods** produce a single explanatory line, not an empty table and a blank chart.

## Template

The template is stored as `<data_dir>/report_template.json` (not in the database, not in YAML), so
editing it does not require a restart and it travels with the data directory. Manage it from the
console (**Records & reports → Report template**) or via `GET/PUT/DELETE /api/v1/report/template`.

```json
{
  "sections": ["hardware", "config", "periods", "overhead"],
  "period": "1h",
  "freq": {"per_core": false, "normalized": false},
  "cover": {
    "org": "Example Telecom Co., Ltd.",
    "doc_no": "LS-2026-011",
    "logo": "/var/lib/loadsim/logo.png",
    "prepared_by": "Zhang San",
    "reviewed_by": "Li Si",
    "approved_by": "Wang Wu"
  },
  "blocks": [
    {"title": "测试目的", "body": "验证新到货服务器在…", "after": "cover"},
    {"title": "结论", "body": "…", "after": "end"}
  ]
}
```

| Field | Limit | Notes |
| --- | --- | --- |
| `sections` | 8 keys | empty list falls back to all sections, with an issue recorded |
| `period` | `1h`/`12h`/`24h`/`1w` | invalid values fall back to `1h` |
| `cover.org` | 60 chars | one centred line above the title |
| `cover.doc_no` | 40 chars | printed as `报告编号：…` |
| `cover.logo` | path ≤ 260 chars | rendered at max width 1.6 in; a missing file logs a warning and is skipped |
| `cover.prepared_by` / `reviewed_by` / `approved_by` | 20 chars each | three-column table on the cover |
| `blocks` | 8 items | `title` ≤ 40, `body` ≤ 3000 |
| `blocks[].after` | `cover`, `end`, or a section key | `end` = after the last section |

Long values are truncated and reported in `issues` rather than silently dropped.

**Precedence:** value in the current request > saved template > built-in default. The API’s `GET`
returns the merged result, so the console shows exactly what the next report will use.

**Statistics interval is deliberately not part of the template.** It belongs to the run being reported,
not to the report style; storing it would silently reuse yesterday’s window for today’s test.

**Block placement rule:** a block attached to a section is emitted only when that section is checked.
Attaching "测试目的" to `periods` and then unchecking `periods` removes both — the document can never
contain a dangling paragraph referring to a section that is not there.

## The self-overhead appendix

The question this answers: *is the measurement tool itself the bottleneck?* It is the first thing a
reviewer should ask and the last thing most tools document.

A background tick writes one row to `self_metrics` every 60 seconds:

| Column | Meaning |
| --- | --- |
| `write_ms` | measured wall time of one batch write to `samples`, timed with `time.monotonic()` around the real call |
| `write_rows` | rows in that batch |
| `rows_per_sec` | ingestion rate over the window |
| `cpu_percent` | CPU of this tool's process tree (same accounting as the "simulated load" attribution) |
| `rss_mib` | resident memory of the process tree |
| `pids` | process count |
| `db_bytes` | database size including `-wal` / `-shm` |

The appendix renders mean / min / max for each and adds a data-volume table (sample rows, unit records,
database size, growth per day) with a projection for the configured retention period.

Reading it:

| Row | What a healthy value looks like | What a bad value means |
| --- | --- | --- |
| Batch write latency, share of sampling period | **< 5%** | the disk cannot absorb the write rate; lower the sample cadence or move the data directory |
| Ingestion rate | a few hundred to a few thousand rows/s | an order of magnitude lower suggests a failing disk or cache pressure |
| This tool's CPU | single digits, or proportional to worker count | if it approaches the load itself, the measurement is perturbing the result |
| RSS | tens to low hundreds of MiB | growth across a long run indicates a leak |
| Process count | workers + a handful | unexpected growth means orphaned workers |
| Database size / growth | consistent with retention projection | faster growth means the retention window will not hold |

Runs recorded before 1.10.0 have no `self_metrics` rows. For those the appendix degrades to a note
plus the data-volume table — it does not fabricate numbers.

## Charts

Charts are rendered inside the process: an RGB buffer, glyphs blitted from two bitmap sets, PNG written
with `zlib`. No fonts, no Cairo, no matplotlib — a minimal or offline install still produces Chinese
charts.

- ASCII glyphs are 5×7, scaled by an integer factor.
- CJK glyphs are 16×16 from a 691-character subset covering every character used by the report body
  and labels, plus full-width punctuation.
- Advance widths are measured per glyph, so mixed Chinese/English lines do not overlap and right-aligned
  or centred text is actually aligned.
- A title containing CJK drops one size step and is emboldened (by redrawing offset by one pixel);
  at three times scale a Chinese title would overflow the title band.
- A glyph outside the subset renders as `?` — visible during review, rather than a silent blank.

## Exports

| Format | Contents |
| --- | --- |
| `docx` | the report above; goes to the **report** lane |
| `csv` | sample and unit detail, UTF-8 with BOM so Excel opens it without mojibake; **data** lane |
| `xlsx` | six sheets: Summary / WorkUnits / Samples / Segments / Config / Events; **data** lane |
| `json` | structured summary for integration; **data** lane |

File naming: `loadsim_<scenario>_<run_id>_<YYYYMMDDHHMMSS>.<ext>`.

`docx` and the data formats are queued separately (`export.report_workers`, `export.data_workers`), so
exporting a million rows of CSV does not delay a report by the length of that export.
