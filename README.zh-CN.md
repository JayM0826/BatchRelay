# ![BatchRelay · 按计划分给最多 8 个开发会话，统一审核和合并](docs/relay.svg)

[English](README.md) · [操作指南](docs/GUIDE.md) · [指标与报告](docs/METRICS.md) · [示例计划](examples/) · [设计与基准测试](docs/ADR-002.md)

**最多 8 个 Codex Agent 并行开发，每批交付一个经过独立审核的拉取请求。**

BatchRelay 是面向可信 GitHub 项目维护者的 Windows 命令行工具。你指定各模块可以修改的文件、彼此的依赖关系和必须通过的测试。调度器统一负责 Git 操作、测试、独立 AI 审核、GitHub 检查、合并与交接。

如果一项改动可以拆成几个独立开发、分别测试的模块，就适合并行。在 `tasks[].modules` 中用 `depends_on` 声明前置模块，用 `interfaces` 声明独占接口。改动高度耦合时，可以直接使用[单写入者计划](examples/python.json)。

**v0.5 新功能** · [升级与示例](docs/V0.5.md) · [对比 v0.4 与 v0.5](benchmarks/V05.md)

- **恢复中断的批次。** 在计划中限定重试次数。调度器核对日志、Git 和 GitHub 后继续。写入结果不确定时，须先验证已有证据。
- **隔离 Windows 测试。** 在 Windows 上，需要写入临时目录的测试逐个执行。已核实只读的检查可以单独声明并行运行。
- **应对 GitHub 短时故障。** 部分读取失败后，调度器会短暂等待再重试。传输层不会自动重发写入请求。
- **复用 Rust 编译产物。** 可选的本地 Cargo 缓存工具只用于已核验的可信提交，分别统计复用和重新编译的产物。
- **利用空闲名额。** 前置模块通过检查后，后续模块就可以开工，无须等候无关任务。等待 PR 的 CI 期间可以运行额外的本地检查，下一批仍须等待本批交付。

