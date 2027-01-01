#!/usr/bin/env python3
"""Audit whether scheduled search jobs covered what they claim.

Parse each job's seen/state logs and measure sources / pages /
candidates / languages / backfill / adjacent-topic coverage over the
last N days against declared floors, instead of trusting a job's own
"nothing new" summary (a checker that only verifies a protocol is
referenced will report no gaps even when runs self-label partial).

Evidence, in priority order:
 1. `COVERAGE job=.. date=.. sources=.. pages=.. candidates=.. ...`
    footer lines emitted by the search job itself.
 2. Structured JSON state (last_run{...}, *_<date> keys).
 3. Dated markdown log lines (heuristic regex, labelled as such by
    the absence of footer_runs).
Unmeasured metrics are null and reported as gaps ("unmeasured"),
never assumed met. Pagination equivalence: >=100 distinct
candidates screened satisfies the candidate floor even from one
aggregator/API table; pages_equiv = ceil(candidates/20) for such
rows, and is always labelled equivalence, never literal pages.

Jobs and floors come from a JSON config (see
examples/coverage.example.json); log paths are relative to --root.
Counts only. Exit 0, or 10 with --strict when gaps exist.
"""
import argparse, json, math, os, re, sys
from collections import defaultdict
from datetime import date, timedelta

LANGS = ["es", "pt", "de", "fr", "ja", "zh", "ko"]
LANG_NAMES = {"spanish": "es", "portuguese": "pt", "german": "de",
              "french": "fr", "japanese": "ja", "chinese": "zh",
              "korean": "ko"}
FLOORS = {"sources": 5, "pages": 5, "candidates": 100,
          "languages_weekly": 7, "backfill_slices_per_run": 2,
          "adjacent_per_run": 1}
SOURCE_CLASSES = {
    "official": r"\bofficial\b|\bdocs?\b|venue pages?|pricing page",
    "search_index": r"search index|web search|searches\b",
    "community_social": r"community|social|hacker news|\bHN\b|reddit|dev\.to|product hunt",
    "code_registry": r"github|code/registry|registry|registries|pypi",
    "aggregator_news": r"aggregator|news\b|awesome-|directory|directories|catalog",
}
DATE_RE = re.compile(r"(20\d\d-\d\d-\d\d)")
MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep",
     "oct", "nov", "dec"])}


def empty_run():
    return {"sources": None, "pages": None, "candidates": None,
            "queries": None, "languages": set(), "backfill_slices": set(),
            "adjacent": 0, "partial": False, "rate_limited": False,
            "footer": False, "new": None, "dupes": None,
            "burn_tokens": None, "pagination": None}


def merge(run, **kw):
    for k, v in kw.items():
        if v is None:
            continue
        if k in ("languages", "backfill_slices"):
            run[k] |= set(v)
        elif k in ("adjacent",):
            run[k] = max(run[k], v)
        elif k in ("partial", "rate_limited", "footer"):
            run[k] = run[k] or bool(v)
        elif isinstance(v, (int, float)):
            run[k] = v if run[k] is None else max(run[k], v)
        else:
            run[k] = v


def parse_footer(line):
    """COVERAGE job=x date=YYYY-MM-DD sources=5 pages=5 candidates=120
    new=3 dupes=40 languages=es,pt backfill=2026-03,2026-02 adjacent=1
    pagination=aggregator-equivalent burn_tokens=unknown partial=no"""
    if "COVERAGE " not in line:
        return None
    kv = dict(re.findall(r"(\w+)=([^\s]+)", line.split("COVERAGE ", 1)[1]))
    if not DATE_RE.fullmatch(kv.get("date", "")):
        return None
    def num(k):
        try:
            return int(kv[k])
        except (KeyError, ValueError):
            return None
    return kv["date"], {
        "sources": num("sources"), "pages": num("pages"),
        "candidates": num("candidates"), "queries": num("queries"),
        "new": num("new"), "dupes": num("dupes"),
        "languages": {x for x in kv.get("languages", "").split(",")
                      if x in LANGS},
        "backfill_slices": {x for x in kv.get("backfill", "").split(",")
                            if re.fullmatch(r"20\d\d-\d\d", x)},
        "adjacent": num("adjacent") or 0,
        "burn_tokens": num("burn_tokens"),
        "pagination": kv.get("pagination"),
        "partial": kv.get("partial", "").lower() in ("yes", "true", "1"),
        "footer": True}


def langs_in(text):
    low = text.lower()
    found = {code for name, code in LANG_NAMES.items()
             if re.search(r"\b" + name + r"\b", low)}
    # code lists: EN/ES/PT, pt,de, languages next fr,ja, PT/DE native
    for group in re.findall(r"\b(?:en|es|pt|de|fr|ja|zh|ko)"
                            r"(?:\s*[/,]\s*(?:en|es|pt|de|fr|ja|zh|ko))+\b",
                            low):
        found |= {c for c in re.split(r"[/,\s]+", group) if c in LANGS}
    m = re.search(r"languages?(?:\s+next)?[:\s]+([a-z, /]+)", low)
    if m:
        found |= {c for c in re.split(r"[/,\s]+", m.group(1)) if c in LANGS}
    return found


