"""Exercise the full decision path, including a real disjoint Git advance mid-review."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import tempfile
from unittest import TestCase
from unittest.mock import patch

from batchrelay import __main__ as cli, config, metrics
from batchrelay.checks import env
from batchrelay.context import Context
from batchrelay.resources import policy
from batchrelay.state import Journal
from benchmarks import trial
if __package__:
    from .test_engine import BASE, HEAD, OTHER, Fixture
else:
    from test_engine import BASE, HEAD, OTHER, Fixture


class Delivery(TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.f = f = Fixture(directory.name)
        f.policy.update(pool=policy({"max_agents": 4, "max_turns": 8}),
                        reconcile_policy={"allowed": ["README.md"], "max_attempts": 1})
        self.new = "1" * 40

        def advance(path, prompt, writable, previous, *args):
            result = f.turn(path, prompt, writable, previous, *args)
            if len(f.events) == 3:
                f.api.main.return_value = self.new
            return result

        f.agent.run.side_effect = advance

    def transfer(self, *args, **kwargs):
        self.assertEqual(kwargs["head"], HEAD)
        self.assertEqual(kwargs["old_base"], BASE)
        self.assertEqual(kwargs["new_base"], self.new)
        self.f.heads[6] = OTHER
        return OTHER, OTHER, ["README.md"]

    def test_new_ticket_retest_rereview_and_unambiguous_restart(self):
        f = self.f
        f.heads[7] = "2" * 40
        f.api.observe_ci = None
        with patch("batchrelay.reconcile.rebuild", side_effect=self.transfer) as replay:
            f.run(7)
            f.run(7, recover=True)
            replay.assert_called_once()
        state = f.journal()
        self.assertEqual(state["base"], self.new)
        self.assertEqual(state["head"], OTHER)
        self.assertEqual(state["phase"], "complete")
        self.assertEqual(f.test.call_count, 3)
        self.assertEqual(f.api.merge.call_count, 2)
        self.assertEqual(state["turns"], 5)
        self.assertEqual(f.events[0][3], f.events[3][3])
        self.assertEqual(f.events[2][3], f.events[4][3])
        self.assertNotEqual(f.events[0][3], f.events[2][3])
        self.assertIsNone(f.api.observe_ci)
        self.assertEqual(state["review"]["head"], OTHER)
        self.assertEqual(state["test_evidence"]["revision"], OTHER)
        self.assertEqual(state["reconciliation"]["prior"]["review"]["head"], HEAD)
        self.assertEqual(state["reconciliation"]["prior"]["test_evidence"]["revision"], HEAD)
        store = Context(f.root / "6" / "context")
        self.assertEqual(store.get("assignment", state["assignment_ref"])["base"], self.new)
        self.assertEqual(store.get("assignment", state["reconciliation"]["prior"]["assignment_ref"])
                         ["base"], BASE)
        self.assertEqual(f.journal(7)["base"], state["merged"])
        f.repos[0].push.assert_not_called()
        f.repos[1].push.assert_called_once_with(OTHER)
        self.assertIn(self.new, f.api.pull.call_args_list[0].args[2])
        result = metrics.snapshot(Journal(f.root, 6))[0]
        self.assertEqual(result["reconciliations"]["count"], 1)
        self.assertEqual(result["quality"]["reviews"], 2)

    def test_recover_after_publication_retains_original_mandate(self):
        f = self.f
        f.api.comment_once.side_effect = RuntimeError("handover interrupted")
        with patch("batchrelay.reconcile.rebuild", side_effect=self.transfer):
            with self.assertRaisesRegex(RuntimeError, "handover interrupted"):
                f.run()
        f.api.comment_once.side_effect = None
        f.run(recover=True)
        self.assertEqual(f.journal()["phase"], "complete")
        self.assertEqual(f.api.merge.call_count, 1)
        self.assertEqual(f.agent.run.call_count, 5)
        f.policy["revision"] = self.new
        with self.assertRaisesRegex(RuntimeError, "another mandate"):
            f.run(recover=True)

    def test_failed_retest_never_publishes_prior_approval(self):
        f = self.f
        f.test.side_effect = [None, RuntimeError("failed again")]
        with patch("batchrelay.reconcile.rebuild", side_effect=self.transfer):
            with self.assertRaisesRegex(RuntimeError, "failed again"):
                f.run()
        self.assertIsNone(f.journal()["review"])
        self.assertIsNone(f.journal()["test_evidence"])
        f.api.pull.assert_not_called()
        f.api.merge.assert_not_called()

    def test_resume_never_substitutes_the_pre_drift_approval(self):
        f = self.f
        f.api.ci.side_effect = lambda sha, event, *args: event != "pull_request"
        with patch("batchrelay.reconcile.rebuild", side_effect=self.transfer), \
                patch("batchrelay.engine.time.monotonic", side_effect=[0, 0, 1000]), \
                self.assertRaisesRegex(RuntimeError, "evidence"):
            f.run()
        state = f.journal()
        self.assertEqual(state["phase"], "pr_open")
        prior = state["reconciliation"]["prior"]
        f.api.ci.side_effect = None
        for key, value in (("review", prior["review"]), ("test_evidence", prior["test_evidence"]),
                           ("passed", 0), ("required", [])):
            with self.subTest(key=key):
                Journal(f.root, 6).update(**{key: value})
                with self.assertRaisesRegex(RuntimeError, "Delivery evidence"):
                    f.run(recover=True)
                f.api.merge.assert_not_called()
                Journal(f.root, 6).update(**{key: state[key]})
        f.run(recover=True)
        f.api.merge.assert_called_once()

    def test_same_repository_different_adapter(self):
        from batchrelay.context import worker_payload
        module = dict(id="docs", allowed=["PROGRESS.md"], goal="Update docs")
        task = dict(goal="revise", modules=[module], allowed=module["allowed"])
        assignment = dict(task=task, repo="JayM0826/PAOS")
        self.assertEqual(worker_payload(assignment, module, BASE, {}, {})["module_base"], BASE)
        with self.assertRaisesRegex(RuntimeError, "reserved"):
            worker_payload(assignment, module, BASE, {}, {}, paos=True)

    def test_second_advance_stops(self):
        f = self.f
        original = f.agent.run.side_effect

        def twice(*args):
            result = original(*args)
            if len(f.events) == 5:
                f.api.main.return_value = "3" * 40
            return result

        f.agent.run.side_effect = twice
        with patch("batchrelay.reconcile.rebuild", side_effect=self.transfer) as rebuild:
            with self.assertRaisesRegex(RuntimeError, "Base SHA moved"):
                f.run()
            rebuild.assert_called_once()
        f.api.pull.assert_not_called()

    def test_old_plan_cannot_reconcile_by_default(self):
        self.f.policy.pop("reconcile_policy")
        with self.assertRaisesRegex(RuntimeError, "Base SHA moved"):
            self.f.run()
        self.f.api.pull.assert_not_called()

    def test_new_review_refuses_old_head(self):
        self.f.review["head"] = HEAD
        with patch("batchrelay.reconcile.rebuild", side_effect=self.transfer):
            with self.assertRaisesRegex(RuntimeError, "current head"):
                self.f.run()
        self.f.api.pull.assert_not_called()

    def test_preflight_contracts_and_secret_free_plan(self):
        settings = self.f.policy.copy()
        settings.pop("digest")
        settings["tests"] = [["checker", "sensitive-value"]]
        settings["tasks"] = [dict(
            goal="improve", allowed=["src/"], contracts={"fmt": "sensitive-value"},
            modules=[dict(id="test", goal="negative", allowed=["src/a"], consumes=["fmt"],
                          kind="fault", acceptance=[["fault", "sensitive-value"]])])]
        settings.update(test_policy={"workers": 2, "parallel_groups": [[1, 2]], "early": [2]},
                        context_policy={"mode": "compact"})
        path = self.path / "plan.json"

        def parse():
            path.write_text(json.dumps(settings), encoding="utf8")
            return config.parse(path)

        p = parse()
        self.assertEqual(config.configured_commands(p, p["tasks"][0]), [
            ["checker", "sensitive-value"], ["fault", "sensitive-value"]])
        summary = cli._preview(p)
        self.assertNotIn("sensitive-value", json.dumps(summary))
        self.assertIn("insights", summary["batches"][0])
        settings["test_policy"]["early"] = [3]
        with self.assertRaises(RuntimeError):
            parse()
        settings["test_policy"]["early"] = []
        settings["pool"]["max_turns"] = 4
        with self.assertRaisesRegex(RuntimeError, "reconciliation"):
            parse()

    def test_real_git_docs_rebuild_and_exact_acceptance(self):
        """Use real git, tests and the shipping coordinator through second approval."""
        fixture = trial.seed(self.path, 1)
        origin, base, modules = fixture
        root = self.path / "run"
        root.mkdir()
        args = trial.policy(root, base, modules, 1, {})
        args["reconcile_policy"] = {"allowed": ["README.md"], "max_attempts": 1}
        api = trial.LocalAPI(base)
        worker = trial.MeasuredAgent(None, 0)
        response = worker.run
        repo = self.path / "seed"

        def advance(*values):
            result = response(*values)
            if api.base == base and not values[2] and "Independent read-only" in values[1]:
                (repo / "README.md").write_bytes(b"New guide\n")

                def git(*argv):
                    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c",
                                           "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                           *argv], cwd=repo, capture_output=True, env=env(),
                                          check=True, timeout=60, text=True).stdout.strip()
                git("add", "README.md")
                git("commit", "--no-gpg-sign", "-m", "New docs")
                git("push", str(origin), "HEAD:main")
                api.base = git("rev-parse", "HEAD")
            return result

        worker.run = advance
        op = trial.LocalEngine(args, root, api, worker, None, test=trial.fixture_test)
        op.url = str(origin)
        op.trial_mode = "scripted"
        with redirect_stdout(StringIO()):
            op.run(1)
        state = Journal(root, 1).data
        self.assertEqual(state["phase"], "complete")
        self.assertNotEqual(api.base, base)
        self.assertEqual(state["base"], api.base)
        self.assertEqual(state["reconciliation"]["prior"]["base"], base)
        self.assertEqual(state["turns"], 5)
        new = root / "1" / state["workspace"]
        self.assertEqual((new / "README.md").read_bytes(), b"New guide\n")
        self.assertEqual((new / "m1.py").read_bytes(), (root / "1/src/m1.py").read_bytes())
        self.assertEqual(metrics.snapshot(Journal(root, 1))[0]["quality"]["tests_passed"], 2)
