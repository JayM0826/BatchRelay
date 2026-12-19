# BatchRelay v0.3–v0.5 · Local engineering metrics / 本地研发指标

[Operator guide / 操作指南](GUIDE.md) · [v0.4 policies / v0.4 策略](V0.4.md) · [Benchmarks / 基准测试](../benchmarks/README.md) · [Scheduling / 调度规则](ADR-002.md) · [Security / 安全边界](ADR-001.md)

**Local reports measure delivery.** Use the timeline to see where a batch spent time and check quality alongside throughput. Reports do not tune worker limits, rewrite the plan, grant approval, start new work or publish results. The journal, verified revisions, review and CI still determine delivery.

**本地报告记录交付过程。** 通过时间线定位耗时，结合质量指标评估吞吐量。报告不会自动调整并发、改写计划、授予批准、启动任务或对外发布结果。判断交付状态仍须核对运行日志、受测版本、审核和 CI。

## Read local results / 查询本地结果

Run from the trusted source root with Python 3.11+ and a valid external plan for a repository with recorded runs. These commands work offline without a Codex CLI, credentials or a GitHub connection. The example assumes batch 1 exists. Replace the path and number with your own.

在可信源码根目录使用 Python 3.11 及以上版本，提供已有运行记录的项目对应的外部计划。查询不需要 Codex CLI、凭据或网络连接。示例假设已有第 1 批，请替换为自己的路径和批次号。

```powershell
$plan = 'C:\RelayPlans\project.json'
python -B -m batchrelay metrics "$plan" --batch 1
python -B -m batchrelay history "$plan" --limit 10
```

- `metrics PROFILE [--batch N]` computes a JSON summary from a local journal and its events. Omit `--batch` for the highest recorded batch number. Check `status`, `coverage` and `pool_limit` before reading the timing data.
- `metrics PROFILE [--batch N]` 用本地日志和事件计算单批 JSON 摘要。省略 `--batch` 时使用已记录的最大批次号。解读耗时前先核对交付状态、数据完整性和并发上限。
- `history PROFILE [--limit N] [--rebuild]` reads the local index. It returns the last N summaries in ascending batch order, up to 30 by default. A batch appears once per repository. Regenerating a report replaces that row.
- `history PROFILE [--limit N] [--rebuild]` 从本地索引获取最近 N 份摘要，按批次号升序返回，默认最多 30 份。每个仓库内批次号唯一，重新生成报告时更新原记录。

**Rebuild after an upgrade or a missing index.** When the coordinator is idle, run the following command. It writes derived local history using preserved journals and available events from v0.3 onward. The limit selects the rows displayed. Rebuilding leaves the source journals and event logs intact and cannot recover observations that were never collected.

**升级后或历史索引缺失时重建。** 在调度器空闲时执行下列命令。它读取保留的运行日志和已有的 v0.3 及后续版本事件，在本地重建历史。数量上限用于选择显示的记录。重建会保留原始运行日志和事件文件，无法补回当时没有采集的观测值。

```powershell
python -B -m batchrelay history "$plan" --rebuild --limit 30
```

### Locate the reports / 找到报告

The project folder is `home()/runs/<owner>/<repo>`, with the owner and repository in lowercase. On Windows, `home()` normally resolves to `%LOCALAPPDATA%\BatchRelay`. Without `LOCALAPPDATA`, the fallback is `~/.local/state/BatchRelay`. Open HTML files locally in a browser. They need no external web assets.

项目目录为 `home()/runs/<owner>/<repo>`，用户名和仓库名均转为小写。Windows 上的 `home()` 通常为 `%LOCALAPPDATA%\BatchRelay`，缺少 `LOCALAPPDATA` 时使用 `~/.local/state/BatchRelay`。浏览器可直接打开本地 HTML 文件，页面无需加载外部资源。

```text
<owner>/<repo>/
  1/state.json
  metrics/
    batch-001/
      events.jsonl
      metrics.json
      timeline.json
      report.html
    history.sqlite
    history.html
```

| File / 文件 | What to use it for / 用途 |
| --- | --- |
| `1/state.json` | Private coordinator journal for batch 1. Preserve it for claim and recovery checks. / 第 1 批私有运行日志。保留原文件，供核对领取状态和恢复使用。 |
| `events.jsonl` | Ordered timing and outcome events. A legacy batch can lack this file. / 按顺序记录计时和结果。旧批次可能没有此文件。 |
| `metrics.json`, `timeline.json` | Batch summary, matched spans, concurrency segments and scheduling observations. / 单批摘要、成对的起止区间、并发分段和调度观测。 |
| `report.html` | Inspect one batch, including overlap, test and review timing. / 查看单批时间线，定位并行开发、测试与审核耗时。 |
| `history.sqlite`, `history.html` | Local summary index and project trends. / 本地摘要索引与项目趋势。 |

