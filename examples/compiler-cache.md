# Trusted Cargo builds / 受信 Cargo 构建

Use the standalone helper **only for a trusted local revision**, after reviewing the source, dependency lock, build scripts, compiler, registry and local tools. It runs native build scripts. Cargo's offline switch does not sandbox those processes or restrict their own network access. Do not run this on pull requests, worker drafts or a shared cache. GitHub Actions is rejected. BatchRelay's sandboxed tests and independent reproducibility builds keep their own storage.

仅在本机使用独立工具编译**已审查且受信的提交**。请核对源码、依赖锁、构建脚本、编译器、依赖源及本机工具。工具会运行原生构建脚本。Cargo 离线选项没有进程隔离或限制脚本自身联网的能力。禁止用于 PR、未审核的开发草稿及共享缓存。工具拒绝在 GitHub Actions 运行。BatchRelay 沙箱测试和独立可复现构建继续使用独立存储。

## PowerShell

From the BatchRelay source directory, point `$repo` at the local Cargo project and supply the full approved SHA. Install the native Rust toolchain and populate a dedicated offline Cargo home in advance. Use an absolute, short, private cache path outside Git. The project needs a root Cargo.toml and Cargo.lock. The helper supports local packages and public crates.io dependencies. Cargo configuration overrides, repository symlinks and submodules are unsupported.

在 BatchRelay 源码目录运行。将 `$repo` 指向本地 Cargo 项目并填写已审核的完整 SHA。预先准备原生 Rust 工具链和专用的离线 Cargo 目录。缓存目录须使用 Git 仓库外较短的绝对路径，仅允许当前操作者写入。项目根目录须有 Cargo.toml 和 Cargo.lock。支持本地包和公开 crates.io 依赖，不支持 Cargo 配置覆盖、仓库符号链接或子模块。

```powershell
$repo = Read-Host 'Local project root / 本地项目根目录'
$sha = Read-Host 'Reviewed commit (40 hex characters) / 已审核的 40 位提交号'
$target = ((rustc -vV | Select-String '^host: ').Line -split ' ')[1]
$cache = Join-Path $env:LOCALAPPDATA 'BatchRelay\compiler'
$project = @('--repo', $repo, '--trusted-revision', $sha, '--namespace', 'demo',
             '--target', $target, '--jobs', '4')
python -B -m batchrelay.buildcache @project --cache-root $cache
if ($LASTEXITCODE) { throw 'Build failed' }
python -B -m batchrelay.buildcache @project --cache-root $cache
if ($LASTEXITCODE) { throw 'Repeat build failed' }
```

The helper reads the pinned HEAD blobs into a disposable source snapshot. Working edits and ignored files are excluded. Every invocation runs `cargo build --workspace --frozen`. On reuse it first cleans local packages in the dedicated target. The `fresh` counter counts Cargo compiler-artifact records reused for dependencies. `rebuilt` includes `local_rebuilt`. The command reports executable digests and elapsed seconds, never a test verdict. Builds in different temporary directories can embed different paths.

工具把锁定的 HEAD 文件读取到临时目录，排除工作区改动和忽略文件。每次均执行 `cargo build --workspace --frozen`。复用时先清理专用目标目录中的本地包。输出的 `fresh` 统计 Cargo 报告复用的依赖编译产物，`rebuilt` 包括 `local_rebuilt`。输出还包括可执行文件摘要和耗时，不判定测试结果。不同临时目录的构建可能嵌入不同路径。

Use a distinct namespace per trusted project. Compiler identities, effective environment, manifest and lockfile IDs, target and profile partition cache entries. Add `--release` for a separate release profile. A changed or incomplete target fails verification. Inspect it before choosing a fresh private root. Never upload compiler caches, which can contain executable code and sensitive debug data.

每个受信项目使用独立命名空间。编译器标识、生效环境、清单与锁文件标识、目标和构建模式参与缓存分区。可用 `--release` 选择独立的发布模式。目标目录被修改或构建中断可能导致校验失败，检查后可指定新的专用目录。缓存可能包含可执行代码和敏感调试信息，请勿上传。

## Two-clone check / 两份本地克隆对照

Use the same `$project` options. The benchmark creates two disposable local Git clones and a new private cache. It compares a cold build with a warm build of the same commit. Clone setup is excluded, and the benchmark requires at least one compiled registry dependency.

使用同一组 `$project` 参数。基准工具会创建两份临时本地 Git 克隆和一个独立的新缓存，对比同一提交的冷构建与热构建。耗时不含准备克隆的时间，要求至少一个可复用的已编译注册表依赖。

```powershell
python -B -m benchmarks.compiler_cache @project
if ($LASTEXITCODE) { throw 'Comparison failed' }
```
