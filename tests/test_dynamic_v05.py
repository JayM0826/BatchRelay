"""Dependency-level release with independent private Git checkouts."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch

from batchrelay import graph, isolation, modules, resources
from batchrelay.state import Journal
from benchmarks.trial import LocalAPI, LocalEngine, MeasuredAgent, TEST, fixture_test, policy, seed


LIMITS = {"dynamic": 1, "cpu_limit_percent": 0, "memory_per_weight_mib": 0}


def module(name, **fields):
    return {"id": name, "allowed": [name + ".py"], "goal": "test", **fields}


class DynamicTests(unittest.TestCase):
    def test_serial_schedules_do_not_restage_the_full_prefix(self):
        groups = [[f"m{i}"] for i in range(32)]
        self.assertEqual(graph.barriers(groups, {}, {"dynamic": 1}), list(range(1, 32)))
        self.assertEqual(graph.barriers([["a", "b"], ["c"]], {},
                                        {"dynamic": 1, "max_agents": 1}), [1])

    def test_policy_and_boundaries(self):
        self.assertNotIn("dynamic", resources.policy({}))
        for bad in (True, 0.1, -1, 2, "1"):
            with self.assertRaisesRegex(RuntimeError, "pool.dynamic"):
                resources.policy({"dynamic": bad})
        for cap in (0, 9):
            with self.assertRaisesRegex(RuntimeError, "max_agents"):
                resources.policy({"dynamic": 1, "max_agents": cap})
        items = [module("a", interfaces=["lock"]), module("other"),
                 module("b", interfaces=["LOCK"], acceptance=[["check"]]),
                 module("c", depends_on=["b"]), module("e", depends_on=["c"]),
                 module("f", allowed=["C.py"], depends_on=["e"])]
        task = {"modules": items, "allowed": [m["allowed"][0] for m in items]}
        self.assertNotIn("dynamic", graph.insights(task, {}))
        hints = graph.insights(task, LIMITS)
        self.assertEqual(hints["dynamic"], 1)
        self.assertEqual(hints["dynamic_barriers"], [2, 4])
        self.assertEqual(hints["critical_depth"], 5)
        self.assertEqual(graph.barriers(graph.waves(graph.schedule(items)), {}, {"dynamic": 0}),
                         [1, 2, 3, 4])
        fallback = graph.insights(task | {"modules": [items[3] | {"depends_on": []},
                                                     items[5] | {"depends_on": []}]}, LIMITS)
        self.assertEqual((fallback["dynamic"], fallback["dynamic_barriers"]), (0, [1]))

    def test_chain_checks_each_parent_and_rejects_one_extra_commit(self):
        root, first, last = ("a" * 40, "b" * 40, "c" * 40)
        chain = [("m1", Mock(), root, first, ["one"]),
                 ("m2", Mock(), first, last, ["two"])]
        good = f"{last} {first}\n{first} {root}"
        target = Mock(spec=isolation.Repo, base="feature", branch="module/final", _head=root)
        with patch.object(isolation, "_check_source") as sources, \
                patch.object(isolation, "_fetch") as fetch, \
                patch.object(isolation, "_checked_delta") as delta:
            target._run.return_value = good + "\nextra"
            with self.assertRaisesRegex(RuntimeError, "pinned dependency"):
                isolation.stage_dependencies(Mock(), target, root, chain, lambda: None)
            self.assertEqual(target._head, root)
            self.assertEqual(sources.call_count, 2)
            delta.assert_not_called()
            target._run.return_value = good
            delta.side_effect = [["row", "one"], ["row", "two"]]
            fetch.reset_mock()
            result = isolation.stage_dependencies(Mock(), target, root, chain, lambda: None)
            self.assertEqual(result, (last, {"m1": first, "m2": last}))
            self.assertEqual(delta.call_count, 2)
            fetch.assert_called_once_with(target, chain[-1][1])

    def test_failure_budget_and_guard_block_successors(self):
        items = [module("a"), module("b", depends_on=["a"])]
        specs = {m["id"]: m for m in items}
        dag = graph.schedule(items)
        for fault in ("guard", "worker", "budget"):
            with self.subTest(fault=fault):
                launch = Mock(return_value=("child", "digest"))
                guard = Mock()
                if fault == "guard":
                    guard.side_effect = RuntimeError("base moved")
                if fault == "worker":
                    launch.side_effect = RuntimeError("checks failed")
                with self.assertRaisesRegex(RuntimeError, "base moved|checks failed|turn budget"):
                    modules._dispatch(dict(LIMITS, max_agents=2), list(dag), specs,
                                      2 if fault == "budget" else 3, 1, lambda: None, launch,
                                      dag=dag, levels={"a": 1, "b": 2}, guard=guard)
                self.assertEqual(launch.call_count, 1)
                self.assertEqual(launch.call_args.args[0], "a")

    def test_failed_acceptance_stops_new_region_and_preserves_prior_attempt(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(redirect_stdout(StringIO()))
        task = {"modules": [module("a"), module("b", depends_on=["a"], acceptance=[TEST]),
                            module("c", depends_on=["b"])]}
        j = Journal(root, 1)
        j.claim(base="a"*40, turns=3, peak_workers=5, deadline=time.time() + 60,
                module_folder="modules-1234abcd")
        (j.dir / "modules").mkdir()
        ref = modules.Context(j.dir / "context").put("assignment", {"brief": {}, "task": task})
        j.update(assignment_ref=ref)
        engine = Mock(is_paos=False, p={"pool": resources.policy(LIMITS)})
        engine.early.side_effect = RuntimeError("acceptance failed")
        evidence = {"base": "a"*40, "head": "b"*40}
        with patch.object(modules, "_worker", return_value=(Mock(), "b"*40, evidence)) as worker, \
                patch.object(modules, "integrate", return_value="c"*40):
            with self.assertRaisesRegex(RuntimeError, "acceptance failed"):
                modules.develop_modules(engine, j, Mock(), task)
        self.assertEqual(engine.early.call_args.args[-1], ["a", "b"])
        self.assertEqual(worker.call_count, 2)
        self.assertEqual(worker.call_args.kwargs["directory"], j.dir / "modules-1234abcd")
        self.assertEqual(set(worker.call_args.kwargs["inputs"]), {"a"})
        self.assertEqual(j.data["peak_workers"], 5)
        self.assertEqual(set(j.data["receipts"]), {"a", "b"})
        j.update(module_folder="../escape")
        with self.assertRaisesRegex(RuntimeError, "checkout directory"):
            modules.develop_modules(engine, j, Mock(), task)

    def test_private_snapshots_overlap_and_ordered_fan_in(self):
        # m1 holds uncommitted edits until the m2 -> m3 chain releases it.
        # A whole-wave scheduler cannot satisfy this handshake.
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        origin, base, items = seed(root, 4)
        items[1]["tests"] = [TEST]
        items[2]["depends_on"] = ["m2"]
        items[3]["depends_on"] = ["m1", "m3"]
        plan = policy(root, base, items, 2, LIMITS)
        dirty, overlap, tested = Event(), Event(), Event()
        snapshots, prompts = {}, {}

        class Handshake(MeasuredAgent):
            def run(self, cwd, prompt, writable, *args, **kwargs):
                if writable:
                    name = cwd.name
                    snapshots[name] = sorted(p.name for p in cwd.glob("m*.py"))
                    prompts[name] = prompt
                    if name == "m3":
                        if not tested.is_set() or not dirty.wait(180):
                            raise RuntimeError("successor missed checked dependency")
                        overlap.set()
                answer = super().run(cwd, prompt, writable, *args, **kwargs)
                if writable and name == "m1":
                    dirty.set()
                    if not overlap.wait(180):
                        raise RuntimeError("still waiting for unrelated wave")
                return answer

        def verify(exe, cwd, argv, check, timeout):
            if cwd.name == "m2":
                self.assertEqual(argv, TEST)
                check()
                self.assertTrue((cwd / "m2.py").is_file())
                tested.set()
            else:
                fixture_test(exe, cwd, argv, check, timeout)

        engine = LocalEngine(plan, root, LocalAPI(base), Handshake(None, 0), None, test=verify)
        engine.url = str(origin)
        with redirect_stdout(StringIO()):
            engine.run(1)
        j = Journal(root, 1)
        self.assertEqual(j.data["phase"], "complete")
        self.assertEqual(j.data["peak_workers"], 2)
        self.assertEqual(snapshots, {"m1": [], "m2": [], "m3": ["m2.py"],
                                     "m4": ["m1.py", "m2.py", "m3.py"]})
        self.assertIn("Implemented m2", prompts["m3"])
        self.assertNotIn("Implemented m1", prompts["m3"])
        receipts = modules.summaries(j)
        self.assertEqual(receipts["m2"]["passed"], 1)
        history = subprocess.run(
            ["git", "rev-list", "--reverse", base + ".." + receipts["m4"]["integrated"]],
            cwd=j.dir / j.data["workspace"], capture_output=True, text=True,
            timeout=60, check=True).stdout.split()
        self.assertEqual(history, [receipts[m["id"]]["integrated"] for m in items])
