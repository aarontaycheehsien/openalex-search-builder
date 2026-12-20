import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from oasb.api import Error
from oasb.capture import capture_recapture
from oasb.holdouts import split_holdouts, score_holdouts
from oasb.records import discover
from oasb.store import Run


class HoldoutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dev = Run(Path(tmp.name) / "builder")
        self.rev = Run(Path(tmp.name) / "reviewer")
        for run in (self.dev, self.rev):
            run.init("Question", ["Criterion"], "standard")
        ids = ["W" + str(i) for i in range(1, 9)]
        batch = self.rev.snapshot("discovery", {"route": "neighbors", "rows": [{"id": wid} for wid in ids]})
        eligibility = self.rev.eligibility_hash()
        self.rev.put("records", {wid: {"role": "relevant", "work": {"id": wid},
                                      "eligibility_hash": eligibility} for wid in ids})
        self.rev.put("screening", {batch + "/" + wid: {"work_id": wid, "discovery": batch,
                                                       "decision": "include", "eligibility_hash": eligibility}
                                   for wid in ids})
        self.dev.snapshot("discovery", {"route": "sample", "rows": [{"id": "W1"}, {"id": "W2"}]})

    def delivery(self, sealed, disclosed=()):
        query = {"get_rows": "works"}
        report = self.dev.root / "reports" / "test-report"
        self.dev.put("reports/test-report/final-query", query)
        self.dev.put("reports/test-report/validation", {
            "evaluation_id": "test-report", "scope": {"protocol": self.dev.get("protocol")},
            "records": {}, "disclosed_ids": list(disclosed), "evaluation": {"at": sealed["allocated_at"],
                "final": {"oqo": query, "count": 20}, "pulled": {"include_pulled": False}}})
        return report, query

    def test_split_and_score_without_leaking(self):
        result = split_holdouts(self.rev, self.dev.root)
        sealed = self.rev.get("blind-holdouts")
        held = set(sealed["validation_ids"])
        self.assertEqual(len(held), 3)
        self.assertEqual(len(result["development_ids"]), 3)
        self.assertFalse(held & set(result["development_ids"]))
        self.assertFalse(held & {"W1", "W2"})
        self.assertNotIn("validation_ids", result)
        self.assertFalse((self.dev.root / "blind-holdouts.json").exists())
        with self.assertRaises(Error):
            split_holdouts(self.rev, self.dev.root)
        seen, hit, miss = sorted(held)
        self.dev.snapshot("discovery", {"route": "sample", "rows": [{"id": seen}]})
        report, query = self.delivery(sealed)
        api = Mock()
        api.resolve.side_effect = lambda wid: (wid, {"id": wid})
        api.members.return_value = {hit}
        score = score_holdouts(self.rev, api, report)
        self.assertEqual(score["contaminated_excluded"], 1)
        self.assertEqual(score["relative_recall"], 0.5)
        api.members.assert_called_once_with(query, {hit, miss}, include_pulled=False)
        self.assertNotIn("hits", score)
        self.assertFalse((self.dev.root / "blind-score.json").exists())
        with self.assertRaises(Error):
            score_holdouts(self.rev, api, report)

    def test_multi_seed_map_only_discloses_returned_candidates(self):
        api = Mock(credits=0, cost_usd=0.0)
        api.link_counts.return_value = {"referenced_works_count": 2}
        api.validate.return_value = {"oqo": {"get_rows": "works"}, "oql": "get works"}
        api.page.return_value = {"count": 2, "rows": [{"id": "W7"}, {"id": "W8"}], "next_cursor": None}
        args = SimpleNamespace(action="neighbors", work_ids=["W1", "W2"], direction="references", size=1)
        result = discover(self.rev, api, args)
        batch = self.rev.get("discovery/" + result["discovery"])
        self.assertEqual(result["seed_links"], {"W7": ["W1", "W2"]})
        self.assertEqual(batch["seed_links"], result["seed_links"])
        self.assertEqual(result["total_unique"], 2)

    def test_historical_link_disclosures_and_private_hits(self):
        self.dev.snapshot("discovery", {"route": "neighbors", "rows": [],
                                        "seed_links": {f"W{i}": ["W20", "W21"] for i in range(3, 7)},
                                        "protected_hits": ["W7", "W8"]})
        split_holdouts(self.rev, self.dev.root)
        sealed = self.rev.get("blind-holdouts")
        self.assertEqual(set(sealed["validation_ids"] + sealed["development_ids"]), {"W7", "W8"})
        held, = sealed["validation_ids"]
        self.dev.snapshot("discovery", {"route": "neighbors", "rows": [], "seed_links": {held: ["W20"]}})
        report, _ = self.delivery(sealed)
        api = Mock()
        score = score_holdouts(self.rev, api, report)
        self.assertEqual(score["contaminated_excluded"], 1)
        self.assertIsNone(score["relative_recall"])
        api.resolve.assert_not_called()
        api.members.assert_not_called()

    def test_legacy_allocation_warns_without_reallocating(self):
        split_holdouts(self.rev, self.dev.root)
        sealed = self.rev.get("blind-holdouts")
        del sealed["selection_version"]
        self.rev.put("blind-holdouts", sealed)
        report, _ = self.delivery(sealed, sealed["validation_ids"])
        score = score_holdouts(self.rev, Mock(), report)
        self.assertIn("multi-seed", score["warning"])
        self.assertIsNone(score["relative_recall"])
        self.assertEqual(self.rev.get("blind-holdouts"), sealed)
        with self.assertRaisesRegex(Error, "already been scored"):
            score_holdouts(self.rev, Mock(), report)

    def test_earlier_criteria_cannot_supply_current_citation_inclusions(self):
        for run in (self.rev, self.dev):
            run.put("protocol", dict(run.get("protocol"), eligibility=["Revised criterion"]))
        with self.assertRaises(Error):
            split_holdouts(self.rev, self.dev.root)
        self.assertFalse((self.rev.root / "blind-holdouts.json").exists())
        self.assertEqual(capture_recapture(self.rev)["eligible_found"], 0)

    def test_visibility_changes_capture_eligibility_and_overlap(self):
        records = self.rev.get("records")
        records["W1"]["role"] = "validation"
        self.rev.put("records", records)
        self.rev.snapshot("discovery", {"route": "sample", "rows": [{"id": "W2"}], "protected_hits": ["W1"]})
        public = capture_recapture(self.rev, public=True)
        private = capture_recapture(self.rev)
        self.assertEqual((public["eligible_found"], public["citation_route"], public["both_routes"]), (7, 7, 1))
        self.assertEqual((private["eligible_found"], private["citation_route"], private["both_routes"]), (8, 8, 2))

    def test_reject_same_or_nested_workspaces(self):
        with self.assertRaises(Error):
            split_holdouts(self.rev, self.rev.root)
        nested = Run(self.rev.root / "nested")
        nested.init("Question", ["Criterion"], "standard")
        with self.assertRaises(Error):
            split_holdouts(self.rev, nested.root)


if __name__ == "__main__":
    unittest.main()
