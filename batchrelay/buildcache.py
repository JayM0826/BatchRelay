"""Opt-in, local compiler reuse for a trusted, pinned, offline Cargo workspace.

Not a sandbox. Never run this against a candidate, PR or shared writable cache.
Only Cargo's third-party dependencies may be fresh. A warm build is not a test.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time

from .config import require
from .state import lock, save


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _plain(path, *, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    require(expected(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400,
            "Linked or special cache path")


def _directory(path):
    require(path.is_absolute() and ".." not in path.parts and not path.drive.startswith("\\\\"),
            "Expected an absolute local path")
    for folder in (*reversed(path.parents), path):
        if os.path.lexists(folder):
            _plain(folder, directory=True)
        require(not os.path.lexists(folder / ".git"), "Cache must be outside Git")
        _no_config(folder / ".cargo")


def _no_config(folder):
    for name in ("config", "config.toml"):
        require(not os.path.lexists(folder / name), "Cargo configuration overrides unsupported")


def _fingerprint(folder):
    """Reject altered or partially written compiler outputs, including linked directories."""
    _plain(folder, directory=True)
    digest = hashlib.sha256()
    for path in sorted(folder.iterdir(), key=lambda p: p.name):
        digest.update(os.fsencode(path.name) + b"\0")
        if path.is_dir():
            digest.update(b"D" + _fingerprint(path).encode())
        else:
            _plain(path)
            digest.update(b"F" + _digest(path).encode())
    return digest.hexdigest()


def _run(argv, cwd, env, check, *, data=None):
    """No shell, command echo, build diagnostics, or credentials in returned evidence."""
    if check:
        check()
    nt = os.name == "nt"
    with subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          stdin=subprocess.PIPE if data else subprocess.DEVNULL,
                          start_new_session=not nt) as process:
        try:
            while True:
                try:
                    out, _ = process.communicate(input=data, timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    data = None
                    if check:
                        check()
            require(process.returncode == 0, f"Trusted build command failed ({process.returncode})")
            return out
        finally:
            if process.poll() is None:
                if nt:
                    subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                                   capture_output=True, timeout=10)
                else:
                    os.killpg(process.pid, signal.SIGKILL)
                process.kill()


def _environment():
    keep = {"CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "HOME", "USERPROFILE",
            "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "LOCALAPPDATA",
            "APPDATA", "TEMP", "TMP", "TMPDIR", "PROGRAMFILES", "PROGRAMFILES(X86)"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    home = Path(env.get("CARGO_HOME", Path.home() / ".cargo"))
    require(home.is_absolute(), "Use an absolute Cargo home")
    _no_config(home)
    return env | {"CARGO_HOME": str(home), "RUSTUP_AUTO_INSTALL": "0",
                  "CARGO_NET_OFFLINE": "true", "CARGO_INCREMENTAL": "0",
                  "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "",
                  "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0"}


def _snapshot(repo, revision, work, env, check):
    """Read regular committed blobs only. No Git checkout filters or local mtimes."""
    git = shutil.which("git")
    require(git, "Need a trusted Git installation")

    def read(*args, data=None):
        return _run([git, "-C", str(repo), *args], work, env, check, data=data)

    require(read("rev-parse", "HEAD").strip().decode() == revision,
            "Trusted revision does not match HEAD")
    files, ids = [], []
    for row in read("ls-tree", "-rz", "--full-tree", revision).split(b"\0")[:-1]:
        header, name = row.split(b"\t", 1)
        mode, kind, oid = header.split()
        parts = name.decode().split("/")
        require(kind == b"blob" and mode in (b"100644", b"100755")
                and all(part and part not in (".", "..") and part.lower() != ".git"
                        and not part.endswith((" ", ".")) and ":" not in part and "\\" not in part
                        and not PureWindowsPath(part).is_reserved() for part in parts),
                "Unsupported source path, symlink or submodule")
        files.append((work.joinpath(*parts), mode))
        ids.append(oid)
    raw = read("cat-file", "--batch", data=b"\n".join(ids) + b"\n")
    pos = 0
    inputs = {}
    for (path, mode), oid in zip(files, ids):
        end = raw.index(b"\n", pos)
        obj, kind, size = raw[pos:end].split()
        pos = end + 1 + int(size)
        require(obj == oid and kind == b"blob" and raw[pos:pos+1] == b"\n", "Invalid Git blob")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(raw[end+1:pos])
        if mode == b"100755":
            path.chmod(0o700)
        if path.name in ("Cargo.lock", "Cargo.toml", "rust-toolchain.toml", "rust-toolchain"):
            inputs[path.relative_to(work).as_posix()] = oid.decode()
        pos += 1
    require({"Cargo.lock", "Cargo.toml"} <= inputs.keys(), "Need a locked Cargo workspace")
    _no_config(work / ".cargo")
    return inputs


def _toolchain(work, env, target, check):
    tools = {}
    for name in ("cargo", "rustc", "cc", "c++", "gcc", "g++", "ar", "ld", "cl", "link"):
        resolved = shutil.which(name)
        if resolved:
            path = Path(resolved).resolve()
            require(not path.is_relative_to(work), "Compiler inside source snapshot")
            tools[name] = [str(path), _digest(path)]
    for name in ("cargo", "rustc"):
        require(name in tools, "Missing Cargo or Rust compiler")
        # Invoke by original name, since installations can use rustup proxy symlinks.
        version = _run([shutil.which(name), "-vV"], work, env, check).decode()
        require(f"host: {target}" in version.splitlines(), "Only the native Rust target is supported")
        tools[name].append(version)
    return tools


def _key(namespace, target, release, inputs, tools, environment):
    payload = ["cargo-v1", namespace, target, release, inputs, tools, environment]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _managed(root, key):
    """Only a successfully sealed private target directory can be reused."""
    record, target = root / "ready.json", root / "target"
    if os.path.lexists(record):
        _plain(record)
        require(json.loads(record.read_bytes()) == {"key": key, "digest": _fingerprint(target)},
                "Compiler cache changed; select a fresh private root")
    else:
        require(not os.path.lexists(target), "Incomplete compiler cache; select a fresh private root")
    return record, target


def _cargo(work, target, folder, env, release, jobs, check, *, warm):
    cargo = shutil.which("cargo")
    env = env | {"CARGO_TARGET_DIR": str(folder)}

    def run(command, *args):
        return _run([cargo, command, "--frozen", *args], work, env, check)

    meta = json.loads(run("metadata", "--format-version=1", "--filter-platform", target))
    require(Path(meta["target_directory"]) == folder and
            Path(meta.get("build_directory", folder)) == folder, "Unexpected Cargo target directory")
    local, packages = set(), []
    for pkg in meta["packages"]:
        if pkg["source"] is None:
            require(Path(pkg["manifest_path"]).resolve().is_relative_to(work), "External local package")
            local.add(pkg["id"])
            packages.extend(["--package", f'{pkg["name"]}@{pkg["version"]}'])
        else:
            require(pkg["source"] == "registry+https://github.com/rust-lang/crates.io-index",
                    "Only the public crates.io registry is supported")
    require(local and set(meta["workspace_members"]) <= local, "Missing local workspace packages")
    layout = ["--target-dir", str(folder)]
    if release:
        layout.append("--release")
    compilation = ["--target", target, *layout]
    # Cargo uses separate layouts for the explicit target and for host build
    # scripts and proc macros, even with a native target. Clean local packages
    # from both so a stale mtime cannot mask a source change.
    if warm:
        run("clean", *packages, *compilation)
        run("clean", *packages, *layout)
    output = run("build", "--workspace", *compilation, "--jobs", str(jobs), "--message-format=json")
    fresh = rebuilt = local_count = 0
    artifacts = {}
    for line in output.splitlines():
        event = json.loads(line)
        if event["reason"] != "compiler-artifact":
            continue
        if event["package_id"] in local:
            require(event["fresh"] is False, "Unexpected local artifact reuse")
            local_count += 1
            if event.get("executable"):
                path = Path(event["executable"])
                require(path.resolve().is_relative_to(folder), "Unexpected executable path")
                _plain(path)
                artifacts[path.name] = _digest(path)
        if event["fresh"]:
            fresh += 1
        else:
            rebuilt += 1
    require(local_count, "No workspace artifacts built")
    return dict(fresh=fresh, rebuilt=rebuilt, local_rebuilt=local_count, artifacts=artifacts)


def _checkout(repo):
    require(not os.getenv("GITHUB_ACTIONS"), "Trusted local builds only")
    repo = Path(repo)
    require(not repo.drive.startswith("\\\\"), "Expected a local Git checkout")
    repo = repo.resolve(strict=True)
    require(not repo.drive.startswith("\\\\") and (repo / ".git").exists(),
            "Expected a local Git checkout")
    return repo


def build(repo: Path, cache_root: Path, namespace: str, trusted_revision: str, target: str,
          *, release=False, jobs=1, check=None):
    """Compile a trusted local SHA. No publication, sandbox grants or test result caching."""
    start = time.monotonic()
    require(isinstance(namespace, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", namespace)
            and isinstance(trusted_revision, str) and re.fullmatch("[0-9a-f]{40}", trusted_revision)
            and isinstance(target, str) and re.fullmatch("[a-z0-9_]+(?:-[a-z0-9_]+)+", target)
            and type(release) is bool and type(jobs) is int and 1 <= jobs <= 64,
            "Invalid namespace, revision, target, profile or parallelism")
    repo = _checkout(repo)
    cache_root = Path(cache_root)
    _directory(cache_root)
    require(not repo.is_relative_to(cache_root) and not cache_root.is_relative_to(repo),
            "Use a separate cache root")
    cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = _environment()
    with tempfile.TemporaryDirectory(dir=cache_root) as temp:
        work = Path(temp)
        inputs = _snapshot(repo, trusted_revision, work, env, check)
        tools = _toolchain(work, env, target, check)
        key = _key(namespace, target, release, inputs, tools, env)
        root = cache_root / key
        _directory(root)
        root.mkdir(mode=0o700, exist_ok=True)
        owner = root / "owner.lock"
        if os.path.lexists(owner):
            _plain(owner)
        with lock(root):
            marker, folder = _managed(root, key)
            result = _cargo(work, target, folder, env, release, jobs, check, warm=marker.exists())
            if check:
                check()
            save(marker, {"key": key, "digest": _fingerprint(folder)})
    return dict(key=key, revision=trusted_revision, target=target,
                profile="release" if release else "dev", elapsed_s=round(time.monotonic()-start, 3),
                **result)


def parser(*, benchmark=False):
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--repo", required=True, type=Path)
    p.add_argument("--trusted-revision", required=True)
    p.add_argument("--namespace", required=True)
    p.add_argument("--target", required=True)
    p.add_argument("--release", action="store_true")
    p.add_argument("--jobs", type=int, default=1)
    if not benchmark:
        p.add_argument("--cache-root", required=True, type=Path)
    return p


def main():
    args = parser().parse_args()
    try:
        print(json.dumps(build(**vars(args)), sort_keys=True))
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, ValueError, KeyError):
        raise SystemExit("Could not verify local source, tools or compiler cache") from None


if __name__ == "__main__":
    main()
