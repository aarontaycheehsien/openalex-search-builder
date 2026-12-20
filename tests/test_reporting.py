"""Offline checks for reporting and benchmark provenance."""
import json
import tempfile
import unittest
from pathlib import Path

import test_builder as fixture
from bench import build_metrics, prepare, probe_corpus, score
from oasb.api import Error


class CorpusIndex(fixture.Index):
    """The ID filter defaults to both corpora. W3 falls after the cutoff."""

    def __init__(self):
        super().__init__()
        self.calls = []

    def members(self, obj, ids, include_pulled=None):
        self.calls.append((obj.get("corpus"), set(ids), include_pulled))
        if any(f["column_id"].endswith(".search") for f in obj["filter_rows"]):
            return set(ids)  # Both eligible works would match the text.
        allowed = {"core": {"W1"}, "expansion": {"W2"}}.get(obj.get("corpus"), {"W1", "W2"})
        return set(ids) & allowed


class ReportingTests(unittest.TestCase):
    def test_live_probe_comparison_with_simulated_id_default(self):
        api = CorpusIndex()
        ids = ["W1", "W2"]
        with self.assertRaises(Error):
            probe_corpus(api, ["W1", "W1"], "2025-01-01")
        probe = probe_corpus(api, ids, "2025-01-01")
        self.assertEqual(probe["matches"], {"omitted": ids, "core": ["W1"], "all": ids})
        self.assertEqual(api.calls, [(c, set(ids), True) for c in (None, "core", "all")])

    def test_corpus_miss_is_separate_from_cutoff(self):
        case = {"id": "test", "question": "Test", "to_date": "2025-01-01",
                "baseline": "get works where title has (example)",
                "gold": [{"row": n, "ids": [f"W{n}"]} for n in (1, 2, 3)]}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "benchmark"
            prepare(case, "seedless", folder)
            row = score(case, folder, CorpusIndex())
        self.assertEqual((row["outside_date_bound"], row["outside_corpus"]), (1, 1))
        self.assertEqual((row["tested"], row["hits"], row["relative_recall"]), (2, 1, 0.5))

    def test_missing_snapshot_metrics_are_distinct_from_zero(self):
        dated = {"W1"}
        items = {"W1": {"display_name": "Work"}}
        legacy = build_metrics({"screening": {}}, dated, items)
        self.assertIsNone(legacy["screening"]["gold_seen_in_discovery"])
        self.assertEqual(legacy["screening"]["gold_screened"], 0)
        self.assertIsNone(legacy["capture_recapture"])
        self.assertIsNone(legacy["build_usd_reported"])
        self.assertCountEqual(legacy["unavailable_build_metrics"],
                              ["discovery_ids", "capture_recapture", "build_usd_reported"])
        archive = {"screening": {}, "discovery_ids": [], "capture_recapture": {"eligible_found": 0},
                   "build_usd_reported": 0.0}
        metrics = build_metrics(archive, dated, items)
        self.assertEqual(metrics["unavailable_build_metrics"], [])
        self.assertEqual(metrics["screening"]["gold_seen_in_discovery"], 0)
        self.assertEqual(metrics["capture_recapture"]["eligible_found"], 0)
        self.assertEqual(metrics["build_usd_reported"], 0.0)


class DeliveryTests(fixture.WorkspaceFixture, unittest.TestCase):
    def test_delivery_archives_decisions_and_distinct_citation_seeds(self):
        self.run.log("requests", {"cost_usd": "0.0025"})
        citation = self.run.snapshot("discovery", {"route": "neighbors", "direction": "references",
                                                "seed": "W1", "seeds": ["W1", "W2"],
                                                "rows": [{"id": "W4"}], "protected_hits": ["W3"]})
        self.run.snapshot("discovery", {"route": "neighbors", "direction": "citing",
                                     "seed": "W2", "rows": []})
        self.call("screen", citation, "W4", "include", "--reason", "Eligible")
        self.call("sample", "--from-strategy")
        pilot = self.call("sample", "--from-strategy", "--seed", "100")
        self.call("screen", pilot["discovery"], "W2", "include", "--reason", "Eligible")
        report = self.deliver()
        checklist = json.loads((report / "prisma-s.json").read_text())["items"]
        self.assertIn("from 2 development work(s), with 1 candidate decision(s) recorded and 1 included",
                      checklist[4]["text"])
        self.assertIn("Screening decisions were recorded for 1 of these batches", checklist[6]["text"])
        archive = json.loads((report / "validation.json").read_text())
        self.assertEqual(archive["screening"], self.run.current_screening())
        self.assertCountEqual(archive["discovery_ids"], ["W1", "W2", "W3", "W4"])
        self.assertEqual(archive["build_usd_reported"], 0.0025)
        self.assertEqual(archive["capture_recapture"]["eligible_found"], 2)