## Check coverage first / 先看数据完整性

| Field / 字段 | Interpretation / 解读 |
| --- | --- |
| `status` | `complete`, `halted` or `incomplete` describes the run. Consult `status PROFILE` and the journal to investigate a stop. / 表示运行完成、停止或尚未完成。遇到停止时用 `status PROFILE` 与日志核实。 |
| `coverage = full` | The event record passed completeness checks. A failed batch can still have complete measurements. / 事件通过完整性检查。交付失败也可以有完整的观测记录。 |
| `coverage = partial` | Some evidence is missing or inconsistent, or recording is still in progress. The concurrency summary is withheld. / 数据缺失、不一致或仍在记录，暂不提供并发统计。 |
| `coverage = legacy` | Older journal without detailed event measurements. Worker intervals, overlap and utilization remain unknown. / 旧运行日志缺少详细事件，无法还原开发会话区间、重叠时长或利用率。 |

A missing value or `null` means unknown or undefined. Never replace it with zero in comparisons. A complete run can still lack token counts or host samples. If recording fails, consult the journal and delivery checks independently. Rebuild only from available local evidence.

字段缺失或值为 `null` 表示未知或无法计算。对比时不要填成零。已完成的批次也可能没有令牌用量或主机采样。若指标记录失败，单独核实运行日志和交付检查，再根据可用的本地证据重建。

## How time is counted / 计时口径

Read `elapsed_s` as batch elapsed time and `phase_s` as durations derived from journal transitions. The timeline shows event intervals. A worker turn can be nested inside a module, and a test inside a suite. Adding overlapping spans double-counts wall time.

`elapsed_s` 表示批次总耗时，`phase_s` 根据运行日志中的阶段切换计算各阶段时长。时间线展示事件区间。开发调用可位于模块区间内，单组测试也可位于整套测试区间内。相加这些重叠区间会重复计算耗时。

**Development concurrency** counts matched `worker` and single-writer `developer` turns, including failed turns with recorded start and end events. Times use half-open intervals. A turn ending exactly when another begins adds no overlap. Intake, integration, review and repair roles are separate. The scheduler can occupy a slot for cloning or tests while no development turn is running.

**开发并发**统计起止事件配对的模块开发调用 `worker` 和单写入者开发调用 `developer`，含有完整起止记录的失败调用。区间含起点、不含终点，前后两次调用首尾相接不产生重叠。接单、集成、审核和返修角色分别统计。克隆或测试可能仍占用调度槽位，此时开发调用可能已经结束。

| `concurrency` field / 字段 | Calculation / 计算方式 |
| --- | --- |
| `worker_window_s` | First development start to last finish, including gaps. / 从首次开发开始到最后一次开发结束，包含中间空档。 |
| `peak_workers`, `histogram_s` | Highest simultaneous count over a positive interval and seconds at each count, including zero. / 非零时长区间内的并发峰值，以及各并发数对应的秒数，含空档。 |
| `overlap_s`, `overlap_ratio` | Seconds with at least two active developers, counted once. Divide by the development window for the ratio. / 至少两个开发会话同时活跃的秒数，每段只算一次。再除以开发窗口时长得到重叠占比。 |
| `batch_overlap_ratio` | The same overlap divided by `elapsed_s`, including stages outside development. Both the batch and development window must have positive durations. / 重叠时长除以整批耗时 `elapsed_s`，分母包含开发窗口以外的阶段。批次和开发窗口时长均须大于零。 |
| `agent_s`, `worker_s`, `role_s` | Sum of development turn durations, breakdown by worker, and separate totals for all roles. / 开发调用时长总和、按开发者拆分的时长，以及按全部角色分别汇总的时长。 |
| `avg_workers`, `utilization` | `agent_s / worker_window_s`, then divide the average by `pool_limit` for utilization. An empty window has no defined ratio. / 总开发调用时长除以开发窗口时长得到平均并发数。再除以并发上限得到利用率。窗口时长为零时比例无定义。 |

### Explain a delay / 排查耗时

