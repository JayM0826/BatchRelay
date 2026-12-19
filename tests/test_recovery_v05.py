"""Cut power at durable boundaries. Each attempt constructs a new Engine."""
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from batchrelay import paos
from batchrelay.config import parse
from batchrelay.resources import policy
from batchrelay.state import Journal

if __package__:
    from .test_engine import BASE, HEAD, OTHER, Fixture
else:
    from test_engine import BASE, HEAD, OTHER, Fixture


class PolicyBounds(TestCase):
    def load(self, **updates):
        plan = dict(repo="demo/demo", branch="main", first=1, revision=BASE,
                    tests=[["python", "-V"]], workflows=["ci.yml"],
                    tasks=[{"goal": "sample", "allowed": ["example/"]}])
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "plan.json"
            path.write_text(json.dumps(plan | updates), encoding="utf8")
            return parse(path)

    def test_recovery_is_opt_in_and_bounded(self):
        self.assertNotIn("recovery_policy", self.load())
        for item in ({"attempts": 1}, {"attempts": 3, "restart_unpublished": True}):
            self.assertEqual(self.load(recovery_policy=item)["recovery_policy"], item)
        for item in (None, [], {}, {"attempts": True}, {"attempts": 0}, {"attempts": 4},
                     {"attempts": 1.5}, {"attempts": 1, "restart_unpublished": 1},
                     {"attempts": 2, "replay_unknown_posts": True}):
            with self.subTest(policy=item), self.assertRaises(RuntimeError):
                self.load(recovery_policy=item)

    def test_ci_check_count_and_argv(self):
        checks = [["python", "-B", f"extra{i}.py"] for i in range(16)]
        self.assertEqual(self.load(ci_checks=checks)["ci_checks"], checks)
        for value in (None, True, [], checks + [["extra"]], ["cmd"], [[]],
                      [["python", ""]], [["bad\0argument"]], [["command", 1]]):
            with self.subTest(checks=value), self.assertRaises(RuntimeError):
                self.load(ci_checks=value)
        with self.assertRaises(RuntimeError):
            self.load(ci_checks=checks, tests=[])


class Restart(Fixture):
    def __init__(self, directory):
        super().__init__(directory)
        self.policy["tests"].append(["python", "-B", "second.py"])
        self.policy["pool"] = policy({"max_agents": 2, "max_turns": 10})
        self.api.find_issue.return_value = 10
        self.api.find_pull.return_value = None
        self.remote = None
        self.pushes = []

    def checkout(self, *args):
        repo = super().checkout(*args)
        repo.push.side_effect = self.push
        repo.remote_tip.side_effect = lambda branch: self.remote
        return repo

    def push(self, head):
        self.pushes.append(head)
        self.remote = head


@contextmanager
def interrupt_at(phase):
    """The journal was flushed but the next instruction never ran."""
    mark = Journal.mark
    armed = True

    def crash(j, step, **fields):
        nonlocal armed
        mark(j, step, **fields)
        if step == phase and armed:
            armed = False
            raise RuntimeError("interrupted at " + phase)

    with patch.object(Journal, "mark", crash):
        yield


