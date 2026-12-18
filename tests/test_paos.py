"""Offline PAOS profile tests. No checkout, GitHub access or Codex account needed."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from batchrelay import paos


SHA = "a" * 40
BRANCH = "relay/6"
PAYLOAD = {
    "revision": SHA, "main_checked": True, "ci_checked": False, "launch_authorized": False,
    "baseline": "b" * 40, "branch": "historical", "batch": 6, "agent_limit": 8,
    **{key: "Test / 测试" for key in paos._TEXT}, "blockers": paos._DEFERRED_6,
}
LINES = [
    f"Branch / 分支 · `{BRANCH}`", "Baseline / 基线 · `BASELINE_SHA`",
    "", "## Next batch / 下一批", "", "- Batch / 批次 · 7", "- Agent limit / 子 Agent 上限 · 8",
    *(f"- {label} · Test / 测试" for label in paos._TEXT.values()),
]
NOTE = ("\r\n".join(LINES) + "\r\n").encode()
STATUS = "".join(f" M {p}\0" for p in paos.CHECKPOINTS)


class PaosTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in (*paos.CHECKPOINTS, paos._GENERATOR):
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"test")
        self.note = self.root / paos.CHECKPOINTS[0]
        self.note.write_bytes(NOTE)

    def test_limited_json_authority_and_blockers(self):
        paos._validate(PAYLOAD, 6, SHA)
        paos._validate(dict(PAYLOAD, batch=7, blockers=paos._NONE), 7, SHA)
        for field, value in (("batch", 7), ("agent_limit", True), ("agent_limit", 9),
                             ("revision", "f" * 40), ("ci_checked", True), ("main_checked", 1),
                             ("launch_authorized", True), ("milestone", "Only English"),
                             ("blockers", paos._DEFERRED_6 + " new risk"),
                             ("command", "side effect")):
            with self.subTest(field=field, value=value), self.assertRaises(RuntimeError):
                paos._validate({**PAYLOAD, field: value}, 6, SHA)
        with self.assertRaises(RuntimeError):
            paos._validate(dict(PAYLOAD, batch=7), 7, SHA)

    def test_batch_7_handover_records_blockers_without_authorizing_launch(self):
        blocked = dict(PAYLOAD, batch=7, blockers="Review pending / 等待审核")
        good = ["", "refs/heads/main", SHA, "", paos._ORIGIN]

        def read_brief(payload, **kwargs):
            with patch.object(paos, "_run", side_effect=good + [json.dumps(payload)]), \
                    patch.object(paos, "_DIGEST", sha256(b"test").hexdigest()):
                return paos.brief(self.root, 7, SHA, **kwargs)

        self.assertEqual(read_brief(blocked, intake=False), blocked)
        with self.assertRaisesRegex(RuntimeError, "unresolved blockers"):
            read_brief(blocked)
        with self.assertRaisesRegex(RuntimeError, "authority"):
            read_brief(dict(blocked, launch_authorized=True), intake=False)

    def test_brief_verifies_local_context_before_invoking_generator(self):
        good = ["", "refs/heads/main", SHA, "", paos._ORIGIN]
        for i, wrong in enumerate(["subdir/", "refs/heads/topic", "c" * 40, "?? dirty\0",
                                   paos._ORIGIN + ".attacker"]):
            with self.subTest(i=i), patch.object(paos, "_run", side_effect=good[:i] + [wrong]), \
                    self.assertRaises(RuntimeError):
                paos.brief(self.root, 6, SHA)
        with patch.object(paos, "_run", side_effect=good), self.assertRaisesRegex(RuntimeError, "generator"):
            paos.brief(self.root, 6, SHA)
        with patch.object(paos, "_run", side_effect=good + [json.dumps(PAYLOAD)]) as run, \
                patch.object(paos, "_DIGEST", sha256(b"test").hexdigest()):
            self.assertEqual(paos.brief(self.root, 6, SHA), PAYLOAD)
            self.assertEqual(run.call_args.args[2:],
                             ("-I", "-S", "-B", "tools/batch_brief.py", "--batch", "6",
                              "--check-main", "--json"))

    def test_checkpoint_binds_only_marker_preserving_line_endings_and_blockers(self):
        with patch.object(paos, "_run", side_effect=["", "refs/heads/" + BRANCH, SHA, STATUS]):
            paos.checkpoint(self.root, 6, BRANCH, SHA)
        self.assertEqual(self.note.read_bytes(), NOTE.replace(b"BASELINE_SHA", SHA.encode()))

    def test_checkpoint_requires_three_unstaged_modifications_and_complete_brief(self):
        for bad in (STATUS + "?? extra\0", STATUS.replace(" M ", "M  "), STATUS.split("\0")[0]):
            with self.subTest(status=bad), patch.object(paos, "_verify_checkout", return_value=bad), \
                    self.assertRaises(RuntimeError):
                paos.checkpoint(self.root, 6, BRANCH, SHA)
        for bad in (NOTE + b"BASELINE_SHA", NOTE.replace(b"relay/6", b"other"),
                    NOTE.replace(b" 7\r", b" 6\r"), NOTE.replace(b" 8\r", b" 9\r"),
                    NOTE.replace(b"Test / ", b""), NOTE + LINES[-1].encode()):
            self.note.write_bytes(bad)
            with self.subTest(case=bad), patch.object(paos, "_verify_checkout", return_value=STATUS), \
                    self.assertRaises(RuntimeError):
                paos.checkpoint(self.root, 6, BRANCH, SHA)
            self.assertEqual(self.note.read_bytes(), bad)

    def test_optional_anchors_bind_all_three_records_to_the_real_implementation(self):
        origin = "b" * 40
        branch = "relay/batch-6-" + origin[:10]
        prefix = paos.reconciliation_anchor(6, branch, origin).encode() + b" caption\r\n"
        for name in paos.CHECKPOINTS:
            path = self.root / name
            path.write_bytes(prefix + path.read_bytes().replace(BRANCH.encode(), branch.encode()))
        with patch.object(paos, "_verify_checkout", return_value=STATUS):
            paos.checkpoint(self.root, 6, branch, SHA, intake_base=origin)
        for name in paos.CHECKPOINTS:
            self.assertIn(prefix.replace(b"IMPL_PREFIX", SHA[:8].encode()),
                          (self.root / name).read_bytes())
        self.assertIn(SHA.encode(), self.note.read_bytes())

    def test_workflows_follow_path_filters_and_batch_six_requires_qemu(self):
        ci, boot, micro = "ci.yml", "qemu-boot.yml", "micro-sensor-bench.yml"
        self.assertEqual(paos.workflows(["README.md", "Cargo.dir/a", "cts-notes"]), [ci])
        self.assertEqual(paos.workflows(["README.md"], batch=6), [ci, boot])
        for path in ("Cargo.lock", "Cargo.toml", "hardware/targets/arm/a", "pilot/file",
                     "crates/core/lib.rs", "distribution/qemu/init.sh", "cts/test.py",
                     "rust-toolchain.toml", ".github/workflows/qemu-boot.yml",
                     "tools/verify_linux_quickstart.py", "spec/tests/acceptance.json"):
            self.assertEqual(paos.workflows([path]), [ci, boot])
        for path in ("sdk/c/a", "profiles/micro/bench/a", ".github/workflows/micro-sensor-bench.yml"):
            self.assertEqual(paos.workflows([path]), [ci, micro])
            self.assertEqual(paos.workflows([path, "cts/a"]), [ci, boot, micro])

    def test_instructions_specify_checkpoint_and_no_auto_authorization(self):
        text = paos.instructions(6, BRANCH)
        self.assertEqual(text.count("BASELINE_SHA"), 1)
        self.assertIn(LINES[0], text)
        self.assertIn("number 7", text)
        self.assertIn(paos._NONE, text)
