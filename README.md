# search-coverage-auditor

Audit whether scheduled search jobs actually covered what they claim.
A daily scanner that reports "nothing new" may mean "nothing was
found" — or "barely looked". This tool parses each job's seen/state
logs and measures sources, pages, candidates, languages, backfill
slices, and adjacent-topic coverage over a window, against floors
you declare. **Unmeasured is reported as a gap, never assumed met.**

It exists because of a real failure shape: a coverage checker that
only verified jobs *referenced* a search protocol reported zero gaps
while the runs themselves were self-labelling partial pagination.
Measuring the logs is the only version that can catch that.

## Evidence, in priority order

1. `COVERAGE` footer lines your search job emits per run:
   `COVERAGE job=demo date=2027-01-01 sources=6 pages=8 candidates=140 new=3 dupes=40 languages=es,pt backfill=2026-11,2026-10 adjacent=1 pagination=literal partial=no`
2. Structured JSON state (`last_run{...}`, dated `*_YYYY-MM-DD` keys).
3. Dated markdown log lines, via heuristic regex — labelled as such
   by `footer_runs` being lower than `runs_with_evidence`.

Pagination equivalence: screening ≥100 distinct candidates from one
aggregator/API table satisfies the candidate floor;
`pages_equiv = ceil(candidates/20)` for such rows and is always
reported as equivalence, never as literal pages.

## Usage

Config maps job names to their log files (relative to `--root`) and
optionally overrides floors:

```json
{"jobs": {"widget-marketplace-search": ["widget-search-seen.md"]},
 "floors": {"sources": 5, "pages": 5, "candidates": 100,
            "languages_weekly": 7, "backfill_slices_per_run": 2,
            "adjacent_per_run": 1}}
```

```sh
python3 search_coverage_auditor.py --config coverage.json --root ./state --days 7
python3 search_coverage_auditor.py --config coverage.json --root ./state --strict
# --strict exits 10 when any job has gaps; wire it into a weekly cron.
# Fictional example (one passing job, one gappy job):
python3 search_coverage_auditor.py --config examples/coverage.example.json \
  --root examples --today 2027-01-01
```

Output is JSON: per-job measured values (null = unmeasured), gap
strings with the numbers (`sources best 2 < floor 5`), and a flat
gap list. Counts only — log contents are never echoed.

Start by adding a `COVERAGE` footer to each search job; until then
the heuristic layer still measures what the logs actually say, and
the footer gap itself is reported.

## Tests

```sh
python3 -m unittest discover tests
```

Standard library only. MIT licensed.
