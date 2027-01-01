import json, os, sys, tempfile, unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from search_coverage_auditor import job_report, main, parse_footer

TODAY = date(2027, 1, 1)
SINCE = date(2026, 12, 26)
GOOD = ("COVERAGE job=demo date=2027-01-01 sources=6 pages=8 "
        "candidates=140 languages=es,pt,de,fr,ja,zh,ko "
        "backfill=2026-11,2026-10 adjacent=1 partial=no\n")


class FooterTests(unittest.TestCase):
    def test_parse_footer(self):
        d, kw = parse_footer(GOOD)
        self.assertEqual(d, "2027-01-01")
        self.assertEqual(kw["sources"], 6)
        self.assertEqual(kw["candidates"], 140)
        self.assertEqual(kw["languages"], {"es", "pt", "de", "fr", "ja", "zh", "ko"})
        self.assertEqual(kw["backfill_slices"], {"2026-11", "2026-10"})
        self.assertTrue(kw["footer"])

    def test_non_footer_lines_ignored(self):
        self.assertIsNone(parse_footer("nothing new today"))
        self.assertIsNone(parse_footer("COVERAGE job=x sources=5"))  # no date


class ReportTests(unittest.TestCase):
    def report(self, files):
        with tempfile.TemporaryDirectory() as root:
            names = []
            for name, text in files.items():
                with open(os.path.join(root, name), "w") as f:
                    f.write(text)
                names.append(name)
            return job_report(names, root, SINCE, TODAY)

    def test_floor_pass_no_gaps(self):
        rep = self.report({"seen.md": GOOD})
        self.assertEqual(rep["gaps"], [])
        self.assertEqual(rep["measured"]["footer_runs"], 1)

    def test_unmeasured_is_gap_never_met(self):
        rep = self.report({"seen.md": "# log\n2027-01-01 nothing new\n"})
        self.assertTrue(any("unmeasured" in g for g in rep["gaps"]))
        self.assertIsNone(rep["measured"]["sources_best"])

    def test_missing_file_is_gap(self):
        rep = job_report(["nope.md"], "/nonexistent-root", SINCE, TODAY)
        self.assertFalse(rep["state_files"][0]["exists"])
        self.assertTrue(rep["gaps"])

    def test_below_floor_reported_with_numbers(self):
        rep = self.report({"state.json": json.dumps({"last_run": {
            "date": "2027-01-01",
            "note": "checked 2 source classes, 30 candidates, partial",
            "languages": ["es"]}})})
        joined = " ".join(rep["gaps"])
        self.assertIn("sources best 2 < floor 5", joined)
        self.assertIn("candidates best 30 < floor 100", joined)
        self.assertEqual(rep["measured"]["partial_runs"], 1)

    def test_pagination_equivalence(self):
        # 140 candidates from one aggregator table, no literal pages:
        # pages_equiv = ceil(140/20) = 7 satisfies the pages floor.
        line = ("COVERAGE job=demo date=2027-01-01 sources=6 "
                "candidates=140 languages=es,pt,de,fr,ja,zh,ko "
                "backfill=2026-11,2026-10 adjacent=1 "
                "pagination=aggregator-equivalent partial=no\n")
        rep = self.report({"seen.md": line})
        self.assertIsNone(rep["measured"]["pages_best"])
        self.assertEqual(rep["measured"]["pages_equiv_best"], 7)
        self.assertEqual(rep["gaps"], [])

    def test_custom_floors(self):
        rep = self.report({"seen.md": GOOD})
        self.assertEqual(rep["measured"]["candidates_best"], 140)


class MainTests(unittest.TestCase):
    def test_strict_exit_10_on_gaps(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "seen.md"), "w") as f:
                f.write("2027-01-01 nothing new\n")
            cfg = os.path.join(root, "cfg.json")
            with open(cfg, "w") as f:
                json.dump({"jobs": {"demo": ["seen.md"]}}, f)
            argv = ["--config", cfg, "--root", root, "--today", "2027-01-01"]
            self.assertEqual(main(argv), 0)
            self.assertEqual(main(argv + ["--strict"]), 10)


if __name__ == "__main__":
    unittest.main()
