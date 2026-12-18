"""PAOS retains a sole checkpoint writer and a lower local concurrency ceiling."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from batchrelay import paos
from batchrelay.resources import policy

if __package__:
    from .test_engine import BASE, HEAD, OTHER, Fixture
else:
    from test_engine import BASE, HEAD, OTHER, Fixture


CODE = "1" * 40
REVISED = "2" * 40


class PaosPool(Fixture):
    def __init__(self, root):
        super().__init__(root)
        self.policy.update(repo="JayM0826/PAOS", adapter="paos",
                           pool=policy({"max_agents": 8, "max_revisions": 1}))
        self.policy["tasks"][0].update(
            allowed=["src/", *paos.CHECKPOINTS], modules=[
                dict(id=name, allowed=["src/" + name], goal=name) for name in ("one", "two")])

    def checkout(self, *args):
        repo = super().checkout(*args)
        repo.squash.side_effect = [CODE, REVISED]
        repo._changes.return_value = getattr(self, "repair_files", ["src/one"])

        def commit(subject, allowed, exclude=()):
            if exclude:
                return "3" * 40
            if repo.commit.call_count > 1:
                self.heads[6] = OTHER
            return self.heads[6]
        repo.commit.side_effect = commit
        return repo

    def turn(self, path, prompt, writable, previous, *args):
        if "Independent read-only source review" in prompt:
            self.review = {"verdict": "approve" if previous else "reject",
                           "reason": "Check edge case in first implementation"}
        return super().turn(path, prompt, writable, previous, *args)


class ParallelPaos(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.f = PaosPool(folder.name)
        self.enterContext(patch.object(paos, "brief", return_value={"agent_limit": 1}))
        self.checkpoint = self.enterContext(patch.object(paos, "checkpoint"))
        clone = self.enterContext(patch("batchrelay.modules.module_repo"))
        clone.return_value.assert_clean = Mock()
        clone.return_value.commit.return_value = "4" * 40
        self.enterContext(patch("batchrelay.modules.integrate", side_effect=["5" * 40, "6" * 40]))

    def test_repair_replaces_unpublished_checkpoint_before_independent_recheck(self):
        f = self.f
        f.run()
        state = f.journal()
        repo = f.repos[0]
        self.assertEqual((state["pool_limit"], state["peak_workers"], state["turns"]), (1, 1, 8))
        repo.rewind_checkpoint.assert_called_once_with(HEAD, CODE, paos.CHECKPOINTS)
        self.assertEqual(repo.squash.call_count, 2)
        self.assertEqual([c.args[-1] for c in self.checkpoint.call_args_list], [CODE, REVISED])
        self.assertEqual([c.args[1] for c in repo.commit.call_args_list],
                         [list(paos.CHECKPOINTS), ["src/one", "src/two"], list(paos.CHECKPOINTS)])
        turns = f.agent.run.call_args_list
        for index in (1, 2, 5):
            self.assertIn(paos.WORK_RULES, turns[index].args[1])
            self.assertNotIn("BASELINE_SHA", turns[index].args[1])
        for index in (3, 6):
            self.assertIn("BASELINE_SHA", turns[index].args[1])
            self.assertEqual(f.events[index][2], state["sessions"]["integrator"])
        self.assertEqual(f.events[7][2], state["sessions"]["reviewer"])
        self.assertEqual(f.test.call_count, 2 * (1 + len(paos.TESTS)))
        repo.push.assert_called_once_with(OTHER)
        f.api.merge.assert_called_once_with(11, OTHER, BASE, state["branch"])

    def test_record_only_repair_keeps_the_implementation_sha(self):
        f = self.f
        f.repair_files = []
        f.run()
        repo = f.repos[0]
        repo.squash.assert_called_once()
        self.assertEqual([c.args[-1] for c in self.checkpoint.call_args_list], [CODE, CODE])
        self.assertEqual(repo.commit.call_count, 2)
        repo.push.assert_called_once_with(OTHER)

    def test_insufficient_budget_for_recreating_checkpoint_stops_before_repair(self):
        self.f.policy["pool"]["max_turns"] = 7
        with self.assertRaisesRegex(RuntimeError, "Insufficient budget"):
            self.f.run()
        self.f.repos[0].rewind_checkpoint.assert_not_called()
        self.f.api.pull.assert_not_called()
        self.assertEqual(len(self.f.events), 5)

    def test_only_exact_just_closed_issue_is_polled_and_never_ignored(self):
        f = Fixture(self.f.root.parent)
        f.policy["pool"] = policy({})
        f.run()
        old = "Open BatchRelay issue #10"
        f.api.blockers.side_effect = [[old], ["Blocking label on #10"]]
        with patch("batchrelay.engine.time.sleep") as delay, self.assertRaisesRegex(
                RuntimeError, "Blocking label"):
            f.run(7)
        delay.assert_called_once_with(1)
        self.assertEqual(f.api.issue.call_count, 1)
        f.api.blockers.side_effect = [[old], []] + [[]] * 12
        with patch("batchrelay.engine.time.sleep"):
            f.run(7, recover=True)
        self.assertEqual(f.api.issue.call_count, 2)
        self.assertEqual(f.api.merge.call_count, 2)
        prompt = f.agent.run.call_args_list[3].args[1]
        self.assertIn('"integration"', prompt)
        self.assertIn(HEAD, prompt)
        self.assertNotIn(f.journal()["sessions"]["integrator"], prompt)

    def test_next_batch_refuses_corrupt_handover(self):
        f = Fixture(self.f.root.parent)
        f.policy["pool"] = policy({})
        f.run()
        prior = f.journal()
        ref = prior["integration_ref"]
        path = Path(f.root, "6", "context", "integration", ref + ".json")
        path.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "mismatch"):
            f.run(7)
        self.assertEqual(len(f.events), 3)
        self.assertEqual(f.api.issue.call_count, 1)
        self.assertEqual(f.api.merge.call_count, 1)
