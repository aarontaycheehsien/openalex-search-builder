import unittest
from unittest.mock import Mock, patch

import test_builder as fixture
import replay
from oasb.api import Error, check_translation
from oasb.strategy import core, expected_tokens, final_query, rescue_expectation, rescue_gate


class RepeatedBlockTests(fixture.WorkspaceFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.strategy["blocks"].append({"id": "place", "role": "search", "terms": ["hospital"]})
        self.strategy["combine"] = "(delivery and setting) or (delivery and place)"
        self.case = {"id": "Synth", "question": "Q?", "to_date": "2020-12-31",
                     "gold": [{"row": 1, "ids": ["W1"]}, {"row": 2, "ids": ["W2"]}]}

    def test_validation_ablation_and_sample(self):
        self.reconfirm(self.strategy)
        self.assertEqual(self.call("validate")["leaves_checked"], 7)
        self.call("sample", "--from-strategy")
        ev = self.call("eval", "--term-impact")
        self.assertEqual(ev["count"], 2)
        self.assertEqual(ev["lines"]["drop-route/place"]["development_hits"], ["W1"])
        self.assertEqual(ev["lines"]["without/delivery"]["count"], 3)
        terms = {row["term"]: row for row in ev["term_impact"]["terms"]}
        self.assertEqual(terms["telemedicine"]["development_only_here"], ["W1", "W2"])

    def test_guard_detects_replaced_second_occurrence(self):
        query, count = final_query(self.strategy)
        oqo = self.api.validate(query)["oqo"]
        words = expected_tokens(core(self.strategy), combine=self.strategy["combine"])
        check_translation(oqo, "core", count, words)
        repeats = [r for r in oqo["filter_rows"] if r["value"] == "telemedicine"]
        repeats[1]["value"] = "rural"
        with self.assertRaisesRegex(Error, "telemedicine"):
            check_translation(oqo, "core", count, words)
        self.reconfirm(self.strategy)
        with patch.object(self.api, "validate", return_value={"oqo": oqo, "oql": query}):
            for cmd in (("validate",), ("sample", "--from-strategy")):
                with self.subTest(cmd=cmd), self.assertRaisesRegex(Error, "telemedicine"):
                    self.call(*cmd)

    def test_rescue_expands_only_nested_search(self):
        self.strategy["blocks"].append({"id": "exclude", "role": "exclude", "terms": ["trial"]})
        self.strategy["limits"] = {"language": ["en"]}
        _, gate_count, gate_words = rescue_gate(self.strategy)
        self.assertEqual((gate_count, gate_words.count("telemedicine")), (7, 1))
        for direction, n in (("cited-by", 1), ("both", 2)):
            count, words = rescue_expectation(self.strategy, direction)
            self.assertEqual(count, gate_count + n * 9)
            self.assertEqual(words.count("telemedicine"), 1 + 2 * n)
            self.assertEqual(words.count("trial"), n)
            self.assertEqual(words.count("en"), n + 1)

    def test_replay_uses_case_cutoff_and_accepts_repeated_blocks(self):
        api = self.api
        with patch.object(api, "validate", wraps=api.validate) as validate:
            impact = replay.replay_impact(self.case, self.strategy, api)
            self.assertEqual(impact["gold_hits"], 2)
            self.assertEqual(self.strategy["limits"], {})
            self.assertIn("publication_date <= 2020-12-31", validate.call_args_list[0].args[0])
            self.strategy["limits"]["to_date"] = self.case["to_date"]
            kw = replay.replay_keywords(self.case, self.strategy, api)
            self.assertEqual((kw["base_gold_hits"], len(kw["keyword_trials"])), (2, 3))

    def test_replay_rejects_conflicting_cutoff_before_resolving_gold(self):
        for mode in (replay.replay_impact, replay.replay_keywords):
            for limits in ({"to_date": "2019-12-31"}, {"to_date": "2021-12-31"}, {"from_date": "2021-01-01"}):
                with self.subTest(mode=mode.__name__, limits=limits):
                    api = Mock()
                    self.strategy["limits"] = limits
                    with self.assertRaisesRegex(Error, "cutoff"):
                        mode(self.case, self.strategy, api)
                    self.assertEqual(api.mock_calls, [])
