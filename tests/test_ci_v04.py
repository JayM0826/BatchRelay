"""All CI requests here are deterministic local fixtures."""
import ast
from pathlib import Path
import re
import tempfile
import textwrap
import unittest
from unittest.mock import Mock, patch

from batchrelay.events import Recorder, read_events
from batchrelay.github import GitHub

if __package__:
    from .test_github import SHA, SLUG, collection, job, pr, run
else:
    from test_github import SHA, SLUG, collection, job, pr, run


def first(**changes):
    return run(run_attempt=1, run_started_at="2026-11-02T01:00:03Z") | changes


def finished(**changes):
    return job(run_attempt=1, completed_at="2026-11-02T01:00:08Z") | changes


class CIPollTests(unittest.TestCase):
    def setUp(self):
        self.api = GitHub(SLUG, "main")
        self.request = self.api._request = Mock()
        self.observed = self.api.observe_ci = Mock()

    def push(self, runs, *jobs):
        self.request.side_effect = [collection(runs), *(collection(j, "jobs") for j in jobs)]
        return self.api.ci(SHA, "push", ["ci.yml"], "main")

    def test_repeat_measurement_does_not_cache_green_evidence(self):
        for _ in range(2):
            self.assertTrue(self.push([first(name="private", html_url="private")],
                                      [finished(), finished(id=65, name="private",
                                                            completed_at="2026-11-02T01:00:11Z")]))
        self.assertEqual(self.request.call_count, 4)
        self.observed.assert_called_once_with(event="push", run_id=42, attempt=1, result="success",
                                              queue_s=3.0, execution_s=8.0)
        with self.assertRaisesRegex(RuntimeError, "did not succeed"):
            self.push([first()], [finished(conclusion="skipped")])
        self.assertEqual(self.observed.call_args.kwargs["result"], "failed")
        self.assertNotIn(SHA, self.api.links)

    def test_same_page_repeat_checked_once_ambiguous_or_missing_rows_rejected(self):
        self.request.side_effect = [dict(workflow_runs=[first(), first()], total_count=1),
                                    collection([finished()], "jobs")]
        self.assertTrue(self.api.ci(SHA, "push", ["ci.yml"], "main"))
        self.assertEqual(self.request.call_count, 2)
        for other in (first(), first(conclusion="failure"), run()):
            with self.subTest(other=other), self.assertRaises(RuntimeError):
                self.push([first(), other], [finished()])
            self.assertNotIn(SHA, self.api.links)

    def test_rerun_invalidates_evidence_and_never_inherits_original_queue(self):
        self.assertTrue(self.push([first()], [finished()]))
        for _ in range(2):
            self.assertFalse(self.push([run(status="in_progress")]))
            self.assertNotIn(SHA, self.api.links)
        self.assertEqual(self.observed.call_count, 2)
        self.assertEqual(self.observed.call_args.kwargs["result"], "pending")
        with self.assertRaisesRegex(RuntimeError, "Stale"):
            self.push([first()], [finished()])
        with self.assertRaisesRegex(RuntimeError, "Stale"):
            self.push([run()], [finished()])
        self.assertTrue(self.push([run(run_started_at="2026-11-02T01:00:07Z")],
                                  [job(completed_at="2026-11-02T01:00:07Z")]))
        self.observed.assert_called_with(event="push", run_id=42, attempt=2, result="success",
                                         queue_s=None, execution_s=0.0)
        self.assertIn("/attempts/2/jobs?", self.request.call_args.args[1])

    def test_missing_timing_and_callback_errors_cannot_change_the_gate(self):
        self.observed.side_effect = ValueError("private")
        self.assertTrue(self.push([first(created_at="broken")],
                                  [finished(), job(id=65, run_attempt=1)]))
        self.observed.assert_called_once_with(event="push", run_id=42, attempt=1, result="success",
                                              queue_s=None, execution_s=None)
        with self.assertRaisesRegex(RuntimeError, "did not succeed"):
            self.push([first(conclusion="cancelled")])
        self.assertNotIn(SHA, self.api.links)
        self.assertEqual(self.observed.call_args.kwargs["result"], "failed")

    def test_previous_run_cannot_disappear_to_mask_a_rerun(self):
        pending = first(id=77, status="queued")
        self.assertFalse(self.push([first(), pending]))
        self.assertFalse(self.push([first()], [finished()]))
        self.assertTrue(self.push([first(), first(id=77)], [finished()], [finished(run_id=77)]))

    def test_real_event_recorder_and_new_batch_observer(self):
        with tempfile.TemporaryDirectory() as tmp:
            for n in range(2):
                folder = Path(tmp).resolve() / str(n)
                recorder = Recorder(folder)
                self.api.observe_ci = lambda **fields: recorder.emit("ci", **fields)
                for _ in range(2):
                    self.assertTrue(self.push([run()], [job()]))
                rows, valid = read_events(folder)
                self.assertTrue(valid)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["result"], "success")
                self.assertIsNone(rows[0]["queue_s"])
                self.assertIsNone(rows[0]["execution_s"])

    def test_pr_event_freshness_and_repository_binding(self):
        item = first(head_branch="feature", event="pull_request")
        for changes in (dict(head_branch="other"), dict(created_at="bad"),
                        dict(head_repository={"full_name": "other/project"}),
                        dict(pull_requests=[pr(number=10)]),
                        dict(pull_requests=[pr(head=pr()["head"] | {"ref": "obsolete"})])):
            self.request.side_effect = [pr(), collection([item | changes])]
            self.assertFalse(self.api.ci(SHA, "pull_request", ["ci.yml"], "feature", 7))
        self.observed.assert_not_called()
        self.request.side_effect = [pr(), collection([item]), collection([finished()], "jobs")]
        self.assertTrue(self.api.ci(SHA, "pull_request", ["ci.yml"], "feature", 7))
        self.assertEqual(self.observed.call_args.kwargs["event"], "pull_request")

    def test_request_budget_and_pagination_fail_closed(self):
        with patch("batchrelay.github._CI_REQUESTS", 2), self.assertRaisesRegex(RuntimeError, "budget"):
            self.push([first(), first(id=43)], [finished()], [finished(run_id=43)])
        self.assertEqual(self.request.call_count, 2)
        self.assertNotIn(SHA, self.api.links)
        page = [first(id=n) for n in range(1, 101)]
        for total, last in ((101, first()), (102, first(id=101))):
            self.request.side_effect = [dict(workflow_runs=page, total_count=101),
                                        dict(workflow_runs=[last], total_count=total)]
            with self.assertRaises(RuntimeError):
                self.api.ci(SHA, "push", ["ci.yml"], "main")


