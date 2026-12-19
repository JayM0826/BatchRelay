"""Exercise cross-batch scheduling through Engine.run. No GitHub or Codex calls."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier, Event, local
import unittest
from unittest.mock import Mock, patch

from batchrelay.checks import env
from batchrelay.config import parse
from batchrelay.engine import Engine
from batchrelay.state import Journal
from batchrelay.vcs import Repo
from benchmarks.trial import TEST, LocalAPI, MeasuredAgent, seed

if __package__:
    from .test_vcs import git
else:
    from test_vcs import git


def check(index):
    return TEST + ["-p", f"test_m{index}.py"]


def plan(base, slots=4):
    tasks = []
    for names in ("a", "b", "cd"):
        modules = []
        for name in names:
            i = "abcd".index(name) + 1
            modules.append(dict(id=name, goal=f"Implement clamp for bound {i}",
                                allowed=[f"m{i}.py"], tests=[check(i)]))
        tasks.append(dict(goal="Implement " + names, modules=modules,
                          allowed=[m["allowed"][0] for m in modules]))
    return dict(repo="test/pipeline", branch="main", first=1, revision=base,
                tasks=tasks, workflows=["ci.yml"], tests=[check(1)], minutes=60,
                pool=dict(max_agents=slots, max_turns=4, cpu_limit_percent=0,
                          memory_per_weight_mib=0),
                pipeline=dict(lookahead=2, early=["2:b", "3:c"], depends_on={"3:d": ["2:b"]}))


class Remote(LocalAPI):
    """Publish only to a disposable bare repository. Main advances by compare-and-swap."""
    def __init__(self, origin, base):
        super().__init__(base)
        self.origin, self.links = origin, {}
        self.events = []

    def issue(self, title, body):
        self.batch = int(title.split("#")[1].split("]")[0])
        self.events.append(("issue", self.batch))
        return 2 * self.batch - 1

    def pull(self, branch, title, body):
        self.events.append(("pull", self.batch))
        self.branch = branch
        self.head = git(self.origin, "rev-parse", "refs/heads/" + branch)
        self.tip = git(self.origin, "commit-tree", self.head + "^{tree}", "-p", self.base,
                       "-p", self.head, "-m", "Local merge")
        number = 2 * self.batch
        git(self.origin, "update-ref", f"refs/pull/{number}/merge", self.tip)
        return number

    def pr(self, number):
        return dict(state="open", draft=False, mergeable=True, mergeable_state="clean",
                    head=dict(sha=self.head, ref=self.branch), base=dict(sha=self.base))

    def merge(self, number, head, base, branch):
        if (number, head, base, branch) != (2 * self.batch, self.head, self.base, self.branch):
            raise AssertionError("Unexpected merge")
        self.events.append(("merge", self.batch))
        git(self.origin, "update-ref", "refs/heads/main", self.tip, base)
        self.base = self.tip
        return self.tip

    def comment_once(self, number, body):
        self.events.append(("note", number))

    def close(self, number):
        self.events.append(("close", number))


class ObservedEngine(Engine):
    def writer(self, j, repo, role, prompt, check=None):
        # The adapter sees the coordinator's role, independent of prompt wording.
        self.agent.worker.role = role
        return super().writer(j, repo, role, prompt, check)


def files(path):
    return "".join(name for i, name in enumerate("abcd", 1) if (path / f"m{i}.py").is_file())


class Writer(MeasuredAgent):
    def __init__(self):
        super().__init__(None, 0)
        self.worker = local()
        self.gate = Event()
        self.written = {name: Event() for name in "bc"}
        self.writes = []
        self.suspend = False
        self.release, self.cancelled = Event(), Event()

    def run(self, cwd, prompt, writable, thread_id, bind, checkpoint, timeout):
        if not writable:
            return super().run(cwd, prompt, False, thread_id, bind, checkpoint, timeout)
        name = self.worker.role.removeprefix("module-")
        before = files(cwd)
        if name in self.written and not self.gate.wait(120):
            raise AssertionError("First candidate never reached its tests")
        # Route each role to the corresponding integer-clamp oracle in the seed.
        fixture = "Module ID: m" + str("abcd".index(name) + 1)
        answer = super().run(cwd, fixture, True, thread_id, bind, checkpoint, timeout)
        with self.lock:
            self.writes.append((name, before, cwd))
        if name in self.written:
            self.written[name].set()
            if self.suspend:
                if not self.release.wait(120):
                    raise AssertionError("STOP was never requested")
                try:
                    checkpoint()
                except RuntimeError:
                    self.cancelled.set()
                    raise
        return answer


class PipelineEngine(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "state"
        self.writer = Writer()
        self.results = []

    def execute(self, spec, through, test, *, recover=False, **options):
        path = self.root / "plan.json"
        path.write_text(json.dumps(spec), encoding="utf8")
        self.remote = Remote(self.root / "origin.git", spec["revision"])
        engine = ObservedEngine(parse(path), self.home, self.remote, self.writer, None,
                                test=test, poll=0, **options)
        engine.url = str(self.remote.origin)
        with redirect_stdout(StringIO()):
            engine.run(through, recover=recover)

    def verify(self, executable, path, argv, checkpoint, timeout):
        checkpoint()
        if path == self.home / "1" / "src":
            self.writer.gate.set()
            for name, event in self.writer.written.items():
                self.assertTrue(event.wait(120), f"Missing simultaneous draft for {name}")
            self.assertEqual(self.remote.events, [("issue", 1)])
            self.assertEqual(files(path), "a")
        self.assertIn(argv, [check(i) for i in range(1, 5)])
        p = subprocess.run([sys.executable, *argv[1:]], cwd=path, timeout=timeout,
                           capture_output=True, env=env(), check=True)
        self.assertIn(b"Ran 1 test", p.stderr)
        result = (path, argv, files(path), git(path, "rev-parse", "HEAD"))
        with self.writer.lock:
            self.results.append(result)
        checkpoint()

    def test_drafts_overlap_then_retest_on_real_merged_bases(self):
        origin, base, _ = seed(self.root, 4)
        spec = plan(base)
        # Even an explicitly selected root has to wait for its predecessor batch.
        spec["pipeline"]["early"].append("3:d")
        self.execute(spec, 3, self.verify)

        self.assertCountEqual([(name, before) for name, before, _ in self.writer.writes],
                              [("a", ""), ("b", ""), ("c", ""), ("d", "ab")])
        self.assertEqual(len({path for _, _, path in self.writer.writes}), 4)
        self.assertEqual(self.remote.events, [
            event for n in (1, 2, 3)
            for event in (("issue", n), ("pull", n), ("merge", n),
                          ("note", 2*n), ("note", 2*n-1), ("close", 2*n-1))])
        for n, expected in enumerate(("a", "ab", "abcd"), 1):
            state = Journal(self.home, n).data
            self.assertEqual((state["phase"], state["base"]), ("complete", base))
            stats = state["pipeline"]
            self.assertEqual(stats["adopted"], {1: [], 2: ["b"], 3: ["c"]}[n])
            self.assertEqual(stats["early_turns"], len(stats["adopted"]))
            self.assertEqual(state["turns"], 2 + len(spec["tasks"][n - 1]["modules"]))
            self.assertLessEqual(stats["peak_slots"], spec["pool"]["max_agents"])
            if n > 1:
                self.assertGreater(stats["overlap_s"], 0)
                self.assertLessEqual(stats["overlap_s"], stats["early_s"])
            self.assertEqual(state["review"]["head"], state["head"])
            self.assertEqual(state["test_evidence"]["revision"], state["head"])
            self.assertEqual(git(origin, "show", "-s", "--format=%P", state["merged"]),
                             base + " " + state["head"])
            checks = [(argv, tree, sha) for path, argv, tree, sha in self.results
                      if path == self.home / str(n) / state["workspace"]]
            groups = {1: [1], 2: [1, 2], 3: [1, 3, 4]}[n]
            self.assertCountEqual(checks, [(check(i), expected, state["head"]) for i in groups])
            base = state["merged"]
        self.assertEqual(git(origin, "rev-parse", "main"), base)

        for i, early, synchronized in ((2, "b", "ab"), (3, "c", "abc")):
            observed = [tree for _, argv, tree, _ in self.results if argv == check(i)]
            self.assertIn(early, observed)
            self.assertIn(synchronized, observed)

    def test_stop_joins_active_future_without_publication_or_target_claim(self):
        origin, base, _ = seed(self.root, 4)
        self.writer.suspend = True

        def request_stop(executable, path, argv, checkpoint, timeout):
            if path == self.home / "1" / "src":
                self.writer.gate.set()
                try:
                    self.assertTrue(self.writer.written["b"].wait(120))
                    (self.home / "STOP").touch()
                finally:
                    self.writer.release.set()
            checkpoint()

        with self.assertRaisesRegex(RuntimeError, "Stopped"):
            self.execute(plan(base), 2, request_stop)
        self.assertTrue(self.writer.cancelled.is_set())
        self.assertEqual([name for name, _, _ in self.writer.writes], ["a", "b"])
        self.assertEqual(self.remote.events, [("issue", 1)])
        self.assertEqual(git(origin, "rev-parse", "main"), base)
        self.assertEqual(git(origin, "for-each-ref", "--format=%(refname)"), "refs/heads/main")
        self.assertFalse((self.home / "2").exists())
        self.assertFalse((self.home / "3").exists())

    def stub_repositories(self):
        # Avoid repeating the full Git round trip for negative cases. Keep
        # policy, dispatch, agent calls, journal, recovery and test gates live.
        def checkout(path, *args):
            path.mkdir(parents=True, exist_ok=True)
            repo = Mock(spec=Repo, path=path)
            repo.previous.return_value = []
            repo.paths.return_value = ["m2.py" if path.parent.name == "2" else "m1.py"]
            repo.diff.return_value = "fixture change"
            repo.commit.return_value = "c" * 40
            repo.squash.return_value = "b" * 40
            return repo

        def child(parent, path, name, base):
            return checkout(path)

        self.enterContext(patch("batchrelay.modules.module_repo", side_effect=child))
        self.enterContext(patch("batchrelay.pipeline.module_repo", side_effect=child))
        self.enterContext(patch("batchrelay.modules.integrate", return_value="c" * 40))
        return checkout

    @staticmethod
    def accept_locally(engine, j, repo, job):
        engine.api.base = str(j.n) * 40
        j.mark("complete", merged=engine.api.base, pr=2 * j.n)

    def test_failed_early_check_prevents_target_claim_and_publication(self):
        self.writer.gate.set()
        tested = Event()

        def reject(executable, path, argv, checkpoint, timeout):
            if path.name == "b":
                tested.set()
                raise RuntimeError("draft test failed")
            if path == self.home / "1" / "src":
                self.assertTrue(tested.wait(15))

        with patch.object(ObservedEngine, "finish_candidate", self.accept_locally), \
                self.assertRaisesRegex(RuntimeError, "draft test failed"):
            self.execute(plan("a" * 40), 2, reject, checkout=self.stub_repositories())
        self.assertEqual(self.remote.events, [("issue", 1)])
        self.assertEqual(Journal(self.home, "early-2-b").data["phase"], "failed")
        self.assertFalse((self.home / "2").exists())

    def test_recovery_discards_previous_campaign_draft_but_preserves_its_cost(self):
        spec, checkout = plan("a" * 40), self.stub_repositories()
        checked = Event()
        mark = Journal.mark

        def observed(j, phase, **fields):
            mark(j, phase, **fields)
            if j.n == "early-2-b" and phase == "checked":
                checked.set()

        def fail_foreground(executable, path, argv, checkpoint, timeout):
            if path == self.home / "1" / "src":
                self.writer.gate.set()
                self.assertTrue(checked.wait(15))
                raise RuntimeError("candidate rejected")

        with patch.object(Journal, "mark", observed), \
                self.assertRaisesRegex(RuntimeError, "candidate rejected"):
            self.execute(spec, 2, fail_foreground, checkout=checkout)
        self.assertEqual(self.remote.events, [("issue", 1)])
        self.assertFalse((self.home / "2").exists())
        prior = Journal(self.home, "early-2-b").data
        self.assertEqual(prior["phase"], "checked")

        self.writer = Writer()
        self.writer.gate.set()
        with patch.object(ObservedEngine, "finish_candidate", self.accept_locally), \
                patch("batchrelay.modules.synchronize") as sync:
            self.execute(spec, 2, Mock(), recover=True, checkout=checkout)
        sync.assert_not_called()
        state = Journal(self.home, 2).data
        self.assertEqual(state["pipeline"]["adopted"], [])
        self.assertEqual(state["pipeline"]["early_turns"], 1)
        self.assertEqual(state["turns"], 4)  # Discarded draft, ACK, new writer, reviewer.
        self.assertEqual([name for name, _, _ in self.writer.writes], ["b"])
        self.assertNotEqual(prior["sessions"]["module-b"], state["sessions"]["module-b"])

    def check_no_early_work(self, spec, through):
        def failure(executable, path, argv, checkpoint, timeout):
            if path == self.home / "1" / "src":
                raise RuntimeError("first candidate check failed")

        self.writer.gate.set()
        with self.assertRaisesRegex(RuntimeError, "first candidate check failed"):
            self.execute(spec, through, failure, checkout=self.stub_repositories())
        self.assertEqual(self.remote.events, [("issue", 1)])
        self.assertEqual([name for name, _, _ in self.writer.writes], ["a"])
        self.assertFalse(list(self.home.glob("early-*")))
        self.assertFalse((self.home / "2").exists())
        self.assertFalse((self.home / "3").exists())

    def test_through_limits_early_work_even_when_plan_contains_later_batches(self):
        self.check_no_early_work(plan("a" * 40), 1)

    def test_single_slot_disables_early_work(self):
        self.check_no_early_work(plan("a" * 40, slots=1), 3)

    def test_eight_batches_share_context_and_hold_one_slot_for_independent_review(self):
        spec = plan("a" * 40, slots=8)
        spec["context"] = "Shared clamp contract 2026"
        spec["pipeline"] = dict(lookahead=7, early=[f"{i}:m{i}" for i in range(2, 9)])
        spec["tasks"] = [dict(goal=f"Batch {i}", allowed=[f"m{i}.py"], modules=[
            dict(id=f"m{i}", goal="Write clamp", allowed=[f"m{i}.py"])]) for i in range(1, 9)]
        writers = Barrier(8, timeout=30)
        review = Event()
        reached = Barrier(8, timeout=30)
        delegate = self.writer
        observed = []

        def run(cwd, prompt, writable, thread_id, bind, checkpoint, timeout):
            self.assertIn(spec["context"], prompt)
            if writable:
                writers.wait()
                if cwd.name != "m1":
                    self.assertTrue(review.wait(30))
                    reached.wait()
                with delegate.lock:
                    observed.append(cwd.name)
                return MeasuredAgent.run(delegate, cwd, "Module ID: " + cwd.name, True,
                                         thread_id, bind, checkpoint, timeout)
            if "Independent read-only source review" in prompt:
                review.set()
                reached.wait()
                raise RuntimeError("Simulated reviewer stop")
            return MeasuredAgent.run(delegate, cwd, prompt, False, thread_id,
                                     bind, checkpoint, timeout)

        with patch.object(delegate, "run", side_effect=run), \
                self.assertRaisesRegex(RuntimeError, "Simulated reviewer stop"):
            self.execute(spec, 8, Mock(), checkout=self.stub_repositories())
        self.assertCountEqual(observed, [f"m{i}" for i in range(1, 9)])
        self.assertEqual(Journal(self.home, 1).data["pipeline"]["peak_slots"], 8)
        self.assertEqual(self.remote.events, [("issue", 1)])
        self.assertFalse(any((self.home / str(i)).exists() for i in range(2, 9)))

    def test_task_scope_interface_and_dependency_override_early_authorization(self):
        spec = plan("a" * 40)
        first, _, third = spec["tasks"]
        first["allowed"].append("m2.py")  # Even an unassigned path can be changed by a repair.
        first["modules"][0]["interfaces"] = ["Protocol"]
        third["modules"][0]["interfaces"] = ["protocol"]
        spec["pipeline"]["early"].append("3:d")
        self.check_no_early_work(spec, 3)