For a recorded module graph, `max_ready` is the largest scheduled wave before host limits. `scheduling.max_width` is the largest set of modules with no dependency path between them. With complete module timings, `scheduling.critical_path_s` sums the durations along the longest dependency chain. It excludes queue and integration delays outside the module spans. Compare it with the batch timeline to locate other work on the way to delivery.

有模块依赖图时，`max_ready` 表示应用主机限制前最大一轮的模块数。`scheduling.max_width` 表示彼此没有依赖路径的最大模块集合的大小。模块计时完整时，`scheduling.critical_path_s` 是耗时最长的依赖链上各模块时长之和，不含模块区间以外的排队和集成时间。将它与批次时间线对照，可找出交付过程中其他耗时环节。

1. Compare `scheduling.peak_slots` to `concurrency.peak_workers`. The former counts submitted module jobs. The latter measures overlapping developer turns. A wide pool can still have little overlap when dependencies serialize work. For module batches, `scheduling.peak_vs_wave_limit` divides the measured peak by the smaller of `pool_limit` and `max_ready`.
2. Inspect the timeline's per-module `queue_s` from ready to dispatch. `wait_s` counts wall time by observed scheduling constraint once, regardless of how many modules are waiting. Queue times can overlap. CPU peaks and minimum available memory come from scheduler samples and may miss changes between samples.
3. Compare the first candidate test suite and first review with later repairs. Test counts refer to groups executed, which may repeat after integration or repair. Inspect CI separately. `usage.reported_turns` identifies how many calls supplied usage data. Token values cover only what the CLI reported. Do not add cached or reasoning subtotals to their parent counters or infer fees.

1. 对比 `scheduling.peak_slots` 和 `concurrency.peak_workers`。前者统计已提交的模块任务，后者统计实际重叠的开发调用。依赖关系可能使大并发池也只能串行工作。对于模块批次，`scheduling.peak_vs_wave_limit` 为实测开发并发峰值除以 `pool_limit` 和 `max_ready` 中的较小值。
2. 查看时间线中的 `queue_s`，逐模块核对从就绪到派发的时长。`wait_s` 按观测到的调度限制归类，每个等待区间只算一次，与排队模块数量无关。各模块排队时间可以重叠。CPU 峰值和最低可用内存来自调度时采样，可能漏掉采样间的变化。
3. 对照首轮候选测试、首次审核及后续返修。测试数量按执行的测试组计，集成或返修后可能重复执行。远程 CI 另行核实。`usage.reported_turns` 表示提供用量的调用次数。令牌数受 CLI 实际上报范围限制。不要将缓存或推理子项与所属总量重复相加，也不要据此推断费用。

The first-pass fields `quality.first_test_pass` and `quality.first_review_pass` refer to the first integrated suite and the first recorded verdict. If a stage never ran, the corresponding field is unknown. A token counter is available only when every recorded turn reports that counter. A recorded recovery gap contributes to delivery latency and does not create a developer turn.

`quality.first_test_pass` 和 `quality.first_review_pass` 分别对应首轮集成测试和第一次有效审核结论。若未进入某个阶段，其结果未知。每一轮调用都上报了某项令牌计数时，才提供该项的合计值。中断到恢复之间的等待计入交付耗时，不会凭空增加开发调用。

## v0.4 observations / v0.4 观测项

Use the JSON from `metrics PROFILE`. A module can pass its local checks and still fail joint acceptance, review or CI. Older events may lack the measurements below.

在 `metrics PROFILE` 的 JSON 中查看下列字段。模块通过本地检查后仍可能在联合验收、审核或 CI 中失败。旧事件可能缺少这些观测项。

