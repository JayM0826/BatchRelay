"""PR polling may overlap trusted checks. Neither gate can authorize the other."""
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import call

from batchrelay import paos
from batchrelay.github import TerminalGitHubError
from batchrelay.state import Journal

if __package__:
    from .test_engine import Fixture, HEAD, OTHER
else:
    from test_engine import Fixture, HEAD, OTHER


class OverlapTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.f = Fixture(temp.name)
        self.checks = [["python", "-B", "compat.py"], ["python", "-B", "lint.py"]]
        self.f.policy["ci_checks"] = self.checks

    def test_both_gates_active_before_either_can_finish(self):
        checking, polling, finished = Event(), Event(), Event()
        f = self.f

        def check(exe, path, argv, stop, seconds):
            stop()
            if argv == self.checks[0]:
                checking.set()
                self.assertTrue(polling.wait(10))
            if argv == self.checks[1]:
                finished.set()

        def remote(sha, event, *args):
            if event == "pull_request":
                polling.set()
                self.assertTrue(checking.wait(10))
            return True

        def merge(*args):
            self.assertTrue(finished.is_set())
            self.assertEqual(f.journal()["ci_check_evidence"]["revision"], HEAD)
            return f.merge(*args)

        f.test.side_effect = check
        f.api.ci.side_effect = remote
        f.api.merge.side_effect = merge
        f.run()
        self.assertEqual([c.args[2] for c in f.test.call_args_list], f.policy["tests"] + self.checks)
        self.assertEqual(f.journal()["phase"], "complete")

    def test_failure_prevents_merge_and_recovery_runs_all_extra_checks(self):
        f = self.f

        def fail(exe, path, argv, stop, seconds):
            if argv == self.checks[1]:
                raise RuntimeError("extra check failed")

        f.test.side_effect = fail
        with self.assertRaisesRegex(RuntimeError, "extra check failed"):
            f.run()
        f.api.merge.assert_not_called()
        self.assertEqual(f.journal()["phase"], "pr_open")
        self.assertNotIn("ci_check_evidence", f.journal())
        f.test.reset_mock(side_effect=True)
        f.run(recover=True)
        self.assertEqual([c.args[2] for c in f.test.call_args_list], self.checks)
        f.api.pull.assert_called_once()
        f.api.merge.assert_called_once()

    def test_remote_failure_cancels_remaining_checks(self):
        f = self.f
        entered = Event()

        def fail(sha, event, *args):
            if event == "pull_request":
                self.assertTrue(entered.wait(10))
                raise RuntimeError("red CI")
            return True

        def check(exe, path, argv, stop, seconds):
            if argv == self.checks[0]:
                entered.set()
                for _ in range(500):
                    stop()
                    Event().wait(.01)
                self.fail("no cancellation")

        f.api.ci.side_effect, f.test.side_effect = fail, check
        with self.assertRaisesRegex(RuntimeError, "red CI"):
            f.run()
        f.api.merge.assert_not_called()
        self.assertEqual(f.test.call_count, 2)

    def test_recovered_merge_requires_extra_evidence_for_the_actual_head(self):
        f = self.f
        f.api.merge.side_effect = RuntimeError("unknown merge")
        with self.assertRaisesRegex(RuntimeError, "unknown merge"):
            f.run()
        Journal(f.root, 6).update(ci_check_evidence={"revision": OTHER})
        with self.assertRaisesRegex(RuntimeError, "evidence"):
            f.run(recover=True)
        f.api.merge.assert_called_once()
        f.api.close.assert_not_called()

    def test_lost_close_reconciles_without_another_mutation(self):
        f = self.f
        f.policy["recovery_policy"] = {"attempts": 1}
        f.api.close.side_effect = [RuntimeError("lost response"), None]
        f.run()
        self.assertEqual(f.api.close.call_args_list, [call(10), call(10, confirm_only=True)])
        self.assertEqual(f.api.comment_once.call_count, 2)
        self.assertEqual(f.journal()["auto_recoveries"], 1)
        self.assertEqual(f.journal()["phase"], "complete")
        f.api.merge.assert_called_once()

    def test_terminal_rate_limit_does_not_enter_another_attempt(self):
        f = self.f
        f.policy["recovery_policy"] = {"attempts": 3}
        f.api.main.side_effect = TerminalGitHubError("rate limited")
        with self.assertRaises(TerminalGitHubError):
            f.run()
        f.api.main.assert_called_once()
        f.api.issue.assert_not_called()
        self.assertNotIn("recovery_attempts", f.journal())

    def test_paos_input_cache_changes_still_require_qemu(self):
        for name in (".github/actions/paos-input-cache/action.yml", "tools/paos_input_cache.py",
                     "tools/test_paos_input_cache.py"):
            self.assertIn("qemu-boot.yml", paos.workflows([name], 18))
        self.assertEqual(paos.workflows(["README.md"], 18), ["ci.yml"])
