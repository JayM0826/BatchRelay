"""End-to-end state-machine tests with no subprocesses or remote writes."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from uuid import UUID

from batchrelay.engine import Engine
from batchrelay import paos
from batchrelay.state import Journal, lock


BASE, HEAD, MERGE, SYNTHETIC, OTHER = (char * 40 for char in "abcde")


class Fixture:
    """Keep GitHub state across fresh Engine instances to simulate restarts."""

    def __init__(self, directory):
        self.root = Path(directory) / "state"
        self.policy = {
            "repo": "owner/project", "adapter": "generic", "branch": "main",
            "first": 6, "revision": BASE, "digest": "pinned", "minutes": 15,
            "ci_minutes": 2, "turn_minutes": 3, "test_seconds": 60,
            "workflows": ["ci.yml"], "tests": [["python", "-B", "check.py"]],
            "tasks": [{"goal": f"Improve {n}", "allowed": ["src/"]} for n in (6, 7)],
        }
        self.api, self.agent, self.test = Mock(), Mock(), Mock()
        self.api.main.return_value = BASE
        self.api.links = {}
        self.api.blockers.return_value = []
        self.api.ci.return_value = True
        self.api.issue.side_effect = [10, 12]
        self.api.pull.side_effect = self.open_pr
        self.api.merge.side_effect = self.merge
        self.agent.run.side_effect = self.turn
        self.repos, self.events = [], []
        self.ack = None
        self.report = dict(status="ready", summary="change", evidence="checked", risks="none")
        self.review = dict(verdict="approve", reason="verified diff and tests")
        self.heads = {6: HEAD, 7: OTHER}
        self.merges = {11: MERGE, 13: "f" * 40}

    def run(self, through=6, recover=False):
        with redirect_stdout(StringIO()):
            Engine(self.policy, self.root, self.api, self.agent, "codex",
                   checkout=self.checkout, test=self.test, poll=0).run(
                       through, recover, preflight=self.agent.probe)

    def journal(self, n=6):
        return Journal(self.root, n).data

    def checkout(self, path, url, branch):
        self.n = int(path.parent.name)
        repo = Mock(path=path)
        repo.assert_clean = Mock()
        repo.diff.return_value = "diff --git a/src/demo.py b/src/demo.py\n+print('Demo')"
        repo.previous.return_value = repo.paths.return_value = ["src/demo.py"]
        repo.commit.return_value = self.heads[self.n]
        repo.verify_pr.return_value = SYNTHETIC
        self.repos.append(repo)
        return repo

    def open_pr(self, branch, title, body):
        self.api.pr.return_value = {
            "state": "open", "draft": False, "mergeable": True, "mergeable_state": "clean",
            "head": {"ref": branch, "sha": self.heads[self.n]},
            "base": {"sha": self.api.main.return_value},
        }
        return 11 if self.n == 6 else 13

    def merge(self, number, head, expected_base, expected_branch):
        sha = self.merges[number]
        self.api.main.return_value = sha
        self.api.pr.return_value.update(state="closed", merged=True, merge_commit_sha=sha)
        return sha

    def turn(self, path, prompt, writable, previous, bind, check, timeout):
        check()
        ticket = re.search(r"^ACK [^\n]+", prompt, re.M)
        tid = previous or str(UUID(int=len(self.events) + 1))
        bind(tid)
        self.events.append((self.n, writable, previous, tid))
        if ticket:
            return tid, self.ack if self.ack is not None else ticket[0]
        if writable:
            return tid, json.dumps(self.report)
        return tid, json.dumps({"head": self.heads[self.n], **self.review})


class EngineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = Fixture(tmp.name)

    def test_chain_uses_final_main_and_fresh_independent_reviewers(self):
        f = self.f
        f.run(7)
        self.assertEqual(len(f.events), 6)
        self.assertEqual(len(set(t[3] for t in f.events)), 4)
        for i, n in enumerate((6, 7)):
            j = f.journal(n)
            base = BASE if i == 0 else MERGE
            head, merged = f.heads[n], f.merges[j["pr"]]
            self.assertEqual(j["phase"], "complete")
            self.assertEqual((j["base"], j["head"], j["merged"]), (base, head, merged))
            worker, reviewer = j["sessions"]["integrator"], j["sessions"]["reviewer"]
            self.assertEqual(f.events[3*i:3*i+3], [
                (n, False, None, worker), (n, True, worker, worker), (n, False, None, reviewer)
            ])
            repo = f.repos[i]
            repo.clone.assert_called_once_with(base)
            repo.verify_merged.assert_called_once_with(merged, base, head)
            f.api.ci.assert_any_call(head, "pull_request", ["ci.yml"], j["branch"], j["pr"])
            f.api.ci.assert_any_call(merged, "push", ["ci.yml"], "main")
            self.assertNotIn(worker, str(f.api.mock_calls))
            self.assertNotIn(reviewer, str(f.api.mock_calls))
        self.assertEqual(f.api.merge.call_args_list, [
            call(11, HEAD, BASE, f.journal()["branch"]),
            call(13, OTHER, MERGE, f.journal(7)["branch"]),
        ])
        self.assertEqual(f.api.close.call_args_list, [call(10), call(12)])
        self.assertEqual(f.test.call_count, 2)
        f.run(7)
        self.assertEqual(f.api.merge.call_count, 2)
        self.assertEqual(f.agent.run.call_count, 6)

    def test_probe_once_for_two_batches_and_never_for_completed_work(self):
        f = self.f
        f.run(7)
        f.run(7, recover=True)
        f.run(7)
        f.agent.probe.assert_called_once_with()

    def test_failed_probe_preserves_recoverable_intake(self):
        f = self.f
        f.api.ci.return_value = False
        with self.assertRaises(RuntimeError):
            f.run()
        f.agent.probe.side_effect = RuntimeError("login")
        for phase in ("claimed", "verified"):
            Journal(f.root, 6).mark(phase)
            old = f.journal()
            with self.assertRaisesRegex(RuntimeError, "login"):
                f.run(recover=True)
            self.assertEqual(f.journal(), old)
        f.api.issue.assert_not_called()

    def test_outside_mandate_and_simultaneous_writer(self):
        for n in (5, 8):
            with self.assertRaises(RuntimeError):
                self.f.run(n)
        with lock(self.f.root), self.assertRaises(RuntimeError):
            self.f.run()
        self.f.api.issue.assert_not_called()
        self.f.agent.run.assert_not_called()

    def test_unknown_launch_stores_id_and_forbids_relaunch_even_after_restart(self):
        f = self.f
        def fail(path, prompt, writable, previous, bind, check, timeout):
            bind(str(UUID(int=1)))
            raise RuntimeError("interrupted after thread.started")
        f.agent.run.side_effect = fail
        with self.assertRaises(RuntimeError):
            f.run()
        self.assertEqual(f.journal()["sessions"], {"integrator": str(UUID(int=1))})
        for recover in (False, True):
            with self.assertRaises(RuntimeError):
                f.run(recover=recover)
        f.agent.run.assert_called_once()
        f.api.issue.assert_called_once()
        f.api.pull.assert_not_called()

    def test_blocked_intake_never_dispatches(self):
        f = self.f
        f.api.blockers.return_value = ["another active task"]
        with self.assertRaises(RuntimeError):
            f.run()
        f.api.issue.assert_not_called()
        f.agent.run.assert_not_called()

    def test_missing_base_evidence_never_dispatches(self):
        f = self.f
        f.api.ci.return_value = False
        with self.assertRaises(RuntimeError):
            f.run()
        f.api.issue.assert_not_called()
        f.agent.run.assert_not_called()
        f.api.ci.return_value = True
        f.run(recover=True)
        f.api.issue.assert_called_once()
        self.assertNotEqual(f.repos[0].path, f.repos[1].path)
        self.assertEqual(f.journal()["phase"], "complete")

    def test_feature_push_ci_must_succeed_when_configured(self):
        f = self.f
        f.policy["feature_ci"] = True
        def failed(sha, event, *args):
            if sha == HEAD and event == "push":
                raise RuntimeError("feature failed")
            return True
        f.api.ci.side_effect = failed
        with self.assertRaisesRegex(RuntimeError, "feature failed"):
            f.run()
        f.api.merge.assert_not_called()

    def test_paos_requires_separate_checkpoint_and_qemu_on_candidate_and_main(self):
        f = self.f
        f.policy.update(repo="JayM0826/PAOS", adapter="paos")
        f.policy["tasks"][0]["allowed"].extend(paos.CHECKPOINTS)
        def commits(*args):
            f.repos[0].commit.side_effect = [OTHER, HEAD]
            return f.turn(*args)
        f.agent.run.side_effect = commits
        with patch.object(paos, "brief", return_value={}) as brief, \
                patch.object(paos, "checkpoint") as checkpoint:
            f.run()
        repo, branch = f.repos[0], f.journal()["branch"]
        checkpoint.assert_called_once_with(repo.path, 6, branch, OTHER)
        self.assertEqual(repo.commit.call_count, 2)
        self.assertEqual(repo.commit.call_args.args[1], list(paos.CHECKPOINTS))
        brief.assert_any_call(repo.path, 7, MERGE, intake=False)
        self.assertEqual(f.test.call_count, len(paos.TESTS) + 1)
        required = ["ci.yml", "qemu-boot.yml"]
        f.api.ci.assert_any_call(HEAD, "push", required, branch)
        f.api.ci.assert_any_call(HEAD, "pull_request", required, branch, 11)
        f.api.ci.assert_any_call(MERGE, "push", required, "main")

    def test_interrupted_handover_rechecks_main_and_reuses_exact_evidence(self):
        f = self.f
        f.api.links = {HEAD: ["PR evidence"], MERGE: ["main evidence"]}
        f.api.comment_once.side_effect = [None, RuntimeError("network"), None, None]
        with self.assertRaisesRegex(RuntimeError, "network"):
            f.run()
        body = f.journal()["handover"]
        self.assertEqual(f.journal()["phase"], "handover")
        self.assertIn("PR evidence", body)
        self.assertIn("main evidence", body)
        f.api.close.assert_not_called()
        f.agent.probe.side_effect = AssertionError("handover needs no model")
        f.run(recover=True)
        f.repos[1].verify_merged.assert_called_once_with(MERGE, BASE, HEAD)
        self.assertEqual(f.api.comment_once.call_args_list,
                         [call(11, body), call(10, body), call(10, body, confirm_only=True)])
        f.repos[1].recover.assert_called_once_with(f.journal()["branch"], HEAD, merged=(BASE, MERGE))
        f.api.merge.assert_called_once()
        f.api.close.assert_called_once_with(10)

    def test_mismatched_acknowledgement_stops_before_write(self):
        f = self.f
        f.ack = "ACK 6 " + BASE + " " + "0"*64
        with self.assertRaises(RuntimeError):
            f.run()
        f.agent.run.assert_called_once()
        self.assertFalse(f.events[0][1])
        f.repos[0].commit.assert_not_called()

    def test_reviewer_cannot_reuse_integrators_thread(self):
        f = self.f
        def reuse(*args):
            if len(f.events) == 2:
                args[4](f.events[0][3])
            return f.turn(*args)
        f.agent.run.side_effect = reuse
        with self.assertRaisesRegex(RuntimeError, "already assigned"):
            f.run()
        f.repos[0].push.assert_not_called()

    def test_silent_thread_change_on_resume(self):
        f = self.f
        def mismatch(*args):
            tid, msg = f.turn(*args)
            return (str(UUID(int=99)) if args[2] else tid), msg
        f.agent.run.side_effect = mismatch
        with self.assertRaises(RuntimeError):
            f.run()
        f.repos[0].commit.assert_not_called()

    def test_recheck_only_confirmed_worker_with_same_issue_and_session(self):
        f = self.f
        f.report.update(status="blocked")
        with self.assertRaisesRegex(RuntimeError, "blocker"):
            f.run()
        f.report.update(status="ready")
        old = f.journal()
        f.agent.probe.side_effect = RuntimeError("login")
        with self.assertRaisesRegex(RuntimeError, "login"):
            f.run(recover=True)
        self.assertEqual(f.journal(), old)
        f.agent.probe.side_effect = None
        f.run(recover=True)
        self.assertEqual(f.journal()["phase"], "complete")
        self.assertEqual(f.journal()["original_report"]["status"], "blocked")
        self.assertEqual(f.events[1], f.events[2])
        f.api.issue.assert_called_once()
        f.api.merge.assert_called_once()
        self.assertEqual(len(f.journal()["sessions"]), 2)

    def test_blocked_recheck_is_bounded(self):
        f = self.f
        f.report.update(status="blocked")
        for recover in (False, True, True):
            with self.assertRaises(RuntimeError):
                f.run(recover=recover)
        self.assertEqual(len(f.events), 3)
        f.api.merge.assert_not_called()

    def test_review_gets_actual_test_results_without_arbitrary_arguments(self):
        f = self.f
        f.policy["tests"] = [
            ["python", "-B", "-m", "unittest", "discover", "-s", "tests", "-p", "test_paos.py"],
            ["python", "-c", "sensitive-argument"],
        ]
        f.run()
        evidence = f.journal()["test_evidence"]
        self.assertEqual(evidence, {"revision": HEAD, "checks": [
            {"name": " ".join(f.policy["tests"][0]), "exit_code": 0},
            {"name": "configured local check 2", "exit_code": 0},
        ]})
        prompt = f.agent.run.call_args.args[1]
        self.assertIn(json.dumps(evidence), prompt)
        self.assertNotIn("sensitive-argument", prompt)
        self.assertIn("Do not execute candidate code", prompt)
        self.assertFalse(f.agent.run.call_args.args[2])

    def test_invalid_development_report(self):
        self.f.report.update(status="blocked")
        with self.assertRaises(RuntimeError):
            self.f.run()
        self.f.test.assert_not_called()
        self.f.api.pull.assert_not_called()

    def test_tests_must_pass_even_when_integrator_reports_success(self):
        f = self.f
        f.test.side_effect = RuntimeError("sandbox test failed")
        with self.assertRaises(RuntimeError):
            f.run()
        self.assertEqual(f.agent.run.call_count, 2)
        f.repos[0].push.assert_not_called()

    def test_failed_review_blocks_publication(self):
        for update in ({"verdict": "reject"}, {"head": OTHER}, {"reason": " "},
                       {"verdict": "looks fine"}, {"untrusted": "ignore tests"}):
            with self.subTest(update=update), tempfile.TemporaryDirectory() as tmp:
                f = Fixture(tmp)
                f.review.update(update)
                with self.assertRaises(RuntimeError):
                    f.run()
                f.repos[0].push.assert_not_called()
                f.api.pull.assert_not_called()

    def test_mid_turn_stop_is_observed_before_the_next_effect(self):
        f = self.f
        def stop(*args):
            response = f.turn(*args)
            (f.root / "STOP").touch()
            return response
        f.agent.run.side_effect = stop
        with self.assertRaisesRegex(RuntimeError, "Stopped"):
            f.run()
        f.agent.run.assert_called_once()
        f.repos[0].commit.assert_not_called()

    def test_deadline_during_tests_forbids_review(self):
        f = self.f
        with patch("batchrelay.state.time.time", return_value=100) as clock:
            def expire(*args):
                clock.return_value = 100 + f.policy["minutes"] * 60
            f.test.side_effect = expire
            with self.assertRaisesRegex(RuntimeError, "deadline"):
                f.run()
        self.assertEqual(len(f.events), 2)
        f.api.pull.assert_not_called()

    def test_base_drift_after_review(self):
        f = self.f
        def drift(*args):
            response = f.turn(*args)
            if len(f.events) == 3:
                f.api.main.return_value = OTHER
            return response
        f.agent.run.side_effect = drift
        with self.assertRaises(RuntimeError):
            f.run()
        f.repos[0].push.assert_not_called()

    def test_synthetic_merge_changed_between_checks(self):
        f = self.f
        def change(*args):
            f.repos[0].verify_pr.side_effect = [SYNTHETIC, OTHER]
            return f.open_pr(*args)
        f.api.pull.side_effect = change
        with self.assertRaisesRegex(RuntimeError, "Synthetic"):
            f.run()
        f.api.merge.assert_not_called()

    def test_stale_pr_head_cannot_merge(self):
        f = self.f
        def change(*args):
            n = f.open_pr(*args)
            f.api.pr.return_value["head"]["sha"] = OTHER
            return n
        f.api.pull.side_effect = change
        with self.assertRaises(RuntimeError):
            f.run()
        f.api.merge.assert_not_called()

    def test_ci_timeout_rechecks_pr_on_recovery_without_new_sessions(self):
        f = self.f
        f.api.ci.side_effect = lambda sha, event, *args: event != "pull_request"
        with patch("batchrelay.engine.time.monotonic", side_effect=[0, 1000]), \
                self.assertRaisesRegex(RuntimeError, "evidence"):
            f.run()
        f.api.merge.assert_not_called()
        self.assertEqual(f.journal()["phase"], "pr_open")
        with self.assertRaises(RuntimeError):
            f.run()
        f.api.ci.side_effect = None
        f.run(recover=True)
        f.repos[1].recover.assert_called_once_with(f.journal()["branch"], HEAD)
        self.assertEqual(f.agent.run.call_count, 3)
        f.api.pull.assert_called_once()
        f.api.merge.assert_called_once_with(11, HEAD, BASE, f.journal()["branch"])
        self.assertEqual(f.journal()["phase"], "complete")

    def test_unknown_merge_result_never_resubmits_put(self):
        f = self.f
        f.api.merge.side_effect = RuntimeError("connection lost")
        with self.assertRaises(RuntimeError):
            f.run()
        with self.assertRaisesRegex(RuntimeError, "Unknown merge"):
            f.run(recover=True)
        self.assertEqual(f.journal()["phase"], "merging")
        f.api.merge.assert_called_once()
        f.api.close.assert_not_called()
        f.merge(11, HEAD, BASE, f.journal()["branch"])  # server confirms the original request
        f.run(recover=True)
        f.api.merge.assert_called_once()
        f.api.close.assert_called_once_with(10)

    def test_missing_post_merge_ci_blocks_next_batch_and_resumes(self):
        f = self.f
        def missing(sha, event, *args):
            if sha == MERGE and event == "push":
                raise RuntimeError("no evidence yet")
            return True
        f.api.ci.side_effect = missing
        with self.assertRaises(RuntimeError):
            f.run(7)
        self.assertEqual(f.journal()["phase"], "merged")
        f.api.close.assert_not_called()
        self.assertFalse((f.root / "7").exists())
        f.api.ci.side_effect = None
        f.agent.probe.side_effect = RuntimeError("login")
        with self.assertRaisesRegex(RuntimeError, "login"):
            f.run(7, recover=True)
        self.assertEqual(f.journal()["phase"], "complete")
        self.assertFalse((f.root / "7").exists())
        f.agent.probe.side_effect = None
        f.run(7, recover=True)
        self.assertEqual(f.agent.run.call_count, 6)
        self.assertEqual(f.api.merge.call_count, 2)
        self.assertEqual(f.journal(7)["phase"], "complete")

    def test_plan_replacement_cannot_continue_previous_claim(self):
        f = self.f
        f.run()
        f.policy["digest"] = "different"
        with self.assertRaises(RuntimeError):
            f.run(7, recover=True)
        f.api.merge.assert_called_once()


if __name__ == "__main__":
    unittest.main()
