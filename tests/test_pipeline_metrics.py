"""Cross-batch measurements use the owning journal, never another batch's logs."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from batchrelay import history, metrics
from batchrelay.state import Journal


class PipelineMetrics(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(redirect_stdout(StringIO()))
        self.j = Journal(self.root, 2)

    def record(self, turns, **fields):
        self.j.claim(turns=turns, pool_limit=2, dependencies={"private-module": []}, **fields)
        with metrics.record_batch(self.j, False, "scripted", None):
            with self.j.metrics.span("turn", role="reviewer", prompt_bytes=42):
                self.j.metrics.emit("usage", role="reviewer", input_tokens=17,
                                    cached_input_tokens=2, output_tokens=4, reasoning_output_tokens=1)
            self.j.mark("complete")
        row, = history.rows(self.root)
        return row

    def test_cross_batch_totals_do_not_inflate_concurrency_or_report_partial_token_cost(self):
        pipeline = dict(early_turns=1, adopted=["private-module"], early_s=5.5, overlap_s=3,
                        started=2, peak_slots=4, extra="private-metadata")
        row = self.record(2, pipeline=pipeline)
        self.assertEqual(row["coverage"], "full")
        self.assertEqual(row["pipeline"], dict(early_turns=1, adopted=1, early_s=5.5,
                                               overlap_s=3, started=2, peak_slots=4))
        self.assertEqual(row["turns"], 2)
        self.assertEqual(row["concurrency"]["peak_workers"], 0)
        self.assertEqual(row["usage"], dict(reported_turns=1, input_tokens=None,
                                            cached_input_tokens=None, output_tokens=None,
                                            reasoning_output_tokens=None, prompt_bytes=None))
        metrics.rebuild(self.root)
        self.assertEqual(history.rows(self.root), [row])
        folder = self.root / "metrics"
        self.assertEqual(json.loads((folder / "batch-002/metrics.json").read_bytes()), row)
        self.assertNotIn("pipeline", json.loads((folder / "batch-002/timeline.json").read_bytes()))
        for file in folder.rglob("*"):
            if file.is_file():
                self.assertNotIn(b"private-module", file.read_bytes())
                self.assertNotIn(b"private-metadata", file.read_bytes())

    def test_starting_future_work_does_not_charge_current_batch(self):
        row = self.record(1, pipeline=dict(early_turns=0, started=3, adopted=[], peak_slots=1))
        self.assertEqual(row["coverage"], "full")
        self.assertEqual(row["pipeline"], dict(early_turns=0, started=3, adopted=0, peak_slots=1,
                                               early_s=None, overlap_s=None))
        self.assertEqual(row["usage"]["input_tokens"], 17)
        self.assertEqual(row["usage"]["prompt_bytes"], 42)

    def test_missing_foreground_turns_still_make_coverage_partial(self):
        row = self.record(3, pipeline=dict(early_turns=1))
        self.assertEqual(row["coverage"], "partial")
        self.assertIsNone(row["concurrency"])
        self.assertIsNone(row["usage"]["input_tokens"])
        self.assertIsNone(row["pipeline"]["adopted"])

    def test_unknown_early_count_does_not_establish_complete_usage(self):
        row = self.record(1, pipeline=dict(peak_slots=2))
        self.assertEqual(row["coverage"], "partial")
        self.assertIsNone(row["pipeline"]["early_turns"])
        self.assertIsNone(row["usage"]["input_tokens"])

    def test_legacy_projection_and_invalid_fields(self):
        self.j.claim(turns=2)
        baseline, _ = metrics.snapshot(self.j)
        self.assertNotIn("pipeline", baseline)
        for invalid in (True, "private-data", [], None):
            self.j.data["pipeline"] = invalid
            self.assertEqual(metrics.snapshot(self.j)[0], baseline)

        def project(**values):
            self.j.data["pipeline"] = values
            return metrics.snapshot(self.j)[0]["pipeline"]

        self.assertTrue(all(value is None for value in project().values()))
        for field, upper in (("early_turns", 2), ("peak_slots", 8), ("started", 224)):
            for bad in (True, -1, 1.5, "1", upper + 1):
                self.assertIsNone(project(**{field: bad})[field])
            self.assertEqual(project(**{field: upper})[field], upper)
        for bad in (True, "private", -1, float("inf"), float("nan"), 43201, 10**12):
            self.assertIsNone(project(early_s=bad)["early_s"])
            self.assertIsNone(project(overlap_s=bad)["overlap_s"])
        self.assertIsNone(project(early_s=1, overlap_s=2)["overlap_s"])
        for bad in ("bad", [1], [[]], ["../path"], ["aux"], ["ghp_secret"], ["a", "a"],
                    ["a" * 49], ["a", "b", "c"]):
            self.assertIsNone(project(early_turns=2, adopted=bad)["adopted"])
        self.j.data["turns"] = 40
        self.assertIsNone(project(early_turns=33)["early_turns"])
        self.j.data["dependencies"] = {"a": []}
        self.assertIsNone(project(early_turns=2)["early_turns"])
        self.assertIsNone(project(adopted=["unknown"])["adopted"])