class Recovery(TestCase):
    def fixture(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Restart(tmp.name)

    def pause(self, phase):
        f = self.fixture()
        with interrupt_at(phase), self.assertRaisesRegex(RuntimeError, "interrupted at " + phase):
            f.run()
        self.assertEqual(f.journal()["phase"], phase)
        return f

    def test_clean_candidate_restarts_retest_and_review_without_new_writer(self):
        for phase in ("candidate", "tested", "reviewing", "reviewed"):
            with self.subTest(phase=phase):
                f = self.pause(phase)
                before = f.journal()
                with self.assertRaises(RuntimeError):
                    f.run()  # Never treat an existing claim as a new plan.
                f.test.reset_mock()
                f.agent.run.reset_mock()
                f.agent.probe.reset_mock()
                f.run(recover=True)
                after = f.journal()
                self.assertEqual(after["phase"], "complete")
                self.assertEqual(after["deadline"], before["deadline"])
                self.assertEqual(after["head"], HEAD)
                self.assertEqual(after["review"]["head"], HEAD)
                self.assertEqual(after["test_evidence"]["revision"], HEAD)
                self.assertEqual([c.args[2] for c in f.test.call_args_list], f.policy["tests"])
                f.agent.probe.assert_called_once_with()
                f.agent.run.assert_called_once()
                self.assertFalse(f.agent.run.call_args.args[2])
                self.assertIsNone(f.agent.run.call_args.args[3])
                self.assertIn("Independent read-only", f.agent.run.call_args.args[1])
                self.assertNotEqual(after["sessions"]["integrator"], f.events[-1][3])
                self.assertNotIn(f.events[-1][3], before["sessions"].values())
                f.api.issue.assert_called_once()
                self.assertEqual(f.pushes, [HEAD])
                f.api.merge.assert_called_once_with(11, HEAD, BASE, before["branch"])

    def test_auto_recovery_retries_the_entire_suite_without_new_writer(self):
        f = self.fixture()
        f.policy["recovery_policy"] = {"attempts": 1, "restart_unpublished": False}
        f.test.side_effect = [None, RuntimeError("sandbox interrupted"), None, None]
        f.run()
        state = f.journal()
        self.assertEqual(state["phase"], "complete")
        self.assertEqual((state["recovery_attempts"], state["auto_recoveries"]), (1, 1))
        self.assertEqual([c.args[2] for c in f.test.call_args_list], f.policy["tests"] * 2)
        self.assertEqual(state["turns"], 3)
        self.assertEqual(len([e for e in f.events if e[1]]), 1)
        self.assertEqual(f.pushes, [HEAD])
        f.api.merge.assert_called_once()

    def test_auto_budget_is_shared_with_explicit_recovery(self):
        f = self.fixture()
        f.policy["recovery_policy"] = {"attempts": 1, "restart_unpublished": False}
        f.test.side_effect = RuntimeError("still broken")
        with self.assertRaises(RuntimeError):
            f.run()
        self.assertEqual(f.test.call_count, 2)
        f.test.side_effect = None
        with self.assertRaises(RuntimeError):
            f.run(recover=True)
        self.assertEqual(f.test.call_count, 2)
        self.assertEqual(f.agent.run.call_count, 2)
        self.assertFalse(f.pushes)
        f.api.pull.assert_not_called()

    def test_manual_recovery_has_a_finite_limit(self):
        f = self.fixture()
        f.test.side_effect = RuntimeError("still broken")
        for attempt in range(4):
            with self.assertRaises(RuntimeError):
                f.run(recover=bool(attempt))
        self.assertEqual(f.test.call_count, 3)  # Initial gate and two retries.
        f.api.issue.assert_called_once()
        self.assertFalse(f.pushes)

    def test_failed_probe_preserves_candidate_and_recovery_budget(self):
        f = self.pause("candidate")
        state = f.journal()
        f.agent.probe.side_effect = RuntimeError("probe interrupted")
        with self.assertRaisesRegex(RuntimeError, "probe interrupted"):
            f.run(recover=True)
        self.assertEqual(f.journal(), state)
        f.test.assert_not_called()
        self.assertFalse(f.pushes)

    def test_refuse_drift_corrupt_assignment_and_stale_evidence(self):
        for case in ("main", "plan", "branch", "paths", "ci", "blocker", "workspace",
                     "assignment", "stop", "deadline"):
            with self.subTest(case=case):
                f = self.pause("candidate")
                j = Journal(f.root, 6)
                if case == "main":
                    f.api.main.return_value = OTHER
                elif case == "plan":
                    f.policy["digest"] = "changed"
                elif case == "branch":
                    j.update(branch="relay/batch-7-" + BASE[:10])
                elif case == "paths":
                    j.update(paths=["other.py"])
                elif case == "ci":
                    f.api.ci.return_value = False
                elif case == "blocker":
                    f.api.blockers.return_value = ["other task"]
                elif case == "workspace":
                    j.update(workspace="../other")
                elif case == "assignment":
                    path = j.dir / "context" / "assignment" / (j.data["assignment_ref"] + ".json")
                    path.write_text("{}", encoding="utf8")
                elif case == "stop":
                    (f.root / "STOP").touch()
                else:
                    j.update(deadline=1)
                with self.assertRaises(RuntimeError):
                    f.run(recover=True)
                f.test.assert_not_called()
                self.assertEqual(f.agent.run.call_count, 2)
                self.assertFalse(f.pushes)
                f.api.pull.assert_not_called()

    def test_old_approval_cannot_outlive_failed_recheck(self):
        f = self.pause("reviewed")
        self.assertEqual(f.journal()["review"]["verdict"], "approve")
        f.test.side_effect = RuntimeError("new failure")
        with self.assertRaisesRegex(RuntimeError, "new failure"):
            f.run(recover=True)
        self.assertFalse(f.pushes)
        f.api.merge.assert_not_called()

    def test_spent_repair_budget_cannot_be_reset_by_recovery(self):
        f = self.fixture()
        f.review["verdict"] = "reject"
        with self.assertRaises(RuntimeError):
            f.run()
        self.assertEqual(f.journal()["phase"], "reviewed")
        f.review["verdict"] = "approve"
        with self.assertRaises(RuntimeError):
            f.run(recover=True)
        self.assertEqual(f.agent.run.call_count, 3)
        f.api.pull.assert_not_called()

    def test_paos_interrupted_repair_restores_last_complete_commit_pair(self):
        original, partial, final = ("1" * 40, "2" * 40, "3" * 40)

        class Repair(Restart):
            def checkout(self, *args):
                repo = super().checkout(*args)
                repo.paths.return_value = ["src/demo.py", *paos.CHECKPOINTS]
                repo.squash.side_effect = lambda base, head, title: head
                repo.restore_candidate.side_effect = lambda reference, *a, **kw: reference
                if len(self.repos) == 1:
                    # The first repair produced a new implementation, but its
                    # checkpoint commit never finished. Simulate process loss.
                    repo.commit.side_effect = [original, HEAD, partial, OSError("checkpoint lost")]
                else:
                    repo.commit.side_effect = [final, OTHER]
                return repo

        f = Repair(self.enterContext(tempfile.TemporaryDirectory()))
        f.policy.update(adapter="paos", repo="JayM0826/PAOS",
                        recovery_policy={"attempts": 1, "restart_unpublished": True})
        f.policy["pool"]["max_revisions"] = 1
        f.policy["tasks"][0]["allowed"].extend(paos.CHECKPOINTS)
        f.review["verdict"] = "reject"
        with patch.object(paos, "brief", return_value={"agent_limit": 2}), \
                patch.object(paos, "checkpoint") as checkpoint:
            with self.assertRaisesRegex(OSError, "checkpoint lost"):
                f.run()
            broken = f.journal()
            self.assertEqual((broken["implementation"], broken["head"]), (original, HEAD))
            self.assertEqual(checkpoint.call_args.args[3], partial)
            self.assertFalse(f.pushes)
            f.review["verdict"] = "approve"
            f.heads[6] = OTHER
            f.run(recover=True)

        restore = next(repo.restore_candidate for repo in f.repos if repo.restore_candidate.called)
        restore.assert_called_once()
        self.assertEqual(restore.call_args.args[3], HEAD)
        self.assertEqual(restore.call_args.kwargs["implementation"], original)
        self.assertEqual(restore.call_args.kwargs["checkpoints"], paos.CHECKPOINTS)
        state = f.journal()
        self.assertEqual((state["implementation"], state["head"]), (final, OTHER))
        self.assertEqual([r["head"] for r in state["revisions"]], [HEAD])
        self.assertEqual(state["review"]["head"], OTHER)
        self.assertEqual(state["test_evidence"]["revision"], OTHER)
        self.assertEqual(f.pushes, [OTHER])
        f.api.merge.assert_called_once()

    def lost_writer(self):
        f = self.fixture()

        def interrupted(*args):
            result = f.turn(*args)
            if args[2] and len(f.events) == 2:
                raise RuntimeError("no writer response")
            return result

        f.agent.run.side_effect = interrupted
        return f

    def test_unknown_writable_turn_is_not_blindly_replayed(self):
        f = self.lost_writer()
        with self.assertRaisesRegex(RuntimeError, "no writer response"):
            f.run()
        with self.assertRaises(RuntimeError):
            f.run(recover=True)
        self.assertEqual(f.agent.run.call_count, 2)
        f.test.assert_not_called()
        self.assertFalse(f.pushes)

    def test_opt_in_draft_restart_uses_new_checkout_and_sessions(self):
        f = self.lost_writer()
        f.policy["recovery_policy"] = {"attempts": 1, "restart_unpublished": True}
        f.run()
        first, second = [c.args for c in f.agent.run.call_args_list if c.args[2]]
        self.assertNotEqual(first[0], second[0])
        self.assertNotEqual(first[3], second[3])
        self.assertEqual([e[1] for e in f.events], [False, True, False, True, False])
        self.assertEqual(f.journal()["turns"], 5)
        f.repos[0].commit.assert_not_called()
        f.api.issue.assert_called_once()
        f.api.merge.assert_called_once()

    def test_draft_restart_respects_original_turn_budget(self):
        f = self.lost_writer()
        f.policy["recovery_policy"] = {"attempts": 1, "restart_unpublished": True}
        f.policy["pool"]["max_turns"] = 4
        with self.assertRaisesRegex(RuntimeError, "Insufficient budget"):
            f.run()
        self.assertEqual(f.agent.run.call_count, 2)
        self.assertFalse(f.pushes)

    def test_issue_response_lost_rebinds_only_the_exact_request(self):
        f = self.fixture()
        f.api.issue.side_effect = RuntimeError("lost issue reply")
        with self.assertRaisesRegex(RuntimeError, "lost issue reply"):
            f.run()
        self.assertEqual(f.journal()["phase"], "opening")
        f.run(recover=True)
        f.api.issue.assert_called_once()
        f.api.find_issue.assert_called_once_with(*f.api.issue.call_args.args)
        self.assertEqual(f.journal()["issue"], 10)
        self.assertEqual(f.journal()["phase"], "complete")

    def test_ambiguous_issue_never_replays_post_or_authorizes_work(self):
        for case in ("not_found", "ambiguous", "intent"):
            with self.subTest(case=case):
                f = self.pause("opening")
                if case == "ambiguous":
                    f.api.find_issue.side_effect = RuntimeError("duplicate issues")
                elif case == "not_found":
                    f.api.find_issue.return_value = None
                else:
                    Journal(f.root, 6).update(issue_intent="0" * 64)
                with self.assertRaises(RuntimeError):
                    f.run(recover=True)
                f.api.issue.assert_not_called()
                f.agent.run.assert_not_called()
                self.assertFalse(f.pushes)

    def test_interruption_after_confirmed_push_can_request_pr_once(self):
        f = self.pause("pushed")
        f.api.pull.assert_not_called()
        f.run(recover=True)
        self.assertEqual(f.journal()["phase"], "complete")
        f.api.pull.assert_called_once()
        self.assertEqual(f.pushes, [HEAD])
        self.assertEqual(f.agent.run.call_count, 3)
        f.api.merge.assert_called_once()

    def test_push_response_lost_requires_exact_remote_and_no_second_push(self):
        f = self.fixture()

        def lost_push(head):
            Restart.push(f, head)
            raise RuntimeError("lost push reply")

        f.push = lost_push
        with self.assertRaisesRegex(RuntimeError, "lost push reply"):
            f.run()
        self.assertEqual(f.journal()["phase"], "publishing")
        f.remote = OTHER
        with self.assertRaises(RuntimeError):
            f.run(recover=True)
        f.api.pull.assert_not_called()
        f.remote = HEAD
        f.run(recover=True)
        self.assertEqual(f.pushes, [HEAD])
        f.api.pull.assert_called_once()
        f.api.merge.assert_called_once()

    def lost_pr(self):
        f = self.fixture()

        def reply_lost(*args):
            f.api.find_pull.return_value = f.open_pr(*args)
            raise RuntimeError("lost PR reply")

        f.api.pull.side_effect = reply_lost
        with self.assertRaisesRegex(RuntimeError, "lost PR reply"):
            f.run()
        self.assertEqual(f.journal()["phase"], "requesting_pr")
        return f

    def test_unknown_pr_result_recovers_exact_pull_with_no_repeat_write(self):
        f = self.lost_pr()
        branch, title, body = f.api.pull.call_args.args
        f.run(recover=True)
        f.api.find_pull.assert_called_once_with(branch, HEAD, BASE, title, body)
        self.assertEqual(f.journal()["phase"], "complete")
        self.assertEqual(f.pushes, [HEAD])
        self.assertEqual(f.agent.run.call_count, 3)
        f.api.pull.assert_called_once()
        f.api.merge.assert_called_once_with(11, HEAD, BASE, branch)

    def test_ambiguous_pr_stale_remote_or_invalid_evidence_cannot_merge(self):
        for case in ("not_found", "ambiguous", "removed", "changed", "tests", "review", "intent"):
            with self.subTest(case=case):
                f = self.lost_pr()
                if case == "not_found":
                    f.api.find_pull.return_value = None
                elif case == "ambiguous":
                    f.api.find_pull.side_effect = RuntimeError("duplicate PRs")
                elif case == "tests":
                    Journal(f.root, 6).update(test_evidence={"revision": OTHER})
                elif case == "review":
                    Journal(f.root, 6).update(review=dict(head=OTHER, verdict="approve"))
                elif case == "intent":
                    Journal(f.root, 6).update(pull_intent="0" * 64)
                else:
                    f.remote = None if case == "removed" else OTHER
                with self.assertRaises(RuntimeError):
                    f.run(recover=True)
                self.assertEqual(f.pushes, [HEAD])
                self.assertEqual(f.agent.run.call_count, 3)
                f.api.pull.assert_called_once()
                f.api.merge.assert_not_called()
                f.api.close.assert_not_called()
