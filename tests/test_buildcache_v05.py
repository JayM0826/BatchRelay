import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from batchrelay import buildcache as bc


class CompilerCache(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo, self.cache = self.root / "repo", self.root / "private"
        self.repo.mkdir()
        for name in ("GITHUB_ACTIONS", "CARGO_HOME"):
            previous = os.environ.pop(name, None)
            if previous is not None:
                self.addCleanup(os.environ.__setitem__, name, previous)
        os.environ["CARGO_HOME"] = str(self.root / "registry")
        self.addCleanup(os.environ.pop, "CARGO_HOME", None)

    def test_key(self):
        values = dict(namespace="project", target="a-b", release=False,
                      inputs={"Cargo.toml": "a", "Cargo.lock": "b", "rust-toolchain.toml": "c"},
                      tools={"cargo": "1", "rustc": "2", "cc": "3"}, environment={"PATH": "tools"})
        initial = bc._key(**values)
        for change in (dict(namespace="second"), dict(target="x-y"), dict(release=True),
                       dict(environment={"PATH": "other"})):
            self.assertNotEqual(initial, bc._key(**(values | change)))
        for field in ("inputs", "tools"):
            for key in values[field]:
                changed = values[field] | {key: "changed"}
                self.assertNotEqual(initial, bc._key(**(values | {field: changed})))

    def test_credentials_and_wrappers_are_not_forwarded(self):
        with patch.dict(os.environ, {"GITHUB_TOKEN": "private", "RUSTC_WRAPPER": "untrusted",
                                     "CARGO_REGISTRY_TOKEN": "private", "RUSTFLAGS": "-A warnings",
                                     "CARGO_TARGET_DIR": "redirect", "RUST_LOG": "debug"}):
            env = bc._environment()
            self.assertFalse(set(env) & {"GITHUB_TOKEN", "RUSTC_WRAPPER", "CARGO_REGISTRY_TOKEN",
                                         "RUSTFLAGS", "CARGO_TARGET_DIR", "RUST_LOG"})
            self.assertEqual(env["CARGO_NET_OFFLINE"], "true")
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "")

    def test_rejects_unsafe_inputs_before_any_command(self):
        (self.repo / ".git").mkdir()
        opts = dict(repo=self.repo, namespace="demo", trusted_revision="a"*40,
                    target="a-b", cache_root=self.cache)
        with patch.object(bc, "_run") as run:
            for bad in (dict(repo=self.root), dict(cache_root=self.repo / "target"), dict(cache_root=self.root),
                        dict(cache_root=Path("relative")), dict(namespace="../cache"),
                        dict(trusted_revision="main"), dict(target="../x"), dict(release=1),
                        dict(jobs=False), dict(jobs=65)):
                with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                    bc.build(**(opts | bad))
            with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), self.assertRaises(RuntimeError):
                bc.build(**opts)
            run.assert_not_called()

    def test_rejects_changed_target_and_missing_seal(self):
        self.cache.mkdir()
        seal, target = bc._managed(self.cache, "a")
        target.mkdir()
        (target / "artifact").write_bytes(b"compiled")
        with self.assertRaises(RuntimeError):
            bc._managed(self.cache, "a")
        seal.write_text(json.dumps({"key": "a", "digest": bc._fingerprint(target)}))
        self.assertEqual(bc._managed(self.cache, "a"), (seal, target))
        with self.assertRaises(RuntimeError):
            bc._managed(self.cache, "other")
        (target / "artifact").write_bytes(b"tampered")
        with self.assertRaises(RuntimeError):
            bc._managed(self.cache, "a")

    def test_linked_parent_cannot_redirect_output(self):
        try:
            self.cache.symlink_to(self.repo, target_is_directory=True)
        except OSError:
            self.skipTest("Host cannot create directory symlinks")
        with self.assertRaises(RuntimeError):
            bc._directory(self.cache / "child")

    def test_config_override_is_not_honored(self):
        (self.root / ".cargo").mkdir()
        (self.root / ".cargo/config").touch()
        with self.assertRaises(RuntimeError):
            bc._directory(self.cache)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), "-c", "user.email=local@example.invalid",
                                        "-c", "user.name=Test", "-c", "commit.gpgSign=false",
                                        "-c", "core.autocrlf=false", *args], stderr=subprocess.DEVNULL)

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "test")
        return self.git("rev-parse", "HEAD").strip().decode()

    def test_pin_regular_committed_bytes_despite_timestamp_or_dirty_tree(self):
        self.git("init", "-q")
        (self.repo / "Cargo.toml").write_bytes(b"manifest")
        (self.repo / "Cargo.lock").write_bytes(b"lock")
        source = self.repo / "main.rs"
        source.write_bytes(b"one")
        first = self.commit()
        source.write_bytes(b"two")
        os.utime(source, (100, 100))
        second = self.commit()
        source.write_bytes(b"uncommitted")
        (self.repo / "secret").touch()
        self.cache.mkdir()
        with self.assertRaises(RuntimeError):
            bc._snapshot(self.repo, first, self.cache, bc._environment(), None)
        inputs = bc._snapshot(self.repo, second, self.cache, bc._environment(), None)
        self.assertEqual(set(inputs), {"Cargo.lock", "Cargo.toml"})
        self.assertEqual((self.cache / "main.rs").read_bytes(), b"two")
        self.assertFalse((self.cache / "secret").exists())

    def test_hot_build_cleans_workspace_and_verifies_real_artifact_records(self):
        folder = self.cache / "target"
        folder.mkdir(parents=True)
        exe = folder / "demo"
        exe.write_bytes(b"actual")
        meta = {"target_directory": str(folder), "workspace_members": ["local"],
                "packages": [{"id": "local", "name": "demo", "version": "1.0.0",
                              "manifest_path": str(self.repo / "Cargo.toml"), "source": None}]}
        external = dict(reason="compiler-artifact", package_id="dep", fresh=True)
        local = dict(reason="compiler-artifact", package_id="local", fresh=False, executable=str(exe))
        for release, reuse in ((False, False), (True, False), (True, True)):
            local["fresh"] = reuse
            events = "\n".join(map(json.dumps, [external, local]))
            with patch.object(bc, "_run", side_effect=[json.dumps(meta), b"", b"", events]) as run:
                args = (self.repo, "a-b", folder, {}, release, 2, None)
                if reuse:
                    with self.assertRaises(RuntimeError):
                        bc._cargo(*args, warm=True)
                else:
                    summary = bc._cargo(*args, warm=True)
                    self.assertEqual(summary, dict(fresh=1, rebuilt=1, local_rebuilt=1,
                                                   artifacts={"demo": bc._digest(exe)}))
                    self.assertNotIn(str(self.repo), json.dumps(summary))
                commands = [call.args[0] for call in run.call_args_list]
                self.assertEqual([c[1] for c in commands], ["metadata", "clean", "clean", "build"])
                _, target_clean, host_clean, build = commands
                self.assertNotIn("--target", host_clean)
                for cmd in (target_clean, build):
                    self.assertEqual(cmd[cmd.index("--target") + 1], "a-b")
                for cmd in (target_clean, host_clean, build):
                    self.assertEqual(cmd[cmd.index("--target-dir") + 1], str(folder))
                    self.assertEqual("--release" in cmd, release)
                for cmd in (target_clean, host_clean):
                    self.assertEqual(cmd[cmd.index("--package") + 1], "demo@1.0.0")
                self.assertTrue(all("--frozen" in c for c in commands))

    def test_no_build_after_failed_clean(self):
        meta = {"target_directory": str(self.cache), "workspace_members": ["local"],
                "packages": [{"id": "local", "name": "demo", "version": "1.0.0",
                              "manifest_path": str(self.repo / "Cargo.toml"), "source": None}]}
        for completed in (0, 1):
            effects = [json.dumps(meta)] + [b""] * completed + [RuntimeError]
            with patch.object(bc, "_run", side_effect=effects) as run:
                with self.assertRaises(RuntimeError):
                    bc._cargo(self.repo, "a-b", self.cache, {}, False, 2, None, warm=True)
                self.assertEqual(run.call_count, 2 + completed)
