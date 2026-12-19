"""Offline plans only. No checkouts, sessions or remote calls."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from batchrelay.config import parse
from batchrelay.graph import waves
from batchrelay.paos import CHECKPOINTS
from batchrelay.pipeline_graph import dependencies, eligible, preview


def module(name, *paths, **options):
    return dict(id=name, goal="Edit", allowed=list(paths) or [name + ".py"], **options)


def task(*modules, allowed=None):
    if allowed is None:
        allowed = list(dict.fromkeys(path for m in modules for path in m["allowed"]))
    return dict(goal="Batch", allowed=allowed, modules=list(modules))


class PipelineGraph(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(tempfile.TemporaryDirectory())) / "plan.json"
        self.plan = dict(repo="demo/demo", branch="main", revision="a"*40, first=21,
                         tasks=[task(module("base")), task(module("app")), task(module("qa"))],
                         workflows=["ci.yml"], tests=[["python", "-V"]])
        self.policy = dict(lookahead=2, early=["22:app", "23:qa"])

    def parse(self, **fields):
        self.profile.write_text(json.dumps(self.plan | fields), encoding="utf-8")
        return parse(self.profile)

    def test_legacy_plans_cannot_opt_in_implicitly(self):
        for tasks in [self.plan["tasks"], [dict(goal="Legacy", allowed=["src/"])]]:
            plan = self.parse(tasks=tasks)
            self.assertNotIn("pipeline", plan)
            self.assertEqual(dependencies(plan), {})
            self.assertEqual(eligible(plan, 21, 21), [])
            self.assertEqual(preview(plan, 21), ({}, {}))
        mixed = [self.plan["tasks"][0], dict(goal="Legacy", allowed=["src/"])]
        with self.assertRaisesRegex(RuntimeError, "modular"):
            self.parse(tasks=mixed, pipeline=dict(lookahead=1, early=[]))

    def test_lookahead_through_and_declaration_order(self):
        self.plan["tasks"][1] = task(module("last", depends_on=["app"]), module("other"),
                                     module("app"), module("unapproved"))
        policy = self.policy | {"early": ["23:qa", "22:app", "22:other"]}
        plan = self.parse(pipeline=policy)
        before = deepcopy(plan)
        a, b = plan["tasks"][1]["modules"][1:3]
        c, = plan["tasks"][2]["modules"]
        self.assertEqual(eligible(plan, 21, 21), [])
        self.assertEqual(eligible(plan, 21, 22), [(22, a), (22, b)])
        self.assertEqual(eligible(plan, 21, 23), [(22, a), (22, b), (23, c)])
        self.assertEqual(eligible(plan, 22, 23), [(23, c)])
        self.assertEqual(eligible(plan, 23, 23), [])
        self.assertEqual(preview(plan, 22), (dependencies(plan), {21: [(22, a), (22, b)], 22: []}))
        with self.assertRaisesRegex(RuntimeError, "pipeline range"):
            preview(plan, 24)
        self.assertEqual(plan, before)
        shorter = self.parse(pipeline=policy | {"lookahead": 1})
        self.assertEqual(eligible(shorter, 21, 23), [(22, a), (22, b)])
        self.assertNotEqual(shorter["digest"], plan["digest"])
        for current, through in ((20, 22), (21, 24), (22, 21), (True, 22), (21, 22.0)):
            with self.subTest(current=current, through=through), self.assertRaises(RuntimeError):
                eligible(plan, current, through)

    def test_static_capacity_always_leaves_room_for_current_work(self):
        self.plan["tasks"][1] = task(module("app", weight=2), module("small"))
        policy = dict(lookahead=1, early=["22:app", "22:small"])
        for cap, expected in ((1, []), (2, ["small"]), (3, ["app", "small"])):
            with self.subTest(cap=cap):
                plan = self.parse(pipeline=policy, pool={"max_agents": cap})
                self.assertEqual([m["id"] for _, m in eligible(plan, 21, 22)], expected)

    def test_explicit_edges_release_only_after_prior_acceptance(self):
        self.plan["tasks"][2] = task(module("qa"), module("slow"), module("child", depends_on=["qa"]))
        plan = self.parse(pipeline=dict(lookahead=7, early=["22:app", "23:qa", "23:slow"],
                                        depends_on={"22:app": ["21:base"], "23:qa": ["21:base"],
                                                    "23:slow": ["21:base", "22:app"],
                                                    "23:child": ["22:app"]}))
        deps = dependencies(plan)
        self.assertEqual(deps, {"21:base": (), "22:app": ("21:base",), "23:qa": ("21:base",),
                                "23:slow": ("21:base", "22:app"), "23:child": ("23:qa", "22:app")})
        self.assertEqual(waves(deps), [["21:base"], ["22:app", "23:qa"], ["23:slow", "23:child"]])
        self.assertEqual(eligible(plan, 21, 23), [])
        self.assertEqual(eligible(plan, 22, 23), [(23, module("qa"))])

    def test_local_and_cross_batch_ownership_include_implicit_edges(self):
        plan = self.parse(tasks=[
            task(module("api", "src/io/", interfaces=["Api:v1"]), module("config", "config")),
            task(module("api", "ＳＲＣ/IO/mod.py"), module("locked", interfaces=["api:V1"]),
                 module("follow", "src/IO/mod.py"), module("other", "src/io2/file")),
            task(module("qa", "SRC/"))],
            pipeline=dict(lookahead=2, early=["22:api", "22:locked", "22:other", "23:qa"],
                          depends_on={"22:api": ["21:api"]}))
        deps = dependencies(plan)
        self.assertEqual(deps["22:api"], ("21:api",))
        self.assertEqual(deps["22:locked"], ("21:api",))
        self.assertEqual(deps["22:follow"], ("22:api", "21:api"))
        self.assertIn("21:api", deps["23:qa"])
        self.assertIn("22:other", deps["23:qa"])
        self.assertEqual(eligible(plan, 21, 23), [(22, module("other", "src/io2/file"))])
        self.assertEqual(eligible(plan, 22, 23), [])

    def test_integrator_write_scope_blocks_even_without_a_named_writer(self):
        plan = self.parse(tasks=[
            task(module("a", "src/a"), module("b"), allowed=["src/", "b.py", "notes"]),
            task(module("fresh", "SRC/new"), module("docs", "notes"),
                 module("mix", "b.py", "src/other"), module("open", "src2/new"))],
            pipeline=dict(lookahead=1, early=["22:fresh", "22:docs", "22:mix", "22:open"]))
        deps = dependencies(plan)
        for key in ("22:fresh", "22:docs", "22:mix"):
            self.assertEqual(deps[key], ("21:a", "21:b"))
        self.assertEqual(eligible(plan, 21, 22), [(22, module("open", "src2/new"))])

    def test_paos_checkpoint_permissions_do_not_serialize_all_batches(self):
        tasks = [task(module("a"), allowed=["a.py", *CHECKPOINTS]),
                 task(module("b", "management/notes.md"),
                      allowed=["management/notes.md", *CHECKPOINTS])]
        fields = dict(adapter="paos", repo="JayM0826/PAOS", tests=[], tasks=tasks,
                      pipeline=dict(lookahead=1, early=["22:b"]))
        plan = self.parse(**fields)
        self.assertEqual(dependencies(plan), {"21:a": (), "22:b": ()})
        self.assertEqual(eligible(plan, 21, 22), [(22, tasks[1]["modules"][0])])
        tasks[1]["modules"][0]["allowed"] = [CHECKPOINTS[0]]
        with self.assertRaisesRegex(RuntimeError, "reserved"):
            self.parse(**fields)

    def test_invalid_pipeline_fields_and_references_are_closed(self):
        invalid = [None, [], True, {}, {"early": []}, {"lookahead": 2},
                   self.policy | {"allow_all": True}]
        invalid.extend(self.policy | {"lookahead": value} for value in (0, -1, 8, True, 1.0, "1"))
        invalid.extend(self.policy | {"early": value} for value in (
            None, False, "22:app", [{}], ["22:app", "22:app"], ["21:base"], ["022:app"],
            ["22:app "], ["+22:app"], ["app"], ["22:unknown"], ["24:qa"]))
        invalid.extend(self.policy | {"depends_on": value} for value in (
            None, [], {"app": ["21:base"]}, {"22:app": ["23:qa"]}, {"23:qa": ["23:qa"]},
            {"22:app": ["21:no"]}, {"22:app": "21:base"}, {"22:app": [None]},
            {"22:app": ["21:base", "21:base"]}))
        for policy in invalid:
            with self.subTest(policy=policy), self.assertRaises(RuntimeError):
                self.parse(pipeline=policy)
        with self.assertRaisesRegex(RuntimeError, "batch number"):
            self.parse(first=999999, pipeline=self.policy)

    def test_early_grants_exclude_explicit_and_implicit_local_followers(self):
        for future in (task(module("a"), module("app", depends_on=["a"])),
                       task(module("a", "same"), module("app", "same")),
                       task(module("a", interfaces=["api"]), module("app", interfaces=["API"]))):
            with self.subTest(future=future), self.assertRaisesRegex(RuntimeError, "roots"):
                self.parse(tasks=[self.plan["tasks"][0], future],
                           pipeline={"lookahead": 1, "early": ["22:app"]})

    def test_duplicate_json_keys_cannot_hide_a_grant(self):
        text = json.dumps(self.plan | {"pipeline": self.policy})
        self.profile.write_text(text.replace('"early":', '"early": [], "early":'), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "Duplicate"):
            parse(self.profile)
