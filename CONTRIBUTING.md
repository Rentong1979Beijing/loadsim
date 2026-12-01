# Contributing to loadsim

Thanks for taking the time to contribute. This project is deliberately conservative about
dependencies and about changing measurement behaviour, so the notes below matter more than usual.

## Ground rules

1. **No new runtime dependencies.** The daemon, CLI and chart renderer must run on a minimal
   installation with nothing outside the Python standard library. Development and documentation
   tooling (`tools/`, `Pillow` for font generation) may use third-party packages but must never be
   imported by `loadsim/`.
2. **Do not silently change numbers.** Anything that alters what a metric *means* — a unit's cost, a
   sampling interval, a tolerance, a percentile method — needs a note in the PR description and an
   entry in `CHANGELOG.md`. Silent changes here invalidate previously delivered reports.
3. **Every behaviour change needs a test.** The suite runs offline and must stay passing.
4. **Measure, do not guess.** If a PR claims a performance improvement, include a before/after number
   and how it was obtained.

## Development setup

```bash
git clone https://github.com/Rentong1979Beijing/loadsim.git
cd loadsim
python3 -m unittest discover -s tests -q      # no install step needed
```

Python 3.8+ is the oldest supported interpreter. The daemon is a Linux service; on other platforms
the storage, control-loop, export and chart tests still run, but process/NUMA/MSR paths are skipped.

Useful commands:

```bash
python3 -m unittest tests.test_v1100 -v              # one module
python3 -m unittest tests.test_engines.EngineTest.test_fixed_rate_is_independent_of_unit_cost
python3 tools/e2e_demo.py --duration 180 --out ./samples   # end-to-end, writes real CSVs
```

## Repository layout

| Path | Contents |
| --- | --- |
| `loadsim/` | the package: engines, controller, store, API, charts, exporters, web UI |
| `loadsim/webui/` | static console (vanilla JS/CSS, no build step, no CDN) |
| `tests/` | unittest suite |
| `examples/` | scenario files |
| `tools/` | development tooling: font-subset generation, end-to-end demo |
| `packaging/` | tar.gz and RPM build scripts |
| `scripts/` | on-site helpers (MSR permissions, Kunpeng tuning) |
| `docs/` | markdown documentation (the formal DOCX manuals ship as release assets) |

## Coding style

- Standard library only; `argparse`, `sqlite3`, `http.server`, `multiprocessing` are already in use —
  follow the existing patterns rather than introducing new frameworks.
- 4-space indentation, ~100 column soft limit, `snake_case`, module-level constants in upper case.
- Docstrings explain *why* a non-obvious choice was made (especially where a compatibility workaround
  exists), not what the line does.
- Comments and user-facing strings are Chinese; identifiers and code comments in the lower layers are
  English. Keep the convention of the file you are editing.
- Never hold a lock across a slow query. Read paths use a separate read-only connection.

## Commit messages

Conventional Commits, scoped to the module:

```
fix(store): backfill rollups when the summary table exists but is empty
feat(exporters): separate report and data lanes
docs(ops): document the 24-period ceiling
```

The body should say what was observed, what the root cause was, and what changed.

## Pull requests

- Keep PRs focused; one behaviour change per PR.
- Fill in the checklist: tests added, changelog updated, docs updated if user-visible.
- For changes to load generation or sampling, describe the measurement setup used to validate it
  (hardware, kernel, `workers`, duration) — reviewers cannot reproduce a claim without it.
- CI runs the full suite on Python 3.8 / 3.11 / 3.12 for Linux; aarch64 is validated manually.

## Reporting bugs

Use the issue template. A useful report contains:

- loadsim version (`loadsim --version`), Python version, distribution and kernel.
- `loadsim doctor --json` output.
- The scenario file (redact IPs and hostnames).
- What you expected vs. what happened, and whether `systemctl status loadsimd` or
  `/var/log/loadsim/loadsim-error.log` shows anything.

For anything security-related, follow [SECURITY.md](SECURITY.md) instead of opening an issue.

## License

By contributing you agree that your contributions are licensed under the Apache License 2.0.
