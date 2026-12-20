"""Offline regressions for screening, evidence review, delivery and benchmark scoring."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_builder as fixture
import bench
from oasb import cli
from oasb.api import API, Error
from oasb.export import export
from oasb.records import wilson
from oasb.rescue import reference_lists
from oasb.store import Run, write
from oasb.strategy import lint


class PilotIndex(fixture.Index):
    """Draw the two delivery-block matches, respecting the requested pulled view."""

    def run(self, q, size=1, fields="id", include_pulled=None):
        result = super().run(q, size, fields, include_pulled)
        if isinstance(q, dict):
            rows = [r for r in result["rows"] if r["id"] in ("W1", "W2")
                    and (self.visible(include_pulled) or r["id"] not in self.pulled_ids)]
            result.update(rows=rows[:size], count=len(rows))
        return result


class AuditTests(fixture.WorkspaceFixture, unittest.TestCase):
    def two_work_search(self, view="exclude"):
        self.api = PilotIndex()
        self.run.put("records", {})
        self.reconfirm(dict(self.strategy, blocks=self.strategy["blocks"][:1], pulled=view))

    def screen_pair(self, second="include"):
        uid = self.call("sample", "--from-strategy", "--size", "2")["discovery"]
        self.call("screen", uid, "W1", "exclude", "--reason", "Wrong intervention")
        self.call("screen", uid, "W2", second, "--reason", "Children only")

    def test_new_eligibility_supersedes_prior_inclusions(self):
        self.two_work_search()
        for criteria, decision in [("Adults or children", "include"), ("Adults only", "exclude")]:
            self.run.put("protocol", dict(self.run.get("protocol"), eligibility=[criteria]))
            self.call("scope", "--confirm", "--note", criteria)
            self.screen_pair(decision)
        archive = self.run.get(f"reports/{self.deliver().name}/validation")
        ev, pilot = archive["evaluation"], archive["precision"]
        self.assertIsNone(ev["sets"]["relevant"]["relative_recall"])
        self.assertEqual(ev["irrelevant"]["screened_excluded"], 2)
        self.assertEqual((pilot["screened"], pilot["strict"]["precision"]), (2, 0.0))
        self.assertEqual(len(self.run.get("screening")), 4)

    def test_adjudication_retains_random_pilot_and_history(self):
        self.two_work_search()
        pilot = self.call("sample", "--from-strategy")["discovery"]
        ranked = self.call("sample", "--from-strategy", "--top")["discovery"]
        self.call("screen", pilot, "W2", "include", "--reason", "apparently eligible")
        original = self.run.screening_history()
        correction = ("screen", ranked, "W2", "exclude", "--reason", "ineligible age group")
        with self.assertRaisesRegex(Error, "adjudicate"):
            self.call(*correction)
        self.assertEqual(self.run.screening_history(), original)
        self.call(*correction, "--adjudicate")
        for k, event in original.items():
            self.assertEqual(self.run.screening_history()[k], event)
        self.assertEqual({e["discovery"] for e in self.run.current_screening().values()}, {pilot, ranked})
        self.assertEqual(self.call("terms")["records"], [])
        ev = self.call("eval")
        self.assertEqual((ev["irrelevant"]["screened_excluded"], ev["precision"]["exclude"]), (1, 1))
        with self.assertRaisesRegex(Error, "conflict"):
            self.call("resolve", "W2", "--role", "relevant", "--source", "reviewer")
        self.call("screen", pilot, "W2", "include", "--reason", "age verified", "--adjudicate")
        self.assertEqual(self.call("eval")["precision"]["include"], 1)

    def test_reassess_same_batch_after_scope_change(self):
        uid = self.call("sample", "--from-strategy")["discovery"]
        with self.assertRaisesRegex(Error, "adjudicate"):
            self.call("screen", uid, "W1", "exclude", "--reason", "conflicts with seed")
        self.call("screen", uid, "W1", "include", "--reason", "eligible")
        old = self.run.get("protocol")
        for change in (dict(depth="quick"), dict(eligibility=["adults only"])):
            self.run.put("protocol", dict(old, **change))
            self.reconfirm(self.strategy)
            ev = self.call("eval")
            if "depth" in change:
                self.assertEqual(ev["precision"]["include"], 1)
                self.assertEqual(ev["sets"]["seed"]["resolved"], 2)
        self.assertIn("eligibility_notice", ev)
        self.assertEqual(ev["sets"]["seed"]["resolved"], 0)
        self.call("screen", uid, "W1", "exclude", "--reason", "children")
        self.call("resolve", "W2", "--role", "seed", "--source", "still eligible")
        ev = self.call("eval")
        self.assertEqual((ev["irrelevant"]["screened_excluded"], ev["precision"]["screened"]), (1, 0))
        self.run.put("protocol", old)
        self.reconfirm(self.strategy)
        ev = self.call("eval")
        self.assertEqual((ev["sets"]["seed"]["resolved"], ev["precision"]["include"]), (2, 1))
        self.assertEqual(len(self.run.screening_history()), 2)

    def test_legacy_workspace_needs_reassessment(self):
        from shutil import copytree
        self.two_work_search()
        self.screen_pair()
        self.run = Run(copytree(self.run.root, self.run.root.parent / "legacy-copy"))
        for name in ("records", "screening"):
            data = self.run.get(name)
            for entry in data.values():
                entry.pop("eligibility_hash")
                entry.pop("screened", None)
            self.run.put(name, data)
        uid, batch = self.run.latest("discovery")
        batch.pop("include_pulled")
        self.run.put("discovery/" + uid, batch)
        self.assertIn("eligibility_notice", self.call("doctor", "--offline")["workspace"])
        self.assertEqual(self.call("terms")["records"], [])
        self.assertEqual(self.call("eval")["precision"]["screened"], 0)
        self.call("screen", uid, "W2", "include", "--reason", "reassessed")
        ev = self.call("eval")
        self.assertEqual(ev["sets"]["relevant"]["resolved"], 1)
        self.assertEqual(ev["precision"]["screened"], 0)
        self.assertEqual(ev["precision"]["unverified_samples"], 1)
        self.assertEqual(len(self.run.screening_history()), 3)
        self.screen_pair()
        self.assertEqual(self.call("eval")["precision"]["screened"], 2)

    def test_identical_pilot_is_not_new_evidence(self):
        self.two_work_search()
        self.screen_pair()
        self.screen_pair()
        pilot = self.call("eval")["precision"]
        self.assertEqual((pilot["screened"], pilot["include"]), (2, 1))
        self.assertEqual(pilot["strict"]["ci95"], wilson(1, 2))

    def test_changed_pulled_view_invalidates_pilot(self):
        self.two_work_search("include")
        self.api.pulled_ids = {"W2"}
        self.screen_pair()
        self.assertEqual(self.call("eval")["precision"]["screened"], 2)
        self.reconfirm(dict(self.run.get("strategy"), pulled="exclude"))
        ev = self.call("eval")
        self.assertEqual((ev["count"], ev["precision"]["screened"]), (1, 0))

    def test_failed_canonical_lookup_keeps_resolved_doi(self):
        self.run.put("records", {})
        self.call("resolve", "10.1234/test", "--role", "seed", "--source", "reviewer")
        original = self.run.get("records")["W1"]
        with patch.object(self.api, "resolve", return_value=("W1", None)):
            with self.assertRaisesRegex(Error, "404|resolved"):
                self.call("resolve", "W1", "--role", "seed", "--source", "later lookup")
        self.assertEqual(self.run.get("records")["W1"], original)

    def reviewer(self, direction):
        self.run.put("records", {})
        reviewer = Run(self.run.root.parent / "reviewer")
        reviewer.init(**self.run.get("protocol"))

        def call(*args):
            parsed = cli.parser().parse_args(["-w", str(reviewer.root), *args])
            return cli.dispatch(reviewer, self.api, parsed)

        call("resolve", "W4", "--role", "seed", "--source", "reviewer")
        batch = call("neighbors", "W4", "--direction", direction)
        self.assertEqual(len(batch["candidates"]), 3)
        for row in batch["candidates"]:
            call("screen", batch["discovery"], row["id"], "include", "--reason", "Eligible")
        return reviewer, call

    def test_similarity_alone_cannot_supply_citation_holdouts(self):
        reviewer, private = self.reviewer("related")
        with self.assertRaisesRegex(Error, "citation"):
            private("holdout-split", "--development-workspace", str(self.run.root))
        self.assertFalse((reviewer.root / "blind-holdouts.json").exists())

    def test_blind_validation_counts_ids_displayed_in_seed_links(self):
        reviewer, private = self.reviewer("references")
        split = private("holdout-split", "--development-workspace", str(self.run.root))
        self.call("resolve", *split["development_ids"], "--role", "relevant", "--source", "reviewer")
        self.call("resolve", "W4", "W5", "--role", "seed", "--source", "builder")
        shown = self.call("neighbors", "W4", "W5", "--direction", "references", "--size", "1")
        self.assertEqual(set(shown["seed_links"]), {r["id"] for r in shown["candidates"]})
        # Older batches displayed links even for IDs omitted from candidates.
        held, = reviewer.get("blind-holdouts")["validation_ids"]
        self.assertNotIn(held, shown["seed_links"])
        uid, batch = self.run.latest("discovery")
        batch["seed_links"][held] = ["W4", "W5"]
        self.run.put("discovery/" + uid, batch)
        result = private("holdout-score", "--report", str(self.deliver()))
        self.assertEqual((result["contaminated_excluded"], result["resolved_unexposed"]), (1, 0))
        self.assertIsNone(result["relative_recall"])

    def test_local_holdout_recapture_stays_private(self):
        self.two_work_search()
        self.call("resolve", "W4", "--role", "seed", "--source", "reviewer")
        batch = self.call("neighbors", "W4", "--direction", "references")
        self.call("screen", batch["discovery"], "W1", "include", "--role", "validation",
                  "--reason", "only included citation")
        before = self.call("eval")["capture_recapture"]
        sample = self.call("sample", "--from-strategy", "--size", "2")
        self.assertEqual([r["id"] for r in sample["candidates"]], ["W2"])
        self.assertEqual(self.call("eval")["capture_recapture"], before)

    def review_retrieval(self, text):
        path = self.run.root / "critique.json"
        sections = ("scope", "vocabulary", "boolean_and_fields", "limits", "limitations")
        write(path, dict.fromkeys(sections, "Reviewed.") | {"retrieval": text, "decision": "ready"})
        self.call("review", str(path))

    def assert_review_required(self):
        with self.assertRaisesRegex(Error, "review|evidence|stale"):
            self.call("report")
        self.assertFalse((self.run.root / "reports").exists())
        self.assertFalse((self.run.root / "exposure.json").exists())

    def test_report_does_not_publish_stale_figures(self):
        self.assertEqual(self.call("eval")["count"], 1)
        self.review_retrieval("Total {final_count} works.")
        old_run = self.api.run

        def growing_index(*args, **kwargs):
            result = old_run(*args, **kwargs)
            return dict(result, count=result["count"] + 200)

        with patch.object(self.api, "run", side_effect=growing_index):
            self.assert_review_required()
            self.assertEqual(self.run.latest("evaluations")[1]["final"]["count"], 201)
            self.review_retrieval("Total {final_count} works.")
            self.assertEqual(self.call("report")["count"], 201)

    def test_screening_changes_after_review_require_reassessment(self):
        self.two_work_search()
        uid = self.call("sample", "--from-strategy", "--size", "2")["discovery"]
        self.call("screen", uid, "W1", "include", "--reason", "eligible")
        self.assertEqual(self.call("eval")["precision"]["strict"]["precision"], 1.0)
        self.review_retrieval("All screened pilot records are eligible.")
        self.call("screen", uid, "W2", "exclude", "--reason", "ineligible")
        self.assert_review_required()
        self.assertEqual(self.call("eval")["precision"]["strict"]["precision"], 0.5)

    def test_review_checks_unscreened_pilot_totals_before_delivery(self):
        self.call("eval")
        self.call("sample", "--from-strategy")
        with self.assertRaisesRegex(Error, "Evaluate"):
            self.attach_critique()
        self.call("eval")
        self.attach_critique()
        self.call("sample", "--from-strategy", "--seed", "10")
        with patch.object(self.api, "run", side_effect=AssertionError("unexpected request")):
            self.assert_review_required()

    def test_review_checks_pilot_membership(self):
        self.two_work_search()
        self.screen_pair()
        uid, batch = self.run.latest("discovery")
        self.call("eval")
        snapshot = self.run.latest("evaluations")[1]
        self.assertEqual(snapshot["screened_batches"][uid]["ids"], ["W1", "W2"])
        self.run.put("discovery/" + uid, dict(batch, route="sample-top"))
        with self.assertRaisesRegex(Error, "Evaluate"):
            self.attach_critique()

    def test_live_abstract_and_pulled_drift_require_review(self):
        self.call("eval", "--abstract-stats")
        self.attach_critique()
        original = self.api.run
        def changing_index(q, *args, **kwargs):
            result = original(q, *args, **kwargs)
            if isinstance(q, dict) or kwargs.get("include_pulled"):
                result["count"] += 1
            return result

        with patch.object(self.api, "run", side_effect=changing_index):
            with self.assertRaisesRegex(Error, "pulled, abstract_stats"):
                self.call("report")
        self.assertFalse((self.run.root / "exposure.json").exists())

    def test_inconsistent_counts_retry_both_views(self):
        original = self.api.run
        calls = []
        def inconsistent(q, *args, **kwargs):
            calls.append(kwargs.get("include_pulled"))
            result = original(q, *args, **kwargs)
            if kwargs.get("include_pulled"):
                result["count"] = 0
            return result

        with patch.object(self.api, "run", side_effect=inconsistent):
            with self.assertRaisesRegex(Error, "inconsistent pulled"):
                self.call("eval")
        self.assertEqual(calls, [None, True, None, True])
        self.assertEqual(self.call("eval")["pulled"]["final_pulled_works"], 0)

    def test_opposite_pulled_count_refreshes_with_final(self):
        self.assertEqual(self.call("eval")["count"], 1)
        self.api.pulled_ids = {"W1"}
        with patch.dict(fixture.TERMS, telemedicine={"W1", "W2", "W3"}, rural={"W1", "W2", "W3"}):
            for ev in (self.call("eval"), self.call("eval", "--no-cache")):
                self.assertEqual((ev["count"], ev["pulled"]["final_pulled_works"]), (2, 1))

    def test_removed_uses_prior_pulled_view(self):
        self.two_work_search("include")
        self.api.pulled_ids = {"W2"}
        self.assertEqual(self.call("eval")["count"], 2)
        for view, count, flag in [("exclude", 1, "--removed"), ("include", 2, "--added")]:
            self.reconfirm(dict(self.run.get("strategy"), pulled=view))
            self.assertEqual(self.call("eval")["count"], count)
            rows = self.call("sample", flag)["candidates"]
            self.assertEqual([r["id"] for r in rows], ["W2"])

    def test_rescue_after_interrupted_repeat_export(self):
        dest = self.deliver()
        query = self.run.get(f"reports/{dest.name}/final-query")
        self.api.page = lambda *args, **kw: dict(
            count=1, next_cursor=None, rows=[{"id": "W1", "referenced_works": ["W8"]}])
        out = self.call("export")
        self.assertTrue(out["complete"])
        folder = Path(out["directory"])
        with patch("oasb.export.row", side_effect=OSError("interrupted")) as render:
            self.call("export")
            render.assert_not_called()
            # Damage another format to force regeneration, then interrupt it.
            (folder / "results.csv").write_bytes(b"")
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.call("export")
        lists, source = reference_lists(self.run, self.api, dest, query)
        self.assertEqual(lists, {"W1": ["W8"]})
        self.assertEqual(source["sha256"], out["files"]["results.jsonl"])

    def test_two_direction_export_flags_short_pages(self):
        self.deliver()
        counts = {"cited-by": 2, "citing": 3}
        val, run, members = self.patch_rescue(counts)
        with val, run, members:
            self.call("rescue", "--method", "walk", "--direction", "both")

        def page(q, cursor):
            count = counts[q["tag"]]
            return dict(count=count, rows=[{"id": f"W{count}"}], next_cursor=None)

        self.api.page = page
        out = self.call("export", "--rescue")
        self.assertEqual((out["received"], out["validated_count"]), (2, 5))
        self.assertTrue(out["count_discrepancy"])

    def test_missing_page_echo_cannot_certify_unrelated_work(self):
        self.deliver()
        response = dict(meta=dict(count=1, next_cursor=None), results=[dict(id="W9999")])
        client = API()
        with patch.object(client, "request", return_value=response):
            result = export(self.run, client)
        self.assertFalse(result["complete"])
        self.assertEqual(result["received"], 0)

    def test_seedless_report_cannot_gain_a_later_seed_via_rescue(self):
        self.run.put("records", {})
        self.deliver()
        self.call("resolve", "W1", "--role", "seed", "--source", "later update")
        val, run, _ = self.patch_rescue({"cited-by": 1})
        with val, run, patch.object(self.api, "members", side_effect=lambda query, ids: set(ids) & {"W1"}):
            out = self.call("rescue", "--method", "walk")
        self.assertEqual(out["development_rescued"], [])

    def test_registering_an_existing_hit_is_not_a_search_gain(self):
        self.run.put("records", {})
        self.call("eval")
        self.call("resolve", "W1", "--role", "seed", "--source", "newly supplied")
        ev = self.call("eval")
        self.assertEqual(ev["sets"]["seed"]["hits"], ["W1"])
        self.assertEqual(ev["revision"]["development_gained"], [])

    def test_repeated_block_in_combine_is_counted_as_rendered(self):
        blocks = [*self.strategy["blocks"], dict(id="place", role="search", terms=["hospital"])]
        strategy = dict(self.strategy, blocks=blocks, combine="(delivery and setting) or (delivery and place)")
        self.reconfirm(strategy)
        self.assertEqual(lint(strategy)["leaves"], 7)
        self.assertEqual(self.call("validate")["leaves_checked"], 7)
        self.assertEqual(self.call("eval")["sets"]["seed"]["hits"], ["W1", "W2"])

    def test_term_removals_do_not_double_count_an_and_match(self):
        self.run.put("records", {})
        result = self.call("eval", "--term-impact")
        self.assertEqual(result["count"], 1)
        impact = result["term_impact"]
        self.assertEqual([t["records_only_here"] for t in impact["terms"]], [1, 1, 0, 0])
        self.assertNotIn("200.0%", impact["reading"])

    def test_prisma_uses_actual_citation_decisions_and_seeds(self):
        self.two_work_search()
        self.call("resolve", "W5", "W6", "--role", "seed", "--source", "reviewer")
        self.api.page = lambda *a, **kw: dict(count=1, rows=[dict(id="W4")], next_cursor=None)
        self.call("neighbors", "W5", "W6", "--direction", "citing")
        batch = self.call("sample", "--from-strategy", "--size", "2", "--top")
        self.call("screen", batch["discovery"], "W1", "include", "--reason", "eligible")
        self.call("sample", "--from-strategy", "--size", "2")
        items = json.loads((self.deliver() / "prisma-s.json").read_text())["items"]
        text = {i["item"]: i["text"] for i in items}
        self.assertIn("from 2 development work(s), with 0 candidate decision(s)", text[5])
        self.assertRegex(text[7], r"random samples\.[^.]*for 0 of these batches")
        self.assertRegex(text[7], r"ranked results\.[^.]*for 1 of these batches")


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "benchmark"
        self.case = dict(id="tiny", question="Example", to_date="2025-01-01",
                         baseline="get works (all corpora) where title-abstract has (example)",
                         gold=[dict(row=i, ids=[f"W{i}"]) for i in (1, 2)])
        bench.prepare(self.case, "seedless", self.folder)

    def test_all_corpora_gold_is_not_filtered_to_core(self):
        # Model an index where the default corpus is also core for ID intersections.
        # W2 is in-window and in the expansion corpus. Only W1 matches the text.
        class CorpusIndex(fixture.Index):
            def members(self, obj, ids, include_pulled=None):
                filtered = any(row["column_id"].endswith(".search") for row in obj["filter_rows"])
                if filtered or obj.get("corpus", "core") == "core":
                    return set(ids) & {"W1"}
                return set(ids)

        score = bench.score(self.case, self.folder, CorpusIndex())
        self.assertEqual((score["outside_date_bound"], score["tested"], score["relative_recall"]), (0, 2, 0.5))

    def test_later_screening_does_not_change_an_archived_score(self):
        bound = dict(column_id="to_publication_date", value=self.case["to_date"])
        obj = dict(get_rows="works", filter_rows=[bound])

        class FrozenIndex(fixture.Index):
            def validate(self, q):
                return {"oqo": obj}

            def members(self, obj, ids, include_pulled=None):
                return set(ids)

        run = Run(self.folder / "run")
        dest = run.root / "reports" / "A"
        run.put("reports/A/validation", dict(records={}, screening={}, discovery_ids=[],
                capture_recapture={"eligible_found": 0}, build_usd_reported=0,
                evaluation=dict(strategy={}, final=dict(oql="FINAL", oqo=obj))))
        (dest / "final-query.oql").write_text("FINAL\n")
        before = bench.score(self.case, self.folder, FrozenIndex(), dest)
        uid = run.snapshot("discovery", dict(route="sample", rows=[dict(id="W1")]))
        run.put("screening", {uid + "/W1": dict(work_id="W1", decision="include", discovery=uid)})
        run.log("requests", dict(cost_usd=0.001))
        after = bench.score(self.case, self.folder, FrozenIndex(), dest)
        for key in ("capture_recapture", "screening", "build_usd_reported"):
            self.assertEqual(before[key], after[key])
        self.assertEqual(after["capture_recapture"]["eligible_found"], 0)
        self.assertEqual(after["screening"]["gold_seen_in_discovery"], 0)
        self.assertEqual(after["build_usd_reported"], 0)


if __name__ == "__main__":
    unittest.main()
