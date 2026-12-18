from copy import deepcopy
from itertools import permutations
import unittest

from batchrelay.graph import ancestors, schedule, validate_task


def module(name="parser", path="src/parser.py", **settings):
    return dict(id=name, goal="Add a parser", allowed=[path]) | settings


def task(*modules, allowed=None):
    return dict(goal="Build the CLI", allowed=allowed or ["src/"], modules=list(modules))


class ModulePolicy(unittest.TestCase):
    def test_legacy_and_modular_tasks_are_immutable(self):
        legacy = dict(goal="Build the CLI", allowed=["src/"])
        validate_task(legacy)
        self.assertNotIn("modules", legacy)
        plan = task(module("p_1", weight=8, interfaces=["api:Schema/v2"],
                           tests=[["python", "-B", "-m", "unittest"]]),
                    module("2-cli", "src/cli/", depends_on=["p_1"], weight=1))
        plan["context"] = "Share these project conventions."
        expected = deepcopy(plan)
        self.assertIsNone(validate_task(plan))
        self.assertEqual(schedule(plan["modules"]), {"p_1": (), "2-cli": ("p_1",)})
        self.assertEqual(plan, expected)

    def test_one_to_thirty_two_modules(self):
        modules = [module(f"m{i}", f"src/{i}.py") for i in range(32)]
        validate_task(task(*modules))
        self.assertEqual(list(schedule(modules).values()), [()] * 32)
        for invalid in ([], None, {}, [None], [*modules, module("extra")]):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                validate_task(task() | {"modules": invalid})

    def test_module_fields_must_be_trusted_and_bounded(self):
        for settings in (dict(shell=True), dict(goal=None), dict(goal=" \t"), dict(goal="x"*3001),
                         dict(weight=True), dict(weight=0), dict(weight=9), dict(weight=1.0),
                         dict(tests={}), dict(tests=["run"]), dict(tests=[[]]), dict(tests=[[0]]),
                         dict(tests=[["python", ""]]), dict(tests=[["python", "x\0y"]]),
                         dict(interfaces=["API", "api"]), dict(interfaces="api"),
                         dict(interfaces=[{}]), dict(interfaces=[""]), dict(interfaces=["v1\n"])):
            with self.subTest(settings=settings), self.assertRaises(RuntimeError):
                validate_task(task(module(**settings)))
        for field in ("id", "allowed", "goal"):
            incomplete = module()
            del incomplete[field]
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                validate_task(task(incomplete))

    def test_ids_are_unique_portable_filenames(self):
        for bad in ("", "a"*49, "Foo", "é", "a.", "_bad", "a..b", "a/b", r"a\b", "a\n",
                    "aux", "con", "com1", "lpt9", "prn", "nul", ".", "..", "parser", None, []):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                validate_task(task(module(), module(bad, "src/other.py")))

    def test_only_exact_file_or_directory_descendants_are_authorized(self):
        allowed = ["src/", "README.md"]
        for path in ("src/", "src/cli/", "src/cli/test.py", "README.md"):
            validate_task(task(module(path=path), allowed=allowed))
        for path in ("src", "src-old/a", "SRC/a", "readme.md", "README.md/bak", "README.md/"):
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, "scope"):
                validate_task(task(module(path=path), allowed=allowed))

    def test_protected_paths_traversal_and_aliases(self):
        for path in ("", "../a", "./a", "/absolute", "C:/a", "src//a", "src/a/../b", r"src\a",
                     "src/a.", "src/aux.txt", "src/COM¹.dat", "src/.gIt/config", "src/.ＧＩＴ/",
                     "src/.codex/", "src/.env.local", "src/test.PEM", "src/.ssh/key"):
            with self.subTest(path=path), self.assertRaises(RuntimeError):
                validate_task(task(module(path=path), allowed=["src/", path]))
        for paths in ([], [None], ["src/a", "src/A"], ["src/a", "src/a/"], "src/"):
            with self.subTest(paths=paths), self.assertRaises(RuntimeError):
                validate_task(task(module(allowed=paths)))

    def test_paos_checkpoints_and_their_parents_belong_to_integrator(self):
        for path in ("management/HANDOVER.md", "management/CURRENT.md", "MANAGEMENT/",
                     "management", "PROGRESS.md", "progress.MD/", "ＰＲＯＧＲＥＳＳ.md"):
            plan = task(module(path=path), allowed=[path])
            validate_task(plan)
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, "integrator"):
                validate_task(plan, paos=True)
        validate_task(task(module(path="management/decisions/"), allowed=["management/"]), paos=True)


class DependencyOrder(unittest.TestCase):
    def test_conflicts_respect_components_case_and_interface_tokens(self):
        modules = [module("base", "src/io/", interfaces=["API:v1"]),
                   module("sibling", "src/io2/test"),
                   module("nested", "ＳＲＣ/IO/sub/file.py"),
                   module("interface", "src/a", interfaces=["api:v1"]),
                   module("same", "SRC/A"),
                   module("file", "src/io")]
        self.assertEqual(schedule(modules), {
            "base": (), "sibling": (), "nested": ("base",), "interface": ("base",),
            "same": ("interface",), "file": ("base", "nested"),
        })

    def test_explicit_dependencies_first_and_no_inverted_conflict(self):
        modules = [module("client", depends_on=["schema", "model"]),
                   module("other"), module("model"), module("schema", "src/schema")]
        expected = {"other": (), "schema": (), "model": ("other",),
                    "client": ("schema", "model", "other")}
        deps = schedule(modules)
        self.assertEqual(list(deps.items()), list(expected.items()))
        self.assertEqual(ancestors(deps, "client"), ("other", "schema", "model"))
        self.assertEqual(ancestors(deps, "other"), ())

    def test_blocked_writer_does_not_stall_a_ready_peer(self):
        modules = [module("client", depends_on=["schema"]),
                   module("schema", "src/schema"), module("ready")]
        deps = schedule(modules)
        self.assertEqual(deps, {"schema": (), "ready": (), "client": ("schema", "ready")})
        self.assertEqual(ancestors(deps, "ready"), ())

    def test_overlapping_diamond_in_every_declaration_order(self):
        modules = (module("a"), module("b", "src/b", depends_on=["a"]),
                   module("c", "src/c", depends_on=["a"]),
                   module("d", depends_on=["b", "c"]))
        for order in permutations(modules):
            deps = schedule(list(order))
            self.assertEqual(deps["b"], ("a",))
            self.assertEqual(deps["c"], ("a",))
            self.assertEqual(ancestors(deps, "d"), tuple(deps)[:-1])
            self.assertEqual(list(deps.items()), list(schedule(list(order)).items()))

    def test_invalid_references_and_cycles(self):
        for refs in (None, "b", [None], [{}], ["b", "b"], ["missing"], ["a"], ["c"]):
            with self.subTest(refs=refs), self.assertRaises(RuntimeError):
                validate_task(task(module("a", depends_on=refs), module("b", depends_on=["a"]),
                                   module("c", depends_on=["b"])))
        for deps in ({"b": ()}, {"a": ("b",)}, {"a": ("b",), "b": ("a",)}):
            with self.subTest(deps=deps), self.assertRaises(RuntimeError):
                ancestors(deps, "a")
