"""Interrupted publication must leave recoverable checkpoints and verifiable results."""
import json
import os
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import test_builder as fixture
from oasb.api import API, Error
from oasb.export import checkpoint_state, received_by_query
from oasb.rescue import reference_lists
from oasb.store import write


class ExportRecoveryTests(fixture.WorkspaceFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.api.page = lambda *args, **kwargs: dict(
            count=1, rows=[{"id": "W1", "referenced_works": ["W8"]}], next_cursor=None)

    def recover_locally(self, dest):
        query = self.run.get(f"reports/{dest.name}/final-query")
        with patch.object(self.api, "page", side_effect=AssertionError("unexpected request")):
            for action in ("export", "rescue"):
                with self.assertRaisesRegex(Error, "Cannot verify"):
                    self.call(action, "--report", dest.name, "--estimate")
            with self.assertRaisesRegex(Error, "Cannot verify"):
                reference_lists(self.run, self.api, dest, query)
            repaired = self.call("export", "--report", dest.name)
            self.assertTrue(repaired["complete"])
            self.assertEqual(repaired["unique_records"], 1)
            lists, source = reference_lists(self.run, self.api, dest, query)
            self.assertEqual(lists, {"W1": ["W8"]})
            self.assertEqual(source["sha256"], repaired["files"]["results.jsonl"])
            self.assertEqual(self.call("export", "--report", dest.name, "--estimate")["remaining_pages"], 0)

    def test_every_publication_step_recovers(self):
        replace = os.replace
        for name in ("results.csv", "results.ris", "results.jsonl", "export-manifest.json"):
            with self.subTest(name=name):
                dest = self.deliver()
                folder = self.run.root / "exports" / dest.name
                def fail_at(source, target):
                    if Path(target) == folder / name:
                        raise OSError("publication interrupted")
                    replace(source, target)

                with patch("oasb.export.os.replace", side_effect=fail_at):
                    with self.assertRaisesRegex(OSError, "publication interrupted"):
                        self.call("export", "--report", dest.name)
                self.assertTrue(checkpoint_state(folder)["complete"])
                self.assertFalse((folder / "export-manifest.json").exists())
                self.recover_locally(dest)

    def test_corrupt_data_or_manifest_recovers(self):
        dest = self.deliver()
        folder = Path(self.call("export")["directory"])
        for body in ('{"id":"W1","referenced_works":["W99"]}\n', "", "{"):
            with self.subTest(body=body):
                (folder / "results.jsonl").write_text(body)
                self.recover_locally(dest)
        path = folder / "export-manifest.json"
        for change in (dict(unique_records=5), dict(report="other"), dict(query_hash="other")):
            with self.subTest(change=change):
                write(path, dict(json.loads(path.read_text()), **change))
                self.recover_locally(dest)

    def test_prior_checkpoint_remains_usable(self):
        dest = self.deliver()
        out = self.call("export")
        folder = Path(out["directory"])
        state = checkpoint_state(folder)
        for key in ("version", "received_by_query"):
            state.pop(key)
        db = sqlite3.connect(folder / "checkpoint.sqlite3")
        with db:
            db.execute("update state set value=? where key='checkpoint'", (json.dumps(state),))
        db.close()
        (folder / "results.jsonl").write_text("")
        self.recover_locally(dest)
        queries = [{"label": "cited-by"}, {"label": "citing"}]
        old = dict(query_index=1, received=5, complete=True, received_in_query=0)
        self.assertEqual(received_by_query(old, queries), {})
        old.update(complete=False, received_in_query=2)
        self.assertEqual(received_by_query(old, queries), {"cited-by": 3, "citing": 2})

    def test_reference_paging_checks_echo(self):
        dest = self.deliver()
        query = self.run.get(f"reports/{dest.name}/final-query")
        client = API()
        response = dict(meta=dict(count=1, next_cursor=None), results=[dict(id="W1", referenced_works=["W8"])])
        with patch.object(client, "request", return_value=response):
            with self.assertRaisesRegex(Error, "omitted"):
                reference_lists(self.run, client, dest, query)
            response["meta"]["x_query"] = {"oqo": query}
            self.assertEqual(reference_lists(self.run, client, dest, query)[0], {"W1": ["W8"]})
