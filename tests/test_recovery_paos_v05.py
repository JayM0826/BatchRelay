"""Local Git round trip with PAOS implementation and checkpoint commits."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from batchrelay import paos
from batchrelay.engine import Engine

if __package__:
    from .test_engine import Fixture
    from .test_vcs import git
else:
    from test_engine import Fixture
    from test_vcs import git


CODE = "distribution/qemu/example.txt"
CHECK = ["python", "-B", "oracle.py"]


class PAOSRecovery(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        seed, self.origin = root / "seed", root / "origin.git"
        git(root, "init", str(seed))
        git(seed, "symbolic-ref", "HEAD", "refs/heads/main")
        for name in paos.CHECKPOINTS:
            path = seed / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"initial\n")
        (seed / "oracle.py").write_bytes(
            b"from pathlib import Path\n"
            b"assert Path('distribution/qemu/example.txt').read_bytes() == b'ready\\n'\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-m", "initial")
        git(seed, "clone", "--bare", "--no-hardlinks", ".", str(self.origin))
        self.base = git(seed, "rev-parse", "HEAD")

        f = self.f = Fixture(root)
        f.n = 6
        f.policy.update(repo="JayM0826/PAOS", adapter="paos", revision=self.base, tests=[])
        f.policy["tasks"][0]["allowed"] = [CODE, *paos.CHECKPOINTS]
        f.api.main.return_value = self.base
        f.api.find_issue.return_value = 10
        f.api.find_pull.return_value = None
        f.api.pull.side_effect = self.open_pull
        f.api.merge.side_effect = self.merge
        f.agent.run.side_effect = self.turn
        f.test.side_effect = self.run_oracle
        # The canonical PAOS origin and its pinned generator are unavailable offline.
        self.enterContext(patch.object(paos, "brief", return_value={"agent_limit": 2}))
        self.enterContext(patch.object(paos, "TESTS", [CHECK]))

    def run_batch(self, recover=False):
        f = self.f
        engine = Engine(f.policy, f.root, f.api, f.agent, "codex", test=f.test, poll=0)
        engine.url = str(self.origin)
        with redirect_stdout(StringIO()):
            engine.run(6, recover, preflight=f.agent.probe)

    def turn(self, path, prompt, writable, *args):
        if writable:
            branch = self.f.journal()["branch"]
            code = path / CODE
            code.parent.mkdir(parents=True)
            code.write_bytes(b"ready\n")
            note = (f"Branch / 分支 · `{branch}`\nBaseline / 基线 · `BASELINE_SHA`\n"
                    "## Next batch / 下一批\n- Batch / 批次 · 7\n"
                    "- Agent limit / 子 Agent 上限 · 2\n"
                    + "".join(f"- {label} · Test / 测试\n" for label in paos._TEXT.values()))
            (path / paos.CHECKPOINTS[0]).write_bytes(note.encode())
            for name in paos.CHECKPOINTS[1:]:
                (path / name).write_bytes(b"updated\n")
        elif "Independent read-only" in prompt:
            self.f.heads[6] = git(path, "rev-parse", "HEAD")
        return self.f.turn(path, prompt, writable, *args)

    def run_oracle(self, executable, path, command, check, timeout):
        self.assertEqual(command, CHECK)
        check()
        if self.f.test.call_count == 1:
            raise RuntimeError("interrupted before validation")
        subprocess.run([sys.executable, "-I", "-S", *command[1:]], cwd=path,
                       capture_output=True, timeout=timeout, check=True)
        check()

    def open_pull(self, branch, title, body):
        head = git(self.origin, "rev-parse", "refs/heads/" + branch)
        self.assertEqual(head, self.f.heads[6])
        tree = git(self.origin, "rev-parse", head + "^{tree}")
        sha = git(self.origin, "commit-tree", tree, "-p", self.base, "-p", head, "-m", "merge")
        git(self.origin, "update-ref", "refs/pull/11/merge", sha)
        self.f.merges[11] = sha
        return self.f.open_pr(branch, title, body)

    def merge(self, number, head, base, branch):
        git(self.origin, "update-ref", "refs/heads/main", self.f.merges[number], base)
        return self.f.merge(number, head, base, branch)

    def test_reject_modified_worktree_then_deliver_exact_checkpoint(self):
        f = self.f
        with self.assertRaisesRegex(RuntimeError, "interrupted before validation"):
            self.run_batch()
        saved = f.journal()
        self.assertEqual(saved["phase"], "candidate")
        code = f.root / "6" / saved["workspace"] / CODE
        code.write_bytes(b"changed\n")
        with self.assertRaises(RuntimeError):
            self.run_batch(recover=True)
        self.assertEqual(git(self.origin, "rev-parse", "main"), self.base)
        self.assertFalse(git(self.origin, "branch", "--list", saved["branch"]))
        f.test.assert_called_once()
        f.api.pull.assert_not_called()

        code.write_bytes(b"ready\n")
        self.run_batch(recover=True)
        state = f.journal()
        self.assertEqual(state["phase"], "complete")
        self.assertEqual(state["head"], saved["head"])
        self.assertEqual(state["implementation"], saved["implementation"])
        self.assertEqual(state["required"], sorted(paos.workflows([CODE], 6)))
        self.assertEqual(git(self.origin, "rev-parse", "main^2"), saved["head"])
        self.assertEqual(git(self.origin, "rev-parse", "main^2^"), saved["implementation"])
        self.assertEqual(git(self.origin, "rev-parse", "main^2^^"), self.base)
        note = git(self.origin, "show", "main:" + paos.CHECKPOINTS[0])
        self.assertIn("Baseline / 基线 · `" + saved["implementation"] + "`", note)
        self.assertEqual(f.test.call_count, 2)
        self.assertEqual([event[1] for event in f.events], [False, True, False])
        f.api.issue.assert_called_once()
        f.api.pull.assert_called_once()
        f.api.merge.assert_called_once()