| Field / 字段 | Interpretation / 含义 |
| --- | --- |
| `module_metrics[id]` | Inspect `completed` and `integrated` separately. Compare `turns`, `reported_turns`, `prompt_bytes` and available token totals with `worker_s`, `module_s` and `test_s`. Test counts include this module's own checks only. / 分开核对模块完成和集成结果。将调用次数、上报次数、提示字节数及已知令牌总数同开发调用、模块及测试耗时对照。测试次数只计本模块自身检查。 |
| `early_tests` | `passed`, `failed` and the sum of observed durations in `elapsed_s` cover wave acceptance and selected early checks. These count toward `quality.tests_passed` and `quality.tests_failed`. `quality.first_test_pass` still reports the first full candidate suite. / 统计每轮验收与指定早测的通过次数、失败次数和累计耗时。它们计入总体通过与失败次数。首次通过指标仍以首轮完整候选测试为准。 |
| `ci` | Latest observation per `run_id` and `attempt`, with `by_event` totals for `push` and `pull_request`. Read `attempts`, `success`, `failed` and `pending` alongside `queue_samples` and `execution_samples`. / 每个运行编号与尝试编号组合只保留最新观测，按推送和拉取请求分类。结合尝试、成功、失败、待完成次数与两种耗时的样本数解读。 |
| `reconciliations` | `attempts` counts observed stages, `count` completed baseline updates, `changed` upstream paths and `elapsed_s` cumulative stage time. Subsequent testing and review have separate spans. / 分别记录已观测阶段次数、完成的基线更新次数、涉及上游路径数及阶段累计耗时。后续重测与复审另计。 |

For the first attempt only, CI queue time runs from `created_at` to `run_started_at`. Reruns retain the original creation timestamp, so their queue time is unknown. Execution spans run start to the latest job completion when all required times are usable. `queue_s` and `execution_s` sum observed values across attempts. Overlapping workflows and parallel tests make summed durations unsuitable for measuring wall time. Missing timestamps cannot waive a required check.

CI 排队时间仅在首次尝试时按 `created_at` 至 `run_started_at` 计算。重跑沿用原始创建时间，排队耗时未知。时间戳完整有效时，执行时长从运行开始算到最后一项作业完成。`queue_s` 和 `execution_s` 分别累加有记录的各次耗时。工作流和并行测试的时间可能重叠，不能把累计值当作实际经过时间。时间戳缺失不会免除必需检查。

## v0.5 recovery and overlapping checks / v0.5 恢复与重叠检查

The private batch status counts admitted recoveries in `recovery_attempts`. The subset
`auto_recoveries` includes same-process retries and automatic startup recovery. These
are batch attempts, distinct from transport retries or test groups. An interruption
can leave a charged attempt without a completed interval. Do not subtract stopped
time when comparing time to delivery.

本地批次状态的 `recovery_attempts` 统计已获准的恢复次数，其中 `auto_recoveries`
包括进程内自动重试和重启后的自动恢复。两者按批次恢复计数，与网络请求重试、测试组数分开。
若恢复时再次中断，次数可能已计入而计时区间尚未闭合。比较交付用时应保留停机时间。

`ci_checks` reports passed and failed groups and their total `elapsed_s` for optional
checks run while waiting for a PR. It is unknown without complete observations.
The `pr_wait` interval ends when both gates finish. Adding local and remote durations
would count overlapping seconds twice. For dynamic scheduling, a module's wave
is its dependency level. Independent levels can overlap. Compare measured worker
intervals, peak concurrency and the full batch duration on identical graphs.

`ci_checks` 汇总等待 PR 期间执行的附加检查，记录通过数、失败数和耗时 `elapsed_s`。
观测不完整时保持未知。`pr_wait` 到本地和远端两道检查都结束才停止计时，直接相加会重复计算重叠时间。
动态调度中的波次表示依赖层级。不同层级的独立任务可以同时运行。请在相同依赖图上比较
实际工作区间、峰值并发和批次总时长。

## Compare the same workload / 比较同一任务

From the source root, create a fresh absolute output path for a controlled comparison. The trial creates the report directory itself. Keep it outside your checkouts.

在源码根目录运行基准测试，用全新的绝对路径保存报告。目录由基准程序创建，请放在工作区外。

```powershell
$base = Join-Path ([IO.Path]::GetTempPath()) ("relay-" + [guid]::NewGuid().ToString("N"))
python -B -m benchmarks.trial --agents 1,2 --modules 2 --repeat 3 --delay 2 --output "$base.json" --report-dir "$base"
```

Inspect the JSON file for the mode, per-run outcomes and summary. Each successful export under `--report-dir` keeps the four files shown under `batch-001` above. The per-run folder identifies the mode, sample and pool limit, for example `scripted-sample-001-pool-1`. Use new paths for each repeat of the command.

在 JSON 文件中查看模式、各次结果和汇总。成功导出时，`--report-dir` 下每次试跑各有一份独立目录，保存上文 `batch-001` 所列的四个文件。目录名标明模式、样本序号和并发上限，例如 `scripted-sample-001-pool-1`。再次运行命令时请换用新路径。

