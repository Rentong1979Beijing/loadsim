## What this changes

<!-- One sentence. What behaviour is different after this PR? -->

## Why

<!-- What was observed, what the root cause was. Link the issue if there is one. -->

## How it was verified

<!-- Which tests, on what hardware. For anything touching load generation or sampling, include
     platform, kernel, workers and duration — a reviewer cannot reproduce a claim without it. -->

| Item | Value |
| --- | --- |
| Platform | e.g. x86_64 32C / Kylin V10 / 5.10 |
| Tests run | `python -m unittest discover -s tests -t .` |
| Result | e.g. 357 passed, 3 skipped |

## Checklist

- [ ] No new runtime dependency in `loadsim/` (standard library only)
- [ ] New behaviour has tests
- [ ] `CHANGELOG.md` updated if behaviour or a metric definition changed
- [ ] Docs updated (`docs/*.md`, or `README` if user-visible)
- [ ] Existing reports remain valid — or the change is called out above as intentionally altering a metric
