"""Opt-in repair must pass every gate again on the changed candidate."""
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from batchrelay.resources import policy

if __package__:
    from .test_engine import BASE, HEAD, OTHER, Fixture
else:
    from test_engine import BASE, HEAD, OTHER, Fixture


class RepairFixture(Fixture):
    def __init__(self, directory):
        super().__init__(directory)
        self.policy["pool"] = policy({"max_revisions": 1})
        self.policy["tasks"][0]["allowed"] = ["src/", "tests/regression.py"]
        self.policy["tests"].append(["python", "-B", "tests/regression.py"])
        self.review = dict(verdict="reject", reason="Missing regression for empty input")
        self.second_review = dict(verdict="approve", reason="Regression verified")
        self.repair_paths = ["tests/regression.py"]

    def checkout(self, path, url, branch):
        repo = super().checkout(path, url, branch)

        def commit(subject, allowed, exclude=()):
            if repo.commit.call_count == 1 and "modules" not in self.policy["tasks"][0]:
                return HEAD
            self.heads[self.n] = OTHER
            return OTHER

        def paths(old, new):
            if old == HEAD and new == OTHER:
                return self.repair_paths
            return ["src/demo.py"] + (self.repair_paths if new == OTHER else [])

        repo.squash.side_effect = lambda base, head, title: head
        repo.commit.side_effect = commit
        repo.paths.side_effect = paths
        return repo

    def turn(self, path, prompt, writable, previous, *args):
        if previous and not writable:
            self.review = self.second_review
        return super().turn(path, prompt, writable, previous, *args)


class RevisionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = RepairFixture(tmp.name)

    def assert_stopped(self, turns):
        with self.assertRaises(RuntimeError):
            self.f.run()
        self.assertEqual(len(self.f.events), turns)
        self.f.repos[0].push.assert_not_called()
        self.f.api.pull.assert_not_called()
        self.f.api.merge.assert_not_called()

    def test_only_changed_retested_candidate_approved_by_original_reviewer_is_published(self):
        f = self.f
        reason = f.review["reason"]
        f.run()
        data = f.journal()
        self.assertEqual(data["phase"], "complete")
        roles = data["sessions"]
        worker, reviewer, repair = (roles[r] for r in ("integrator", "reviewer", "repair-1"))
        self.assertEqual(len({worker, reviewer, repair}), 3)
        self.assertEqual(f.events, [
            (6, False, None, worker), (6, True, worker, worker),
            (6, False, None, reviewer), (6, True, None, repair),
            (6, False, reviewer, reviewer),
        ])
        repair_prompt = f.agent.run.call_args_list[3].args[1]
        self.assertIn(reason, repair_prompt)
        self.assertIn(HEAD, repair_prompt)
        self.assertIn(OTHER, f.agent.run.call_args_list[4].args[1])
        repo = f.repos[0]
        self.assertEqual(repo.commit.call_count, 2)
        self.assertEqual(repo.commit.call_args.args[1], f.policy["tasks"][0]["allowed"])
        repo.paths.assert_any_call(HEAD, OTHER)
        repo.diff.assert_has_calls([call(BASE, HEAD), call(BASE, OTHER)], any_order=True)
        self.assertEqual([c.args[2] for c in f.test.call_args_list], f.policy["tests"] * 2)
        self.assertEqual(len(data["revisions"]), 1)
        rejected = data["revisions"][0]
        self.assertEqual((rejected["head"], rejected["reason"]), (HEAD, reason))
        self.assertEqual(rejected["test_evidence"]["revision"], HEAD)
        self.assertEqual(data["test_evidence"]["revision"], OTHER)
        self.assertEqual(data["review"]["head"], OTHER)
        self.assertEqual(data["review"]["verdict"], "approve")
        repo.push.assert_called_once_with(OTHER)
        f.api.merge.assert_called_once_with(11, OTHER, BASE, data["branch"])

    def test_modular_repair_stays_within_union_and_repeats_module_checks(self):
        f = self.f
        f.policy["pool"].update(max_agents=1, cpu_limit_percent=0)
        check = ["python", "-B", "local.py"]
        f.policy["tasks"][0]["modules"] = [
            dict(id="demo", goal="input", allowed=["src/demo.py"], tests=[check]),
            dict(id="tests", goal="regression", allowed=["tests/regression.py"]),
        ]
        with patch("batchrelay.modules.module_repo") as clone, \
                patch("batchrelay.modules.integrate", side_effect=["f" * 40, HEAD]):
            clone.return_value.assert_clean = Mock()
            clone.return_value.commit.return_value = "1" * 40
            f.run()
        repo = f.repos[0]
        repo.commit.assert_called_once()
        self.assertEqual(repo.commit.call_args.args[1], ["src/demo.py", "tests/regression.py"])
        self.assertNotIn('"src/"', f.agent.run.call_args_list[-2].args[1])
        commands = [c.args[2] for c in f.test.call_args_list]
        self.assertEqual(commands, [check] + (f.policy["tests"] + [check]) * 2)
        repo.push.assert_called_once_with(OTHER)

    def test_rejection_with_credentials_stops_without_relay_or_publication(self):
        f = self.f
        f.review["reason"] = "Found API_KEY=private-example-value in logs"
        self.assert_stopped(3)
        self.assertNotIn("repair-1", f.journal()["sessions"])
        self.assertNotIn("private-example-value", str(f.agent.run.call_args_list))
        self.assertNotIn("private-example-value", str(f.api.mock_calls))

    def test_exhaustion_stops_without_replaying_after_restart(self):
        f = self.f
        f.second_review["verdict"] = "reject"
        self.assert_stopped(5)
        with self.assertRaises(RuntimeError):
            f.run(recover=True)
        self.assertEqual(len(f.events), 5)
        self.assertEqual(f.repos[0].commit.call_count, 2)

    def test_reject_for_another_revision_cannot_authorize_repair(self):
        self.f.review["head"] = OTHER
        self.assert_stopped(3)

    def test_only_an_explicit_reject_can_start_a_repair(self):
        self.f.review["verdict"] = "needs changes"
        self.assert_stopped(3)

    def test_old_approval_cannot_publish_the_repair(self):
        self.f.second_review["head"] = HEAD
        self.assert_stopped(5)

    def test_new_hash_with_unchanged_tree_is_not_a_repair(self):
        self.f.repair_paths = []
        self.assert_stopped(4)
        self.f.repos[0].paths.assert_any_call(HEAD, OTHER)
        self.assertEqual(self.f.test.call_count, 2)

    def test_repair_needs_budget_for_both_write_and_followup_review(self):
        self.f.policy["pool"]["max_turns"] = 4
        self.assert_stopped(3)
        self.f.repos[0].commit.assert_called_once()

    def test_no_repair_when_explicitly_disabled(self):
        self.f.policy["pool"]["max_revisions"] = 0
        self.assert_stopped(3)

    def test_failing_retest_prevents_second_review(self):
        self.f.test.side_effect = [None, None, None, RuntimeError("regression failed")]
        self.assert_stopped(4)
        self.assertEqual(self.f.test.call_count, 4)