- **Scripted** runs use simulated workers and reviewers, real Git integration and local fixture tests. The delay models worker time. No Codex quota is used.
- **Live** runs add `--live`, use the installed Codex CLI and sandbox, and consume real quota. Both modes use a disposable local Git fixture and simulate remote services. Neither includes real GitHub publication or CI.
- Check `ok`, `attempted` and `completed` first. Keep failures visible. For the **same task, baseline, test and review gates, execution mode and host conditions**, `speedup_vs_1` is median successful elapsed time at limit 1 divided by median successful elapsed time at the comparison limit. Missing successful samples leave the ratio unknown. A value above 1 means lower median elapsed time. Comparing unrelated batches cannot establish a speedup.

- **脚本试跑**模拟开发者和审核者，实际执行 Git 集成与本地样例测试。延迟参数模拟开发时长，不消耗 Codex 额度。
- **真实试跑**添加 `--live` 后使用本机 Codex CLI 和沙箱，消耗真实额度。两种模式都使用临时 Git 样例并模拟远端服务，不计入真实 GitHub 发布和 CI。
- 先核对 `ok`、`attempted` 和 `completed`，保留失败次数。只有**任务、基线、测试与审核门槛、执行模式和主机条件相同**时，才用单并发成功试跑的总耗时中位数除以对照组成功试跑的总耗时中位数，得到 `speedup_vs_1`。任一组缺少成功样本时，加速比未知。大于 1 表示总耗时中位数降低。跨任务的历史趋势不能证明提速。

The benchmark also reports `median_overlap_s` and `parallel_efficiency`. The latter divides the unrounded speedup by the configured pool size. It is unknown without a successful one-worker baseline. Unlike utilization, this measure includes local integration, testing and review. The benchmark clock surrounds the local coordinator run. Batch reports measure from claim through the final journal transition, so small differences are expected.

基准报告还会输出重叠秒数中位数 `median_overlap_s` 和并行效率 `parallel_efficiency`。并行效率等于未取整的加速比除以配置的并发上限。缺少成功的单路基线时，效率显示为未知。并行效率计入本地集成、测试、审核，槽位利用率仅衡量开发窗口。基准计时覆盖本地调度器运行，单批报告从领取任务计至最后一次日志状态更新，两者存在少量时间差。

## Interpreting recovery and usage / 解读恢复与用量

The event clock is monotonic within one process. On recovery the gap is estimated from the event file's last modification time and the local clock, with negative gaps clamped to zero. An interrupted interval is never paired across restarts. The batch clock includes time spent stopped. Rebuilding history stages all reports before replacing the index. A failed measurement cannot authorize another model call or change a review outcome.

同一进程内使用单调时钟。恢复时按事件文件最后修改时间与本机时间估算停机间隔，负值按零处理。跨进程的中断区间不会拼接。批次总耗时包含停机时间。重建时先暂存全部报告，最后替换索引。统计失败不会授权额外的模型调用，也不会改变审核结论。

Each token counter is totaled only if every recorded turn supplies it. Use `usage.reported_turns` to check completeness and inspect individual `usage` events for available counts. A sample with an incomplete event stream has no batch usage totals. The reports do not estimate costs or tune policies.

每个令牌字段都要在所有已记录的调用中有数据，才能计算批次总量。可用 `usage.reported_turns` 核对上报次数，也可以从单次 `usage` 事件查看已知计数。事件流不完整时，批次用量保持未知。报告不会估算费用或自动调整调度策略。

## Data handling / 数据管理

Metrics record permitted identifiers such as module IDs, timings, counts, sampled capacity and outcomes. Prompt size may be recorded in bytes. The event format excludes prompt bodies, source code, test arguments, filesystem paths, session IDs and raw error text. Use neutral module names. The private journal and working copies have broader contents.

指标记录允许的标识（如模块编号）、时长、计数、资源采样和结果。提示词大小可按字节统计。事件格式排除提示正文、源代码、测试参数、文件路径、会话编号及原始报错。请使用不含敏感信息的模块名。私有运行日志和工作副本包含更多信息。

Restrict access to the project folder and benchmark exports. Keep them out of Git, inspect reports before sharing and apply your own retention rules. Preserve original claims and journals for audit and recovery. Rebuilding history never authorizes another delivery.

限制项目记录目录和基准导出目录的访问权限。不要将它们提交到 Git。分享前检查报告内容，按自己的保留规则管理数据。请保留原领取记录和日志，供审计与恢复使用。重建历史不会授权再次交付。