def backfill_in(text):
    slices = set()
    for m in re.finditer(r"backfill[^.;\n]{0,80}", text, re.I):
        seg = m.group(0)
        slices |= set(re.findall(r"(20\d\d-\d\d)", seg))
        for mon, yr in re.findall(
                r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
                r"(?:\s+|)(20\d\d)\b", seg):
            slices.add(f"{yr}-{MONTHS[mon.lower()]:02d}")
        # "BACKFILL Apr + Mar 2026" / "Apr2026+Mar2026"
        yrs = re.findall(r"(20\d\d)", seg)
        if yrs:
            for mon in re.findall(
                    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b",
                    seg):
                slices.add(f"{yrs[-1]}-{MONTHS[mon.lower()]:02d}")
    return slices


def metrics_in(text):
    """Heuristic metrics from one dated log chunk."""
    low = text.lower()
    sources = {name for name, pat in SOURCE_CLASSES.items()
               if re.search(pat, text, re.I)}
    m = re.search(r"(\d+)\s*(?:source classes|classes)\b", low)
    n_sources = int(m.group(1)) if m else (len(sources) or None)
    pages = None
    for pat in (r"(\d+)\s*(?:pages|pp)\b", r"(\d+)p(?:ages)?\b",
                r"page-count\D{0,20}(\d+)"):
        m = re.search(pat, low)
        if m and int(m.group(1)) <= 50:  # sanity: offsets/page-size excluded
            pages = max(pages or 0, int(m.group(1)))
    candidates = None
    for pat in (r"~?([\d,]+)\s*(?:candidate|candidates|mentions|unique|rows)\b",
                r"candidates?[=:\s]+~?([\d,]+)",
                r"tables?\s+([\d,]+)(?:\s*[-–]\s*([\d,]+))?\s*candidates",
                r"([\d,]+)\s*/\s*query\b"):
        for m in re.finditer(pat, low):
            vals = [int(g.replace(",", "")) for g in m.groups() if g]
            if re.search(r"\b(not|no|never|<|under)\W{0,4}$",
                         low[max(0, m.start() - 16):m.start()]):
                continue  # "not 100 candidates ... proven" is a shortfall
            if vals:
                candidates = max(candidates or 0, max(vals))
    m = re.search(r"(\d+)\s*(?:queries|searches)\b", low)
    return {
        "sources": n_sources, "pages": pages, "candidates": candidates,
        "queries": int(m.group(1)) if m else None,
        "languages": langs_in(text), "backfill_slices": backfill_in(text),
        "adjacent": 1 if re.search(r"\badjacent\b", low) else 0,
        "partial": bool(re.search(r"\bpartial\b", low)),
        "rate_limited": bool(re.search(
            r"(?<!no )(?<!not )\b429\b(?! claim)|rate[- ]limit(?:ed| hit)",
            low)) and "no 429" not in low,
    }


def parse_markdown(text, runs):
    current = None
    for line in text.splitlines():
        foot = parse_footer(line)
        if foot:
            d, kw = foot
            merge(runs[d], **kw)
            current = d
            continue
        m = DATE_RE.search(line)
        if m:
            current = m.group(1)
        if current and line.strip():
            # Only coverage-flavoured lines feed heuristics, so candidate
            # prose mentioning e.g. "German" is not counted as a query.
            if re.search(r"coverage|sources?|languages?|backfill|adjacent|"
                         r"pagination|queries|candidates|classes|partial",
                         line, re.I):
                merge(runs[current], **metrics_in(line))


def parse_json_state(data, runs):
    if not isinstance(data, dict):
        return
    last = data.get("last_run")
    if isinstance(last, dict) and DATE_RE.fullmatch(str(last.get("date", ""))):
        blob = json.dumps(last)
        merge(runs[last["date"]], **metrics_in(blob))
        if isinstance(last.get("languages"), list):
            merge(runs[last["date"]],
                  languages={x for x in last["languages"] if x in LANGS})
        if isinstance(last.get("sources"), list) and last["sources"]:
            merge(runs[last["date"]],
                  sources=max(len(last["sources"]),
                              runs[last["date"]]["sources"] or 0))
    # dated keys: sources_checked_<date> / coverage_note_<date>
    for key, val in data.items():
        m = re.search(r"(20\d\d-\d\d-\d\d)$", key)
        if m:
            merge(runs[m.group(1)], **metrics_in(json.dumps(val)))
        elif isinstance(val, dict):
            parse_json_state(val, runs)


