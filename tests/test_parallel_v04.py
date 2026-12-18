"""Frozen contracts, priority, wave acceptance and the eight-worker example."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import tempfile
from threading import Barrier
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from batchrelay import graph, modules
from batchrelay.config import parse
from batchrelay.context import Context
from batchrelay.engine import Engine
from batchrelay.state import Journal


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "eight.json"


def module(name, **extra):
    return dict(id=name, goal="private goal", allowed=[f"private/{name}.py"],
                consumes=["api-v1"]) | extra


def task(*items):
    return dict(goal="private task", allowed=["private/"], modules=list(items),
                contracts={"api-v1": "stable signatures", "unused": "private contract"})


class Contracts(unittest.TestCase):
    def test_validate_contracts_and_consumers(self):
        good = task(module("core"))
        graph.validate_task(good)
        with self.assertRaisesRegex(RuntimeError, "require modules"):
            graph.validate_task({k: v for k, v in good.items() if k != "modules"})
        for contracts in (None, [], {}, {1: "contract"}, {"API-v1": "contract"},
                          {"api-v1": ""}, {"api-v1": "  "}, {"api-v1": "x"*2001},
                          {"api-v1": "\0"}, {"api-v1": {"allowed": ["private/"]}},
                          good["contracts"] | {"aux": "a"}, good["contracts"] | {"../x": "b"},
                          good["contracts"] | {str(i): "value" for i in range(31)}):
            with self.subTest(contracts=contracts), self.assertRaises(RuntimeError):
                graph.validate_task(good | {"contracts": contracts})
        for refs in ("api-v1", {}, True, [False], [None], [{}], ["missing"], ["api-v1", "api-v1"]):
            with self.subTest(refs=refs), self.assertRaises(RuntimeError):
                graph.validate_task(task(module("core", consumes=refs)))

    def test_roles_and_private_acceptance_use_strict_types(self):
        for field in (dict(kind=[]), dict(kind=False), dict(kind="reviewer"),
                      dict(contracts={"extra": "expand work"}), dict(allowed=["elsewhere"])):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                graph.validate_task(task(module("core", **field)))
        for invalid in (None, 0, {}, ["shell"], [[]], [[""]], [[1]], [["a\0b"]]):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                graph.validate_task(task(module("core", acceptance=invalid)))

    def test_shared_reads_do_not_disable_write_locks_or_reveal_contracts(self):
        plan = task(module("base", interfaces=["Private.Name"], weight=2),
                    module("free", weight=2, acceptance=[["private-command"]]),
                    module("lock", interfaces=["private.name"]),
                    module("alias", allowed=["private/BASE.py"]))
        original = deepcopy(plan)
        data = graph.insights(plan, {"max_agents": 3})
        self.assertEqual(plan, original)
        self.assertEqual(data["dispatch_order"], [["base", "free"], ["lock", "alias"]])
        self.assertEqual(data["critical_chain"], ["base", "lock"])
        self.assertEqual(data["critical_depth"], 2)
        self.assertEqual(data["conflicts"], [
            dict(before="base", after="lock", paths=False, interfaces=True),
            dict(before="base", after="alias", paths=True, interfaces=False)])
        self.assertNotIn("private", json.dumps(data).lower())
        self.assertTrue(data["advice"])
        self.assertEqual(graph.insights(task(*plan["modules"][:2]), {"max_agents": 3})["parallel_cap"], 1)

    def test_priority_is_opt_in_and_stable(self):
        plan = task(module("idle"), module("api"), module("edge", kind="fault"),
                    module("spec", kind="tests"), module("build", depends_on=["api"]),
                    module("final", depends_on=["build"]))
        for pool in ({}, {"prioritize": 0}):
            self.assertEqual(graph.insights(plan, pool)["dispatch_order"][0],
                             ["idle", "api", "edge", "spec"])
        result = graph.insights(plan, {"prioritize": 1})
        self.assertEqual(result["dispatch_order"], [["edge", "spec", "api", "idle"], ["build"], ["final"]])
        self.assertEqual(result["critical_chain"], ["api", "build", "final"])
        for bad in (True, "1", -1, 2):
            with self.assertRaises(RuntimeError):
                graph.insights(plan, {"prioritize": bad})


class WaveDelivery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(redirect_stdout(StringIO()))
        self.orders, self.checks, self.prompts = [], [], {}
        self.parent = SimpleNamespace(path=self.root, assert_clean=Mock())
        self.j = Journal(self.root, 1)

    def run_task(self, profile, *, fail=False, barrier=None):
        plan = self.root / "plan.json"
        plan.write_text(json.dumps(profile), encoding="utf-8")
        config = parse(plan)
        current = config["tasks"][0]
        self.j.claim(base=config["revision"], turns=1, deadline=time.time() + 60)
        ref = Context(self.j.dir / "context").put("assignment", dict(task=current, brief={}))
        self.j.update(assignment_ref=ref)

        def clone(repo, folder, name, base):
            return SimpleNamespace(name=name, path=folder, commit=lambda *_: "b"*40,
                                   assert_clean=Mock(), paths=lambda *_: [f"private/{name}.py"])

        def write(j, child, role, prompt, check):
            check()
            if barrier:
                barrier.wait(timeout=10)
            self.prompts[child.name] = prompt
            return dict(status="ready", summary="done", evidence="ok", risks="none")

        def integrate(repo, child, base, tip, allowed):
            self.orders.append(child.name)
            return f"{len(self.orders):040x}"

        def verify(exe, path, argv, check, timeout):
            check()
            if path == self.root:
                self.checks.append((len(self.orders), argv))
                if fail:
                    raise RuntimeError("acceptance failed")

        engine = Engine(config, self.root, None, None, None, test=verify)
        engine.writer = write
        engine.guard = Mock()
        with patch.object(modules, "module_repo", clone), patch.object(modules, "integrate", integrate):
            head = modules.develop_modules(engine, self.j, self.parent, current)
        self.j.update(head=head)
        engine.tests(self.j, self.parent)

    def profile(self):
        plan = json.loads(EXAMPLE.read_text("utf-8"))
        plan["pool"]["max_agents"] = 1
        plan["tasks"] = [task(module("idle"), module("api"), module("fault", kind="fault",
                              tests=[["local-canary"]], acceptance=[["early-canary"]]),
                              module("final", depends_on=["api"]))]
        plan["context_policy"] = {"mode": "compact"}
        plan["test_policy"] = {"early": [1]}
        plan["tests"] = [["suite-canary"]]
        return plan

    def test_priority_preserves_integration_and_final_gates(self):
        self.run_task(self.profile())
        self.assertEqual(list(self.prompts), ["fault", "api", "idle", "final"])
        self.assertEqual(self.orders, ["idle", "api", "fault", "final"])
        self.assertEqual(self.checks, [(3, ["early-canary"]), (4, ["suite-canary"]),
                                      (4, ["suite-canary"]), (4, ["local-canary"]),
                                      (4, ["early-canary"])])
        self.assertEqual(self.j.data["passed"], 3)
        for prompt in self.prompts.values():
            self.assertIn("stable signatures", prompt)
            self.assertNotIn("private contract", prompt)
            self.assertNotIn("canary", prompt)
        self.assertIn("private/api.py", self.prompts["final"])
        self.assertNotIn("private/idle.py", self.prompts["final"])

    def test_failed_wave_acceptance_halts_before_new_writers(self):
        with self.assertRaisesRegex(RuntimeError, "acceptance failed"):
            self.run_task(self.profile(), fail=True)
        self.assertEqual(self.orders, ["idle", "api", "fault"])
        self.assertNotIn("final", self.prompts)
        self.assertNotIn("passed", self.j.data)

    def test_eight_lanes_reach_the_same_barrier_then_retest_both_acceptance_groups(self):
        plan = json.loads(EXAMPLE.read_text("utf-8"))
        plan["pool"].update(cpu_limit_percent=0, memory_per_weight_mib=0)
        info = graph.insights(plan["tasks"][0], plan["pool"])
        self.assertEqual((info["max_ready"], info["parallel_cap"], info["critical_depth"]), (8, 8, 1))
        self.assertEqual(info["dispatch_order"][0][:2], ["tests", "fault"])
        self.run_task(plan, barrier=Barrier(8))
        self.assertEqual(self.orders, [m["id"] for m in plan["tasks"][0]["modules"]])
        acceptance = [a for m in plan["tasks"][0]["modules"] for a in m.get("acceptance", [])]
        self.assertEqual(self.checks[:2], [(8, cmd) for cmd in acceptance])
        self.assertEqual(self.j.data["peak_slots"], 8)
        for cmd in acceptance:
            self.assertEqual(self.checks.count((8, cmd)), 2)
