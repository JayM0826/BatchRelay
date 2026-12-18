"""Offline checks for module-scoped projections from a shared, pinned assignment."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from batchrelay.context import (
    Context, change_summary, compact_summaries, validate_policy, worker_payload,
)


BASE, TIP, INTEGRATED = (x * 40 for x in "abc")
COMPACT = {"mode": "compact"}


def receipt():
    return dict(report=dict(summary="Added validation", evidence="3 checks", risks="none"),
                passed=3, seconds=1.25, base=BASE, head=TIP, integrated=INTEGRATED)


def wire_size(payload):
    # Match modules._worker's actual JSON settings and UTF-8 transport.
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


class ModuleContext(unittest.TestCase):
    def setUp(self):
        self.modules = [
            dict(id="core", goal="Peer core goal", allowed=["src/core.py"]),
            dict(id="view", goal="Peer view goal", allowed=["src/view.py"], depends_on=["core"]),
            dict(id="fault", goal="Probe invalid input", allowed=["tests/fault.py"],
                 depends_on=["view"], tests=[["python", "argv-canary"]]),
        ]
        self.task = dict(goal="Validate fields", allowed=["src/", "tests/"], modules=self.modules)
        self.assignment = dict(task=self.task, repo="example/project", batch=3, base=BASE, minutes=60,
                               project_context="Keep API compatibility", previous_verified_handover={},
                               brief={"agent_limit": 2, "acceptance": "Simulation only / 只做模拟"})
        self.receipts = {key: receipt() for key in ("core", "view")}

    def payload(self, policy=COMPACT):
        return worker_payload(self.assignment, self.modules[-1], INTEGRATED, self.receipts, policy)

    def test_policy_requires_explicit_compact_and_strict_bounds(self):
        self.assertEqual(validate_policy(COMPACT), {"mode": "compact", "predecessor_chars": 800})
        for n in (160, 3000):
            policy = COMPACT | {"predecessor_chars": n}
            self.assertEqual(validate_policy(policy), policy)
        invalid = [None, [], {}, {"mode": "full"}, COMPACT | {"allow_secrets": True}]
        invalid += [COMPACT | {"predecessor_chars": n} for n in (True, 0, 159, 3001, 800.0, "800")]
        for policy in invalid:
            with self.subTest(policy=policy), self.assertRaises(RuntimeError):
                validate_policy(policy)

    def test_existing_plan_keeps_full_receipts_and_detached_assignment(self):
        expected = deepcopy(self.assignment)
        expected["module"] = expected["task"].pop("modules")[-1]
        expected["module"].pop("tests")
        expected["task"]["allowed"] = ["tests/fault.py"]
        payload = self.payload({})
        self.assertEqual(payload, {"assignment": expected, "module_base": INTEGRATED,
                                   "predecessors": self.receipts})
        self.assertEqual(compact_summaries(self.receipts, {}), self.receipts)
        payload["assignment"]["module"]["allowed"].append("other/")
        payload["predecessors"]["view"]["report"]["summary"] = "changed"
        self.assertEqual(self.payload({})["assignment"], expected)
        self.assertEqual(self.receipts["view"], receipt())

    def test_frozen_contract_selection_preserves_paos_acceptance_without_argv(self):
        self.task.update(contracts={"input": "Fields are Unicode.", "other": "peer-canary"},
                         context="Never commit", tests=[["argv-canary"]], acceptance=[["argv-canary"]])
        writer = self.modules[-1]
        writer.update(kind="fault", consumes=["input"], acceptance=[["python", "argv-canary"]])
        pinned = deepcopy(self.assignment)
        for m in pinned["task"]["modules"]:
            m.pop("tests", None)
            m.pop("acceptance", None)
        with tempfile.TemporaryDirectory() as folder:
            store = Context(Path(folder).resolve())
            ref = store.put("assignment", pinned)
            for policy in ({}, COMPACT):
                payload = worker_payload(store.get("assignment", ref), writer, TIP, self.receipts, policy)
                local = payload["assignment"]
                self.assertEqual(local["task"], dict(goal=self.task["goal"], allowed=writer["allowed"],
                                 context="Never commit", contracts={"input": "Fields are Unicode."}))
                self.assertEqual(local["module"]["kind"], "fault")
                self.assertEqual(local["module"]["goal"], writer["goal"])
                for key in ("project_context", "brief", "repo", "batch", "base", "minutes"):
                    self.assertEqual(local[key], self.assignment[key])
                for forbidden in ("argv-canary", "peer-canary", "Peer view goal", "src/core.py"):
                    self.assertNotIn(forbidden, json.dumps(payload))
                producer = worker_payload(store.get("assignment", ref), self.modules[0], BASE, {}, policy)
                self.assertNotIn("contracts", producer["assignment"]["task"])
            self.assertEqual(store.get("assignment", ref), pinned)

    def test_only_direct_predecessors_retain_evidence_including_implicit_conflicts(self):
        # view and fault are ready together until the exclusive interface
        # introduces a view -> fault edge. core is only transitively required.
        self.modules.insert(0, dict(id="seed", goal="Seed data", allowed=["src/seed.py"]))
        self.receipts["seed"] = receipt()
        self.modules[-1]["depends_on"] = ["seed"]
        for module in self.modules[-2:]:
            module["interfaces"] = ["shared.api"]
        for name, item in self.receipts.items():
            item["report"] = {k: "界" * 600 for k in ("summary", "evidence", "risks")}
            item["changes"] = change_summary([f"src/{name}.py"], ["src/"])
        before = deepcopy(self.receipts)
        full = self.payload({})
        reduced = self.payload()
        self.assertLess(wire_size(reduced), wire_size(full) * .5)
        for name, limit in (("core", 160), ("view", 800)):
            record = reduced["predecessors"][name]
            self.assertEqual(set(record), {"report", "integrated", "passed", "changes"})
            self.assertEqual(record["changes"], self.receipts[name]["changes"])
            self.assertEqual(record["integrated"], INTEGRATED)
            self.assertEqual("evidence" in record["report"], name == "view")
            self.assertEqual(sum(map(len, record["report"].values())), limit)
            self.assertTrue(record["report"]["risks"].endswith("…"))
        self.assertEqual(self.receipts, before)
        checkpoint = compact_summaries(self.receipts, COMPACT | {"predecessor_chars": 160})
        for item in checkpoint.values():
            self.assertEqual(sum(map(len, item["report"].values())), 160)
            self.assertIn("evidence", item["report"])

    def test_filter_before_clipping_and_never_copy_private_receipt_fields(self):
        self.assignment.update(session="private-session", tests=[["private-command"]])
        for item in self.receipts.values():
            item.update(chat="private-conversation", id="private-id")
            item["report"].update(summary="private-text " * 100 + "API_KEY=private-key",
                                  evidence="019f35bc-abcd-abcd-abcd-000000000000", risks="ok")
        for policy in ({}, COMPACT):
            payload = self.payload(policy)
            self.assertNotIn("private-", json.dumps(payload))
            self.assertNotIn("019f35bc", json.dumps(payload))
            self.assertEqual(payload["predecessors"]["view"]["report"]["summary"], "[redacted]")

    def test_incremental_paths_are_bounded_validated_and_scoped_even_after_five(self):
        names = ["src/secret_token.py", "src/" + "x" * 170] + [f"src/f{i}.py" for i in range(7)]
        self.assertEqual(change_summary(names, ["src/"]), {"count": 9, "paths": names[2:7]})
        for path in ("../outside.py", "/root", "src/../x", "src/.env", "other/file", r"src\doc.txt"):
            with self.subTest(path=path), self.assertRaises(RuntimeError):
                change_summary(names + [path], ["src/"])
        for changes in ({"count": 1, "paths": ["tests/fault.py"]}, {"count": True, "paths": []},
                        {"count": 1, "paths": ["src/core.py", "src/view.py"]}, None):
            self.receipts["view"]["changes"] = changes
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                self.payload()

    def test_changed_scope_unknown_contract_or_malformed_dependencies_fail_closed(self):
        pinned = self.modules[-1]
        for change in ({"allowed": ["src/"]}, {"goal": "peer goal"}, {"id": "unknown"},
                       {"consumes": ["private"]}):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                worker_payload(self.assignment, pinned | change, TIP, self.receipts, COMPACT)
        for bad in (None, [], {"input": []}, {"input": " "}, {"input": "x" * 2001}):
            self.task["contracts"] = bad
            with self.assertRaises(RuntimeError):
                self.payload()
        self.task["contracts"] = {"input": "test contract"}
        for bad in (None, "input", ["unknown"], ["input", "input"], [{}]):
            pinned["consumes"] = bad
            with self.assertRaises(RuntimeError):
                self.payload()
        del pinned["consumes"]
        for records in ({}, self.receipts | {"extra": receipt()}, None, {"view": receipt()},
                        self.receipts | {"core": receipt() | {"integrated": "not-a-commit"}}):
            with self.assertRaises(RuntimeError):
                worker_payload(self.assignment, pinned, TIP, records, COMPACT)