def job_report(files_list, root, since, today, floors=None):
    floors = floors or FLOORS
    runs = defaultdict(empty_run)
    files = []
    for name in files_list:
        path = name if os.path.isabs(name) else os.path.join(root, name)
        files.append({"file": name, "exists": os.path.exists(path)})
        if not os.path.exists(path):
            continue
        text = open(path, errors="ignore").read()
        if name.endswith(".json"):
            try:
                parse_json_state(json.loads(text), runs)
            except ValueError:
                files[-1]["unreadable"] = True
            for line in text.splitlines():  # footers may live in JSON too
                foot = parse_footer(line)
                if foot:
                    merge(runs[foot[0]], **foot[1])
        else:
            parse_markdown(text, runs)
    window = {d: r for d, r in sorted(runs.items())
              if since.isoformat() <= d <= today.isoformat()}
    # A date counts as a run only with some coverage evidence.
    window = {d: r for d, r in window.items()
              if r["footer"] or r["sources"] or r["candidates"]
              or r["languages"] or r["backfill_slices"] or r["adjacent"]
              or r["queries"]}
    def best(k):
        vals = [r[k] for r in window.values() if r[k] is not None]
        return max(vals) if vals else None
    languages = set().union(*[r["languages"] for r in window.values()]) \
        if window else set()
    backfill_total = sum(len(r["backfill_slices"]) for r in window.values())
    adjacent_runs = sum(1 for r in window.values() if r["adjacent"] >= 1)
    candidates = best("candidates")
    pages = best("pages")
    pages_equiv = pages
    if candidates is not None:
        pages_equiv = max(pages or 0, math.ceil(candidates / 20))
    measured = {
        "runs_with_evidence": len(window),
        "run_dates": sorted(window),
        "footer_runs": sum(1 for r in window.values() if r["footer"]),
        "sources_best": best("sources"), "pages_best": pages,
        "pages_equiv_best": pages_equiv, "candidates_best": candidates,
        "queries_best": best("queries"),
        "languages_weekly": sorted(languages),
        "backfill_slices_total": backfill_total,
        "adjacent_runs": adjacent_runs,
        "partial_runs": sum(1 for r in window.values() if r["partial"]),
        "rate_limited_runs": sum(1 for r in window.values()
                                 if r["rate_limited"]),
        "burn_tokens_known_runs": sum(1 for r in window.values()
                                      if r["burn_tokens"] is not None),
    }
    gaps = []
    if not window:
        gaps.append("no coverage evidence in seen/state logs in window "
                    "(unmeasured, not assumed met)")
    else:
        if measured["sources_best"] is None:
            gaps.append("sources unmeasured in logs")
        elif measured["sources_best"] < floors["sources"]:
            gaps.append(f"sources best {measured['sources_best']} "
                        f"< floor {floors['sources']}")
        if candidates is None:
            gaps.append("candidates unmeasured in logs")
        elif candidates < floors["candidates"]:
            gaps.append(f"candidates best {candidates} "
                        f"< floor {floors['candidates']}")
        if pages_equiv is None:
            gaps.append("pages unmeasured in logs")
        elif pages_equiv < floors["pages"]:
            gaps.append(f"pages_equiv best {pages_equiv} "
                        f"< floor {floors['pages']}")
        if len(languages) < floors["languages_weekly"]:
            gaps.append(f"languages weekly {sorted(languages)} "
                        f"< floor {floors['languages_weekly']}")
        need = floors["backfill_slices_per_run"] * len(window)
        if backfill_total < need:
            gaps.append(f"backfill slices {backfill_total} < "
                        f"{floors['backfill_slices_per_run']}/run x "
                        f"{len(window)} runs")
        if adjacent_runs < len(window):
            gaps.append(f"adjacent in {adjacent_runs}/{len(window)} runs")
        if measured["footer_runs"] < len(window):
            gaps.append(f"COVERAGE footer in "
                        f"{measured['footer_runs']}/{len(window)} runs")
    return {"state_files": files, "measured": measured, "gaps": gaps}



def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", required=True,
                    help="JSON: {jobs: {name: [log paths]}, floors: {...}}")
    ap.add_argument("--root", default=".",
                    help="base dir for relative log paths in the config")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--today", default=date.today().isoformat(),
                    help="YYYY-MM-DD (tests)")
    ap.add_argument("--strict", action="store_true",
                    help="exit 10 if any job has gaps")
    x = ap.parse_args(argv)
    cfg = json.load(open(os.path.expanduser(x.config)))
    floors = {**FLOORS, **cfg.get("floors", {})}
    today = date.fromisoformat(x.today)
    since = today - timedelta(days=x.days - 1)
    root = os.path.expanduser(x.root)
    out = {"audit_date": x.today, "window_days": x.days,
           "window": [since.isoformat(), x.today],
           "floors": floors, "jobs": {}, "gaps": []}
    for job, files_list in sorted(cfg.get("jobs", {}).items()):
        rep = job_report(files_list, root, since, today, floors)
        out["jobs"][job] = rep
        out["gaps"] += [f"{job}: {g}" for g in rep["gaps"]]
    print(json.dumps(out, indent=1, sort_keys=True))
    return 10 if (x.strict and out["gaps"]) else 0


if __name__ == "__main__":
    sys.exit(main())
