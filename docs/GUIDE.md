# Your first BatchRelay project · 第一次使用 BatchRelay

[Preview / 预览](#preview) · [Local trial / 本地试跑](#trial) · [GitHub setup / 接入仓库](#configure) · [Run / 运行](#operate) · [Metrics / 指标](#metrics) · [Recovery / 恢复](#recovery)

**New to BatchRelay?** Start with one batch below. For several modular batches, the [v0.6 tutorial](V0.6.md) shows how to preview early work, limit resource use and verify reused changes. The [v0.5 guide](V0.5.md) covers scheduling within a batch, recovery, GitHub reads, sandbox tests and local Rust caching. See [v0.4](V0.4.md) for contracts, early checks, compact context and one-time base reconciliation.

**第一次使用 BatchRelay？** 请先按下文试跑一批。准备多批模块化任务时，按 [v0.6 教程](V0.6.md)预览可提前开发的模块，限制资源用量并核验复用的改动。[v0.5 指南](V0.5.md)介绍批内调度、恢复、GitHub 读取、沙箱测试和本地 Rust 缓存。[v0.4 指南](V0.4.md)介绍契约、提前检查、紧凑上下文和一次性基线核对。

**Start offline.** The first two steps use Windows PowerShell, Python 3.11+ and Git. Open PowerShell at the root of a trusted BatchRelay source checkout containing `batchrelay/`, `examples/` and `benchmarks/`. Keep that window open to reuse the variables. No package installation, GitHub login or Codex quota is needed for these steps.

**先离线体验。** 前两步只需 Windows PowerShell、Python 3.11 以上版本（含 3.11）和 Git。请在可信的 BatchRelay 源码根目录打开 PowerShell，确认能看到 `batchrelay/`、`examples/` 和 `benchmarks/`。在同一个窗口依次运行，方便复用变量。无需安装第三方 Python 包、登录 GitHub 或消耗 Codex 额度。

### Get the source · 获取源码

Already in the BatchRelay checkout? Skip to step 1. Otherwise, use a GitHub account with read access and start in a trusted directory outside any existing Git checkout. Confirm that the checked-out revision is the one you intend to run. Keep this tool separate from the project it will manage.

已在 BatchRelay 源码目录时可直接进入第一步。首次使用请先确认 GitHub 账号具备仓库读取权限，在其他 Git 工作区以外的可信目录执行以下命令。核对检出的版本，并将调度器与它管理的目标项目分开存放。

```powershell
git clone https://github.com/JayM0826/BatchRelay.git
if ($LASTEXITCODE -ne 0) { throw "Clone failed" }
Set-Location -LiteralPath .\BatchRelay
git log -1 --oneline
```

<a id="preview"></a>
## 1. Preview a dependency graph · 看懂任务分工

Imagine building a display name formatter. Give whitespace cleanup to `titles`, brackets to `labels` and the combined result to `display`. Copy the [example](../examples/parallel.json) into a new temporary folder. BatchRelay rejects plans inside any Git checkout to keep instructions under operator control.

假设要写一个名称格式化工具。`titles` 负责整理空白字符，`labels` 负责加括号，`display` 负责把两个函数组合起来。将[示例](../examples/parallel.json)复制到新建的临时目录中。为让操作者掌握授权范围，BatchRelay 会拒绝任何 Git 工作区内的计划。

```powershell
python --version
git --version
$demo = Join-Path ([IO.Path]::GetTempPath()) ("BatchRelay-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $demo | Out-Null
$preview = Join-Path $demo "parallel.json"
Copy-Item -LiteralPath .\examples\parallel.json -Destination $preview
python -B -m batchrelay plan "$preview" --explain
```

Look for these values in the JSON. / 在 JSON 输出中找到以下字段。

```text
launched    false
max_agents  8
waves       [["titles", "labels"], ["display"]]
min_turns   5
```

The first two modules can run together. After both pass and integrate, `display` starts with their changes. The widest wave has two workers even though the cap is eight. The minimum covers one acknowledgement, three workers and one review. The example allows 12 calls and at most one repair. A repair and re-review cost two more calls. `plan` checks the schedule locally and leaves the example's placeholder repository and revision untouched.

第一轮两个模块可以并行。两者都通过并集成后，`display` 才能基于它们的修改开工。即使并发上限设为 8，本例同一轮最多也只需 2 个开发会话。最少 5 次调用包括接单确认 1 次、开发 3 次、审核 1 次。示例每批最多调用 12 次，允许返修 1 次，返修与复审另需 2 次。`plan` 只做本地规划，示例仓库名和版本号仍是占位值。

<a id="trial"></a>
## 2. Measure actual overlap · 测量并行效果

The [trial](../benchmarks/trial.py) creates a separate temporary Git repository and two small Python modules with fixed tests. It runs the coordinator twice against that same baseline. Workers and review are scripted, Git integration and tests are real. The trial ignores `$preview` and ends before any GitHub publication.

[基准程序](../benchmarks/trial.py)会另建临时 Git 仓库，准备两个独立的 Python 模块和固定测试，用同一基线分别运行两次调度器。开发和审核由脚本模拟，Git 集成和测试实际执行。试跑使用内置任务，不会执行 `$preview` 中的计划，也不会发布到 GitHub。

```powershell
$report = Join-Path $demo "trial.json"
$trialReports = Join-Path $demo "reports"
python -B -m benchmarks.trial --agents 1,2 --modules 2 --repeat 1 --delay 2 --output "$report" --report-dir "$trialReports"
if ($LASTEXITCODE -ne 0) { throw "Trial failed. Check the report." }
$result = Get-Content -Raw -LiteralPath $report | ConvertFrom-Json
$result.runs | Format-Table agents,ok,peak_workers,overlap_s,elapsed_s
$result.runs | Format-Table agents,workspaces,sessions,shared_context_workers
$result.summary.'2'
Get-ChildItem -LiteralPath $trialReports -Recurse -Filter report.html
```

`--output` saves the comparison in a new JSON file. `--report-dir` keeps per-run reports after the temporary test repositories disappear. Give it an absolute path to a **new directory** and let the trial create it. Use a fresh path for each comparison.

`--output` 将对比结果保存为新的 JSON 文件。使用 `--report-dir`，临时测试仓库清理后仍可查看每次试跑的报告。传入**尚不存在的目录的绝对路径**，由基准程序创建目录。每次对比都要换新路径。

- Check `ok` and `completed` first. Both runs should pass. Each should report two workspaces, four sessions and `shared_context_workers = 2`.
- 先看 `ok` 和 `completed`。两次都应通过，每次应有两个工作区、四个会话，两个开发会话均收到共享上下文。
- `peak_workers = 2` and positive `overlap_s` show concurrent worker turns. Check `phase_s` to see where time went. Compare only identical tasks under the same mode and conditions. `speedup_vs_1` divides the median successful elapsed time at limit 1 by that at the comparison limit. A value above 1 means less total time. No successful baseline or comparison leaves the ratio unknown.
- `peak_workers = 2` 且 `overlap_s` 大于 0 表示两个开发会话确有重叠。可用 `phase_s` 查看各阶段耗时。只比较同一模式和条件下的相同任务。`speedup_vs_1` 是并发上限为 1 的成功试跑总耗时中位数除以对照组相应的中位数，大于 1 表示总耗时缩短。任一组缺少成功样本时，加速比未知。

In one Windows run the workers overlapped for 1.96 s, yet elapsed time rose from 16.40 s to 22.70 s. Integration alone took 8.31 s in the second run. A single small trial checks the setup. For a comparison, choose a fresh report filename, use `--repeat 3` and keep the workload fixed. `--live` consumes real Codex quota and enables host capacity checks by default.

一次 Windows 试跑中，两个会话重叠了 1.96 秒，总耗时却从 16.40 秒增加到 22.70 秒，第二次仅集成就用了 8.31 秒。一次小规模试跑适合验证环境。比较效率时，请换一个新的报告文件名，保持工作量一致，使用 `--repeat 3`。添加 `--live` 会真实消耗 Codex 额度，并默认启用主机资源探测。

<a id="configure"></a>
## 3. Prepare your first GitHub repository · 接入第一个 GitHub 仓库

**Start with a trusted private test repository.** Use one coordinator per repository on a dedicated Windows account or VM. Local sandboxes can read host files. Keep secrets out of plans, goals, test arguments and candidate CI. Review the [trust boundaries](ADR-001.md) and run `python -B -m unittest discover -s tests` from the BatchRelay source root before live delivery.

**先用可信的私有测试仓库。** 使用专用 Windows 账号或虚拟机，每个仓库只运行一个调度器。本地沙箱可能读到主机文件。计划、任务描述、测试参数和候选代码的 CI 环境中均不要放密钥。请先阅读[信任边界](ADR-001.md)，再从 BatchRelay 源码根目录执行 `python -B -m unittest discover -s tests`。

| Check / 检查 | What to prepare / 准备内容 |
| --- | --- |
| Host / 主机 | Native `codex.exe` with a working login and Windows sandbox, Git HTTPS credentials available without prompts, and `curl.exe` on PATH. / 使用已登录且沙箱可用的原生 Codex，确保 Git 能免交互访问 HTTPS 仓库，系统可找到 curl。 |
| GitHub.com | Enable Issues, Actions and merge commits. Grant the Git credential helper's account access to the target repository with Contents, Issues and Pull requests read/write and Actions read. / 开启 Issues、Actions 和合并提交。Git 凭据助手使用的账号需有目标仓库的内容、议题、拉取请求读写权限及 Actions 读取权限。 |
| Merge / 合并 | The account must be able to merge under branch rules. Any required GitHub approvals still apply. Keep the feature branch through handover. / 账号须能按分支规则合并，所需 GitHub 审批仍然有效。交接完成前保留功能分支。 |
| CI / 持续集成 | Use a workflow such as `.github/workflows/ci.yml` that runs on `push` to `main` and on `pull_request`. Verify the latest main run and its jobs succeeded. / 确认工作流覆盖主线推送和拉取请求，并且当前主线运行和各项作业均已成功。 |

<a id="codex-cli"></a>
### Choose the Codex CLI · 选择 Codex CLI

By default, BatchRelay looks for `codex.exe` on Windows and `codex` elsewhere. If you have multiple installations, set `BATCHRELAY_CODEX` in the coordinator shell to the absolute path of a trusted native executable outside your checkouts. This example uses the Windows standalone installer's user directory.

Windows 默认查找 `codex.exe`，其他系统查找 `codex`。安装多个版本时，在调度器所在的终端中设置 `BATCHRELAY_CODEX`，指向项目副本之外、来源可信的原生程序绝对路径。下例采用 Windows 独立安装程序的用户目录。

```powershell
$env:BATCHRELAY_CODEX = Join-Path $env:LOCALAPPDATA 'Programs\OpenAI\Codex\bin\codex.exe'
& $env:BATCHRELAY_CODEX --version
& $env:BATCHRELAY_CODEX login status
```

Each invocation resolves the path once. A broken pin or a `.cmd` or `.bat` wrapper stops execution. To return to automatic lookup, use `Remove-Item Env:BATCHRELAY_CODEX`. A launcher pointing to an updated installation can change between invocations. For a fixed release, use the versioned binary and check `codex_version` again after upgrades.

每次启动时解析一次路径。路径失效或指向 `.cmd`、`.bat` 包装脚本时，调度器会停止。执行 `Remove-Item Env:BATCHRELAY_CODEX` 可恢复自动查找。安装程序的入口可能在两次运行之间切换版本。需要锁定版本时，请指定版本目录内的程序，升级后重新核对 `codex_version`。

`doctor` checks the installed version, feature flags, `exec` and `exec resume` argument parsing and login without sending a prompt. It also verifies that the sandbox can write to its temporary directory and cannot create a file in the checkout. Before its first development batch, `run` or `recover` repeats the local CLI checks. A delivery-only recovery skips the login probe. After a CLI upgrade, use the optional [live trial](#trial) to exercise actual model turns. This consumes quota.

`doctor` 检查版本、功能开关、`exec` 和 `exec resume` 参数解析及登录状态，不发送提示词。它还验证沙箱可以写入临时目录，且无法在项目副本中新建文件。`run` 和 `recover` 会在首次进入开发阶段前重新检查本地 CLI。仅恢复交付时跳过登录探测。升级后可选用[真实试跑](#trial)验证模型调用，这会消耗额度。

### Pin a reviewed revision · 固定已核对的版本

For a **new** repository using `main` and an unused batch number 1, enter `owner/repo` when prompted. This reads the remote branch and writes a persistent local copy of the example. Check the 40-character `revision` against the commit you reviewed. Use the source root for every command.

以下命令适用于主分支为 `main`、尚未使用批次号 1 的新项目。按提示输入 `owner/repo`。命令会读取远端分支，并在本机持久保存一份示例计划。请对照已审核的提交核实 40 位 `revision`。所有命令仍在 BatchRelay 源码根目录执行。

```powershell
$slug = Read-Host "GitHub owner/repo"
$plan = Join-Path $env:LOCALAPPDATA "BatchRelay-plan-1.json"
if (Test-Path -LiteralPath $plan) { throw "Pick a new plan filename" }
$remote = @(git ls-remote --exit-code --refs "https://github.com/$slug.git" refs/heads/main)
if ($LASTEXITCODE -ne 0 -or $remote.Count -ne 1) { throw "Cannot resolve main" }
$p = Get-Content -Raw -LiteralPath .\examples\parallel.json | ConvertFrom-Json
$p.repo = $slug
$p.revision = ($remote[0] -split "\s+")[0]
$p | ConvertTo-Json -Depth 16 | Set-Content -LiteralPath $plan -Encoding UTF8
Get-Content -Raw -LiteralPath $plan
```

**Edit `$plan` before proceeding.** Keep the sample goals only if you actually want those Python files. The batch goal appears in the GitHub issue. Once a run claims a batch, preserve the exact plan bytes, including whitespace.

**继续前请编辑 `$plan`。** 只有确实想在目标仓库创建这些 Python 文件时才保留示例任务。批次目标将写入 GitHub 议题。批次一旦被领取，请保持计划文件的每个字节不变，包括空白字符。

| Field / 字段 | How to adapt it / 如何调整 |
| --- | --- |
| `tasks`, `first` | List 1–8 ordered batches. `first` is the first batch number. Omit `modules` for a single writer. / 按顺序列出 1 至 8 批任务，`first` 是起始编号。单人开发可省略 `modules`。 |
| `allowed` | Use paths relative to the target root. `src/` grants a subtree. Each module's paths must fit within its batch scope. / 使用相对目标仓库根目录的路径。`src/` 授权整个子目录。模块可写范围必须包含在批次授权中。 |
| `modules` | Give each module a unique lowercase ID, goal and paths. Use `depends_on` for prerequisites and `interfaces` for exclusive resources. Shared paths or interfaces serialize writers. / 每项指定唯一小写编号、目标和路径。用 `depends_on` 写明前置模块，用 `interfaces` 标记独占资源。路径或接口重叠会让相关模块依次执行。 |
| `context` | Put project conventions at the top level and acceptance details on the task. Each worker receives the shared version and filtered summaries of completed prerequisites. Review uses the actual diff and test evidence. / 项目级填写通用约定，任务级填写验收细节。不同会话可读取同一版本及前置模块经过滤的摘要。独立审核以真实差异和测试证据为依据。 |
| `tests`, `workflows` | Use argument arrays. Module tests run in their clone and again on the integrated candidate. List workflow **filenames** such as `ci.yml`. / 测试按参数数组填写。模块测试会在独立克隆和集成版本各执行一次。工作流填文件名，如 `ci.yml`。 |
| `pool` | Set `max_agents` from 1 to 8 for the run. Check each `min_turns` against its budget. CPU, memory, weights and dependencies affect actual parallelism. Set `dynamic` to integer 1 to overlap eligible waves within a batch. / 每次运行共用 1 至 8 个名额，逐批核对最低调用次数和预算。实际并发还受 CPU、内存、权重与依赖影响。将 `dynamic` 设为整数 1 可在批内跨波次派工。 |
| `pipeline` | Optional for [modular batches](V0.6.md#policy). Name future roots in `early`, restrict `lookahead` and declare cross-batch prerequisites in `depends_on`. Omit it for sequential batches. / [多批模块化计划](V0.6.md#policy)可选。用 `early` 指定后续批次的根模块，用 `lookahead` 限制提前批数，用 `depends_on` 声明跨批依赖。省略时逐批执行。 |
| `test_policy` | Combine [read-only checks](V0.5.md#sandbox) with explicitly reviewed parallel groups. Indexing starts at 1 and must work for every batch. / 对已审核的并行组标记[只读检查](V0.5.md#sandbox)。编号从 1 开始，须适用于每一批。 |
| `ci_checks` | Add [required local checks during PR CI](V0.5.md#ci) as argument arrays. Keep the full candidate suite. / 以参数数组添加[等待 PR 验证期间的必需本地检查](V0.5.md#ci)，保留完整候选测试集。 |
| `recovery_policy` | Allow [bounded recovery](V0.5.md#resume) before you start. Keep the operator's plan unchanged after a claim. / 启动前设置[有次数上限的恢复策略](V0.5.md#resume)。领取任务后保持计划原文不变。 |

<a id="operate"></a>
## 4. Verify and run · 预检与交付

Review the schedule again. For a pipeline preview use the same `--through` bound as the planned run. Check each batch's `early_pool` against the authorized work. `doctor` contacts GitHub, checks the pinned base, blockers and CI, makes a temporary clone and probes the Codex sandbox. Expect `intake: verified`, `sandbox_probe: passed` and `launched: false`. Write permissions and future CI still need verification in a controlled run.

再次核对分工。流水线预览请使用与实际运行相同的 `--through` 上限，逐批核对 `early_pool` 是否在授权范围内。`doctor` 会访问 GitHub，检查固定基线、阻塞项与 CI，临时克隆仓库并探测 Codex 沙箱。预期看到 `intake: verified`、`sandbox_probe: passed` 和 `launched: false`。写权限与后续 CI 还需通过受控试跑验证。

```powershell
python -B -m batchrelay plan "$plan" --explain --through 1
if ($LASTEXITCODE -ne 0) { throw "Invalid plan" }
python -B -m batchrelay doctor "$plan"
```

**Live delivery starts here.** After a successful preflight and review of the scope, the next command authorizes batch 1, consumes Codex quota and can create an issue, push a branch, open a PR, merge it and post handover comments. Keep the foreground process running. `--through` is the inclusive final batch number.

**从这里开始真实交付。** 确认预检成功且范围无误后，下一条命令将授权第 1 批，消耗 Codex 额度，并可能创建议题、推送分支、提交 PR、合并及发布交接记录。请保持前台进程运行。`--through` 指允许执行到的最后一个批次编号，包含该批。

```powershell
python -B -m batchrelay run "$plan" --through 1
```

In a second PowerShell window at the source root, reuse the same plan path. / 在源码根目录另开 PowerShell 窗口，使用同一份计划查看进度。

```powershell
$plan = Join-Path $env:LOCALAPPDATA "BatchRelay-plan-1.json"
python -B -m batchrelay status "$plan"
```

Follow `wave`, `peak_workers` and `turns`. Dynamic dispatch can overlap logical waves. Use the timeline to see actual overlap. `pr_open` means merge checks are pending. `merged` still requires post-merge verification and handover. Look for `phase = complete` and match `merged` to the GitHub merge commit. The issue and PR contain the handover and CI links.

关注 `wave`、`peak_workers` 和 `turns`。动态派工时，依赖图中的轮次可能交错，实际重叠时间以时间线为准。`pr_open` 表示还在等待合并检查，`merged` 之后仍需验证主线并交接。看到 `phase = complete` 后，将 `merged` 与 GitHub 合并提交核对。议题和 PR 中可查看交接记录及 CI 链接。

<a id="metrics"></a>
### Inspect a recorded batch · 查看已有批次的指标

BatchRelay records measurements locally. After the first delivery attempt, use the same external plan. The following commands read local data without GitHub access, a Codex CLI or a login. They neither start work nor change scheduling policy.

BatchRelay 在本地记录指标。首次尝试交付后，使用同一份外部计划查询。以下命令读取本地数据，无需访问 GitHub、安装 Codex CLI 或登录，也不会启动任务或自动调整调度策略。

```powershell
python -B -m batchrelay metrics "$plan" --batch 1
python -B -m batchrelay history "$plan" --limit 10
$repo = (Get-Content -Raw -LiteralPath $plan | ConvertFrom-Json).repo.ToLowerInvariant()
$metrics = Join-Path $env:LOCALAPPDATA "BatchRelay\runs\$repo\metrics"
Get-ChildItem -LiteralPath $metrics -Recurse -Filter *.html
```

Open `batch-001/report.html` for the timeline or `history.html` to compare batches. Check `status` for delivery and `coverage` for the evidence available. For older runs, `python -B -m batchrelay history "$plan" --limit 10 --rebuild` rebuilds the local history from preserved journals and available events from v0.3 onward. A `legacy` record cannot show actual worker overlap. See [metrics and data handling](METRICS.md).

打开 `batch-001/report.html` 查看时间线，或打开 `history.html` 对比各批。用 `status` 核对交付结果，用 `coverage` 判断数据完整性。已有旧批次时，运行 `python -B -m batchrelay history "$plan" --limit 10 --rebuild` 可从保留的日志和已有的 v0.3 及后续版本事件重建本地历史。标记为 `legacy` 的旧记录无法还原开发会话的实际重叠时长。详见[指标与数据管理](METRICS.md)。

<a id="recovery"></a>
## 5. Stop and recover · 停止与恢复

[Pipeline recovery](V0.6.md#recovery) keeps calls and time spent on early work against its destination batch. Only the current process can reuse unconsumed drafts. Preserve early journals and allow enough budget to redo work after a restart.

[跨批次恢复](V0.6.md#recovery)会把提前开发消耗的调用和时间保留在模块所属批次。尚未采用的草稿仅限当前进程复用。保留提前开发日志，并为重启后可能的重做预留预算。

To request a stop, run `python -B -m batchrelay stop "$plan"` in the second window. The stop flag persists. Workers stop at checkpoints. An in-flight GitHub request can finish. After the coordinator exits, use `status` to inspect the phase, then `python -B -m batchrelay clear-stop "$plan"` when ready. Clearing the flag starts no work.

需要停止时，在第二个窗口运行 `python -B -m batchrelay stop "$plan"`。停止标记会保留，执行中的任务会在检查点停止，已发出的 GitHub 请求仍可能完成。等待调度器退出，运行 `status` 核对阶段。准备好后再运行 `python -B -m batchrelay clear-stop "$plan"`。清除标记不会自动开工。

| Symptom / 现象 | Next check / 处理方法 |
| --- | --- |
| Plan rejected / 计划被拒 | Move the copy outside every Git checkout. Check nested paths, dependencies, duplicate IDs and the call budget. / 将副本放在所有 Git 工作区之外，检查路径范围、依赖关系、重复编号与调用预算。 |
| `doctor` stops / 预检失败 | Verify native CLI login, sandbox, noninteractive Git access, exact SHA, workflow filenames and job results. Resolve unknown PRs, open BatchRelay issues or blocking labels. / 检查原生 CLI 登录、沙箱、免交互 Git 凭据、提交版本、工作流文件名和作业结果。核实未识别的 PR、尚未关闭的批次议题或阻塞标签。 |
| Changed base / 基线变化 | The [one-time exception](V0.4.md) requires prior authorization and applies only at the approved, pre-push checkpoint. Otherwise inspect the journal and GitHub before planning a new batch. / [一次性例外](V0.4.md)须事先授权，仅在审核通过、尚未推送的检查点适用。其他情况需先核查日志和 GitHub 状态，再安排新批次。 |
| `claimed`, `verified` | Check the original deadline and pinned base before retrying intake. / 重试接单前，核对原截止时间和固定基线。 |
| Interrupted writer / 写入会话中断 | Preserve its checkout and journal. [Restart rules](V0.5.md#resume) restrict when the coordinator may launch fresh work. / 保留工作副本与日志。调度器仅在符合[重启条件](V0.5.md#resume)时重新派工。 |
| Failed or interrupted checks / 测试失败或中断 | Inspect the command, candidate SHA and temporary storage. Recovery of a clean unpublished candidate still requires all checks and independent review. / 核对命令、候选提交与临时目录。恢复未发布且工作区干净的候选提交后，仍须完整测试与独立审核。 |
| PR, merge or handover interrupted / PR、合并或交接中断 | Preserve the branch and inspect the PR, actual merge and Actions. [Recovery](V0.5.md#resume) checks existing evidence. It never resends an uncertain merge request. / 保留分支，检查 PR、实际合并及 Actions。[恢复流程](V0.5.md#resume)核对已有证据，合并结果不明时不会重发合并请求。 |
| Expired deadline or unverifiable state / 已超时或状态无法核实 | Inspect the private journal and GitHub. Resolve outstanding work before authorizing a new number and baseline. Never delete a claim to trigger a retry. / 核对私有日志和 GitHub 状态。处理已有工作后再授权新编号与新基线。不要删除领取记录来触发重试。 |

Use the unchanged plan and original bound for manual recovery. Recovery can perform real writes. Protect the private journal and clones under `%LOCALAPPDATA%\BatchRelay\runs\<owner>\<repo>\<batch>`. The [v0.5 recovery guide](V0.5.md#resume) covers automatic attempts and mandatory stops.

手动恢复时沿用原计划与原批次上限。恢复可能产生真实写入，请保护 `%LOCALAPPDATA%\BatchRelay\runs\<owner>\<repo>\<batch>` 下的私有日志和克隆。[v0.5 恢复指南](V0.5.md#resume)列出自动恢复和必须停止的条件。

```powershell
python -B -m batchrelay recover "$plan" --through 1
```