class CacheExampleTests(unittest.TestCase):
    def test_examples_are_inert_until_explicitly_enabled_and_pinned(self):
        examples = Path(__file__).resolve().parents[1] / "examples"
        reusable = (examples / "ci-cache-inputs.yml").read_text("utf-8")
        caller = (examples / "ci-cache-caller.yml").read_text("utf-8")
        self.assertIn("uses: ./.github/workflows/ci-cache-inputs.yml", caller)
        self.assertIn("qemu: false", caller)
        self.assertIn("inputs.enabled && github.event_name == 'push'", reusable)
        self.assertIn("github.event.repository.fork == false && github.ref_protected", reusable)
        self.assertIn("default_branch", reusable)
        self.assertIn("persist-credentials: false", reusable)
        actions = re.findall(r"uses: (actions/\S+)", reusable)
        self.assertEqual(len(actions), 3)
        for action in actions:
            self.assertRegex(action, r"@[a-f0-9]{40}$")
        for forbidden in ("pull_request_target", "restore-keys:", "secrets:", "upload-artifact"):
            self.assertNotIn(forbidden, reusable + caller)
        for key in ("$RUNNER_ARCH", "$target", "$tools", "$lock", "$qemu"):
            self.assertIn(key, reusable.split("INPUT_KEY=", 1)[1].splitlines()[0])
        source = reusable.split("<<'PY'\n")[1].split("\n          PY\n")[0]
        ast.parse(textwrap.dedent(source))
        self.assertLess(reusable.index("actions/cache/save@"), reusable.index("cargo test"))
