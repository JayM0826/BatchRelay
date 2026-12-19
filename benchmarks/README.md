# BatchRelay benchmarks / 基准测试

[v0.6 cross-batch measurements / 跨批实测](V06.md) · [v0.5 resilience and cache / 故障恢复和缓存](V05.md)

[Operator guide / 操作指南](../docs/GUIDE.md#trial) · [Delivery policies / 交付策略](../docs/V0.4.md) · [Metrics / 指标](../docs/METRICS.md)

Run from the trusted BatchRelay source root with PowerShell, Python 3.11+ and Git. Both experiments use disposable local Git repositories, real integration and Python tests. GitHub publication and remote CI are simulated. Keep output paths outside checkouts and protect exported reports.

在可信的 BatchRelay 源码根目录中用 PowerShell、Python 3.11 及以上版本和 Git 运行。两项实验都在临时本地 Git 仓库中实际执行集成和 Python 测试，模拟 GitHub 发布与远端 CI。输出放在工作区外，妥善保护导出报告。

| Question / 问题 | Experiment / 实验 |
| --- | --- |
| Does increasing the worker limit help on this workload? / 增加并发上限对同一任务有帮助吗？ | [trial](#trial) varies the pool size on one version. / 固定版本，改变并发上限。 |
| How do the v0.4 policies compare with v0.3? / v0.4 的策略组合与 v0.3 相比表现如何？ | [compare](#compare) keeps the worker limit fixed and alternates versions. / 固定并发上限，交替运行两个版本。 |

<a id="trial"></a>
## Vary the worker limit / 调整并发上限

The default [trial](trial.py) uses scripted workers and reviews. The delay simulates work in seconds per worker. The example runs the same two modules three times at each limit. It creates the output file and the report directory. Supply a **new absolute directory** to `--report-dir`.

[trial](trial.py) 默认使用脚本模拟开发与审核。延迟参数以秒为单位模拟每个模块的开发耗时。下例对同样两个模块在每档并发上限各试跑三次。程序创建输出文件和报告目录。`--report-dir` 必须指向**尚不存在的绝对目录**。

```powershell
$base = Join-Path ([IO.Path]::GetTempPath()) ("relay-trial-" + [guid]::NewGuid().ToString("N"))
python -B -m benchmarks.trial --agents 1,2 --modules 2 --repeat 3 --delay 2 --output "$base.json" --report-dir "$base"
if ($LASTEXITCODE -ne 0) { throw "Inspect the failed trial or export" }
$trial = Get-Content -Raw -LiteralPath "$base.json" | ConvertFrom-Json
$trial.runs | Format-Table sample,agents,ok,peak_workers,overlap_s,elapsed_s,report_saved
$trial.summary | ConvertTo-Json -Depth 5
```

Use distinct limits from 1 through the number of modules, up to 8. Include limit 1 for `speedup_vs_1`. Compare median successful elapsed times for the same task, base, mode and test and review conditions. Report attempted and completed counts. A missing successful baseline or comparison leaves the ratio unknown. `parallel_efficiency` divides the unrounded speedup by the configured limit.

并发档位互不重复，从 1 到模块总数，最高 8。需要 `speedup_vs_1` 时包含单路基线。只在任务、基线、模式、测试和审核条件相同的情况下比较成功试跑总耗时中位数，同时列出尝试数和完成数。任一组缺少成功样本则比值未知。`parallel_efficiency` 为未取整的加速比除以并发上限。

**Real Codex calls are optional for `trial` only.** Adding `--live` consumes quota and enables host admission checks by default. First verify the [native CLI and sandbox](../docs/GUIDE.md#codex-cli). Keep live and scripted results separate. Scripted delays and prompt sizes cannot predict model latency, fees or account usage.

**只有 `trial` 提供可选的真实 Codex 调用。** 添加 `--live` 会消耗额度，并默认启用主机资源检查。请先核实[原生 CLI 和沙箱](../docs/GUIDE.md#codex-cli)。真实试跑与脚本试跑分开统计。不能根据脚本延迟和提示长度推断模型延迟、费用或账户用量。

<a id="compare"></a>
## Compare v0.3 and v0.4 with live sessions / 用真实会话对比两个版本

Use an authenticated native Codex CLI and a clean export of [v0.3.0](https://github.com/JayM0826/BatchRelay/commit/5680af2b668e57d514252a2afcadc70c8e9e2d90). The following command spends up to 20 real calls on two local batches. Four developers and four test authors use the same original acceptance suite. Each side gets a fresh intake, private checkouts, sandboxed tests and an independent read-only review. Remote checks are simulated and nothing is published.

使用已登录的原生 Codex CLI 和干净的 [v0.3.0 源码](https://github.com/JayM0826/BatchRelay/commit/5680af2b668e57d514252a2afcadc70c8e9e2d90)。以下命令会消耗最多 20 次真实调用。两批各有四个实现模块、四个测试模块，沿用相同的原始验收套件。每批独立接单，使用隔离工作区、沙箱测试和独立只读审核。模拟远端检查，不发布任何内容。

```powershell
$baseline = 'C:\RelaySources\BatchRelay-v0.3.0'
$out = Join-Path $env:TEMP ("relay-live-" + [guid]::NewGuid() + ".json")
python -B -m benchmarks.compare_live --live --baseline "$baseline" --agents 8 --output "$out"
```

This is a single baseline-first pair. The v0.4 arm uses the same policy changes as the scripted comparison below with host admission limits enabled. Generated source can differ. Only compare accepted runs with matching base and CLI version. Model variability, provider caching and machine load can dominate a single trial. Use the scripted experiment for repeatable output equivalence and deliberate faults.

该命令先跑旧版再跑新版，各一次。v0.4 使用下方脚本实验的优化策略，同时保留主机资源保护。生成的源码可能不同，仅对照同一基线、同一 CLI 版本且均通过验收的运行。模型波动、服务端缓存与机器负载都会影响单次结果。需要逐字节核对产物或注入故障时，请使用下方脚本实验。

## Compare v0.3 and v0.4 / 对比 v0.3 和 v0.4

[compare](compare.py) is scripted and local. Provide a **trusted, separate** v0.3.0 source root, either an existing checkout or an unpacked source archive. The runner checks the Python sources in `batchrelay/` against commit `5680af2b668e57d514252a2afcadc70c8e9e2d90`. Replace the example path below. Use a fresh filename for every run.

[compare](compare.py) 只执行本地脚本试跑。需提供**单独且可信**的 v0.3.0 源码根目录，可使用现有工作区或解压的源码包。程序核验 `batchrelay/` 的 Python 源文件是否与提交 `5680af2b668e57d514252a2afcadc70c8e9e2d90` 一致。替换下方示例路径，每次运行都使用新文件名。

```powershell
$baseline = 'C:\RelaySources\BatchRelay-v0.3.0'
$out = Join-Path ([IO.Path]::GetTempPath()) ("relay-compare-" + [guid]::NewGuid().ToString("N") + ".json")
python -B -m benchmarks.compare --baseline "$baseline" --agents 8 --delay 1 --repeat 2 --scenario both --output "$out"
if ($LASTEXITCODE -ne 0) { throw "Inspect the comparison" }
Get-Content -Raw -LiteralPath "$out" | ConvertFrom-Json | ConvertTo-Json -Depth 12
```

The fixture fixes four implementation modules, four test authors and four test groups. The baseline schedules implementation and tests in two waves. v0.4 uses frozen contracts, prioritizes tests, enables compact context and checks group 4 early. The successful candidate still runs all four groups with parallel execution allowed. Multiple policies change together. This experiment cannot isolate the effect of one setting.

样例固定四个实现模块、四个测试编写模块和四组测试。基线将实现与测试分两轮安排。v0.4 采用固定约定、测试优先、紧凑上下文，提前检查第 4 组。成功路径的候选版本仍会运行全部四组测试，允许并行。实验同时改变多项策略，无法单独归因于某项配置。

- `--agents` sets one shared limit from 1 to 8, default 8. `--delay` sets 0–60 seconds per scripted worker, default 1. `--repeat` requests 1–20 pairs per scenario, default 2. Version order alternates across pairs to reduce order effects.
- `--scenario success` is the default. Compare total local delivery time on identical successful work and examine overlap, peak concurrency and prompt bytes. For a speedup, divide the successful v0.3 median by the corresponding successful v0.4 median and report failures beside it. Verify matching outputs and the same final tests first. The candidate runs group 4 twice, so `tests_passed` counts five group executions against four on the baseline.
- `--scenario fault` intentionally fails an assertion in group 4. Measure time to detection. A correctly blocked candidate counts as a detected failure and cannot count as a successful delivery. `--scenario both` runs the two scenarios separately.

- `--agents` 固定双方并发上限为 1 至 8，默认 8。`--delay` 指定每个脚本开发会话延迟 0 至 60 秒，默认 1。`--repeat` 为每个场景的对比轮数，可选 1 至 20，默认 2。每轮交换两个版本的运行顺序，减少先后顺序的影响。
- `--scenario success` 为默认场景。对相同任务比较成功交付的本地总耗时，并查看重叠时长、并发峰值和提示字节数。先确认产出和最终测试一致。候选组重复执行第 4 组，因此 `tests_passed` 计五次，基线组计四次。计算加速比时，用 v0.3 成功样本中位数除以对应的 v0.4 成功样本中位数，同时报告失败次数。
- `--scenario fault` 让第 4 组的断言按预期失败，测量发现故障所需的时间。正确阻止候选版本只算发现故障，不能计作成功交付。`--scenario both` 分别运行这两个场景。

The comparison requires `summary.<scenario>.comparable = true`. Every pair must be valid and use the same base and output digest within that scenario. Any unexpected failure invalidates the comparison. `speedup` divides baseline by candidate medians for the scenario's `primary` measure, `elapsed_s` for success or `detection_s` for fault. The clock covers the local coordinator run including metrics. It excludes fixture setup and interpreter startup. Host admission probes are disabled.

每个场景须先检查 `summary.<scenario>.comparable = true`。所有配对样本均须有效，场景内的基线和产出摘要须一致。任何意外失败都会使该场景无法比较。`speedup` 是基线组与候选组在 `primary` 指标上的中位数之比。成功场景使用总耗时 `elapsed_s`，故障场景使用发现故障所需的 `detection_s`。计时覆盖本地调度器运行和指标记录，不含测试环境搭建与解释器启动。实验关闭主机资源探测。