[v0.4 交付策略](docs/V0.4.md)中的共享约定、提前测试、紧凑交接和基线核对仍可使用。现有计划可以逐项启用 v0.5 的新选项。升级前请先查看[默认行为的变化](docs/V0.5.md#upgrade)。

## 离线预览第一批工作

在 BatchRelay 源码目录打开 PowerShell，使用 Python 3.11 或更高版本。预览只依赖标准库，无需 GitHub 凭据或 Codex 登录，也不会调用模型。

计划文件必须放在**所有 Git 工作区之外**。以下命令会把[并行示例](examples/parallel.json)复制到临时目录中的新文件。如果 `$env:TEMP` 位于 Git 工作区内，请换一个目录。

```powershell
$preview = Join-Path $env:TEMP "batchrelay-$([guid]::NewGuid()).json"
Copy-Item -LiteralPath .\examples\parallel.json -Destination $preview
python -B -m batchrelay plan $preview --explain
```

成功后，输出中会出现 `"launched": false`、`"waves": [["titles", "labels"], ["display"]]` 和 `"min_turns": 5`。在 `insights` 中查看分轮依据。

```text
titles  ─┐
         ├─▶ display ─▶ 集成测试 ─▶ 只读审核 ─▶ PR 与 CI
labels  ─┘
```

第一轮，`titles` 规范化空白字符，`labels` 负责标签格式。两者都通过检查并完成集成后，第二轮的 `display` 再组合这两个函数。即使并发上限设为 8，这个例子最多也只有两个模块可以同时开发。真实执行至少调用 Codex 五次，分别用于接单确认、三个模块开发和独立审核。

## 一批改动如何交付

1. **确认任务与起点。** 新会话只读确认任务和起始提交。每份计划可依次授权 1 至 8 批工作，每批最多 32 个模块。
2. **分开开发。** 每个模块都有新会话、独立的本地 Git 克隆和可写路径清单。写入路径或声明的独占接口重叠时，相关模块依次执行。某一模块失败，其他正在执行的模块在下一个检查点停止。
3. **跨会话共享上下文。** 各模块读取项目说明、批次约束和已完成前置模块的交接摘要。上下文保存在工作区之外，每个版本由 SHA-256 标识。多个会话可以复用同一版本，无需复制聊天记录或会话编号。上下文不能扩大写入权限。
4. **审核集成结果。** 调度器按计划检查 Git 改动，重新运行包含所有模块测试的完整测试集。独立只读审核会话检查该提交的实际差异和测试结果。若已授权自动返修，新会话负责修改，重新测试后仍须由原审核会话批准新提交。
5. **核验合并结果。** 调度器推送获批版本，创建一个 PR，检查 GitHub Actions 和预合并结果。合并后再核验父提交、文件树和目标分支 CI，下一授权批次从这个合并提交开始。中间提交和被驳回的提交保留在本机。

| 计划配置项 | 默认值 | 控制范围 |
| --- | ---: | --- |
| `pool.max_agents` | 4 | 同时开发的模块数上限为 1 至 8。依赖、模块权重、CPU 和可用内存都会影响实际并发。 |
| `pool.dynamic` | 0 | 设为 1 时可在符合条件的轮次间[动态派发已就绪的模块](docs/V0.5.md#schedule)。 |
| `pool.max_turns` | 64 | 每批允许调用 Codex 1 至 256 次，包含接单、审核和返修。 |
| `pool.max_revisions` | 0 | 有效驳回后允许自动返修 0 至 3 次。示例允许一次。 |

主机资源探测用于决定何时派工，无法强制限制内存或估算账户费用。详见[调度与资源限制](docs/ADR-002.md)。

## 查看批次时间线

如果项目已有第 1 批的记录，使用该项目的外部计划查询。以下命令只依赖 Python，不启动开发会话，也不访问网络。

```powershell
$plan = 'C:\RelayPlans\project.json'
python -B -m batchrelay metrics "$plan" --batch 1
python -B -m batchrelay history "$plan" --limit 10
```

先看 `coverage`。旧日志标记为 `legacy`，无法还原会话重叠时长。数据完整时，可对照 `concurrency.overlap_s`、总耗时 `elapsed_s` 及测试、审核、CI 的耗时。[指标指南](docs/METRICS.md)介绍如何查看时间线、重建历史记录，以及在不同并发上限下对比同一项任务。请妥善保管本地报告。

## 八路并行实测

[PR #12 的实测记录](https://github.com/JayM0826/BatchRelay/pull/12)使用真实 Codex 会话，在临时 Git 仓库中开发相同的八个独立 Python 模块。最终三次试跑均通过集成测试和独立审核。

| 试跑 | 并发峰值 | 模块开发用时 | 本地总耗时 |
| --- | ---: | ---: | ---: |
| 串行 | 1 | 251.4 秒 | 313.4 秒 |
| 并行 | 8 | 41.5 秒 | 106.1 秒 |
| 并行复测 | 8 | 52.0 秒 | 100.0 秒 |

PR #12 记录的逐次对比结果为 **2.95 至 3.13 倍**，含本地集成、测试和审核时间。远端服务使用模拟环境，未计入 GitHub CI 和发布耗时。串行试跑期间本机还在执行其他回归测试。早期试跑曾停在 Git 检查，最终测试样例统一使用 LF 换行。样本有限，无法据此推算其他仓库的提速幅度。

[v0.4 的对照实验](docs/V0.4-EVALUATION.md)采用了不同的任务依赖和测试策略。新基准只在任务、基线、测试与审核条件相同的情况下，用成功试跑的总耗时中位数计算加速比，同时列出失败次数。脚本试跑用于验证调度流程，真实 Codex 试跑会消耗额度。

## 接入可信仓库

建议先在可控的私有仓库中试跑。启用写入前，请阅读[操作指南](docs/GUIDE.md)和[信任边界](docs/ADR-001.md)。

- **主机。** 每个仓库只运行一个调度器。使用独立 Windows 账号或隔离虚拟机，准备 Python 3.11 及以上、Git、系统 curl，以及已在本机登录且 Windows 沙箱可用的原生 Codex CLI。调度器、凭据和日志应放在候选代码目录外。沙箱仍可能读取主机文件，请审查依赖与工作流，避免候选代码接触高权限凭据。
- **GitHub.com。** 开启 Issues、Actions 和合并提交。为 Git 配置仅授权目标仓库的非交互凭据，授予代码、议题和拉取请求读写权限，以及 Actions 读取权限。执行账号须有合并权限。AI 审核记录不能替代分支规则要求的独立 GitHub 批准。
- **计划。** 在工作区外的固定位置保存正式 JSON 计划，替换示例占位值。明确仓库、分支、完整的 40 位起始提交 SHA、批次号、目标、可写路径、测试参数、工作流文件名和截止时间。目录授权以 `/` 结尾。目标会写入 GitHub 议题，计划和报告中都不要放入秘密信息。

如果安装了多个 CLI，可用 `BATCHRELAY_CODEX` [指定可信的可执行文件](docs/GUIDE.md#codex-cli)。以下示例假设正式计划从第 1 批开始。先预览调度结果，再联网预检。

```powershell
$plan = 'C:\RelayPlans\project.json'
python -B -m batchrelay plan $plan
python -B -m batchrelay doctor $plan
```

请核对 `doctor` 输出的 `codex_version`。`doctor` 会检查登录和 CLI 参数，到 GitHub 核对目标分支、在途工作和 CI，再验证克隆、临时目录可写及项目副本拒绝写入。预检不会分派开发任务，无法确认 GitHub 写权限或后续 CI 结果。

**下一条命令授权交付到第 1 批结束。** 它会消耗 Codex 额度，可能创建议题、推送分支、发起 PR 并合并。运行期间请保持前台进程和机器在线。程序不会安装常驻服务或定时任务。

```powershell
python -B -m batchrelay run $plan --through 1
```

## 监控与恢复

- `python -B -m batchrelay status $plan` 显示阶段、提交和已记录的并发峰值。像保护源代码一样保护 `%LOCALAPPDATA%\BatchRelay\runs\<owner>\<repo>\<batch>` 中的日志、会话编号、报告和克隆，切勿提交。
- `stop PLAN` 写入持久停止标志。子进程在下次检查时停止，已发出的 GitHub 请求仍可能完成。`clear-stop PLAN` 仅在空闲时清除标志。
- 根据[恢复指南](docs/V0.5.md#resume)选择 `recover PLAN --through N` 或有次数上限的自动恢复。交接完成前，保留计划原文、私有日志、克隆和源分支。恢复候选版本时仍须通过全套测试和独立审核。
- 已完成的批次会被跳过。计划变化、超时、越界修改或无法确认远端写入结果时，调度器会停止。先核查记录，再决定是否授权新批次号和起始提交。

运行 `python -B -m unittest discover -s tests` 可执行离线测试。可选的 PAOS 适配器还会执行本地模拟限制、摘要生成器指纹核验、双语交接检查、六组基础测试和按路径选择的 QEMU 与 Micro 工作流。生成器发生变化时需重新审核。
