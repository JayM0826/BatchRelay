# ![BatchRelay · Split a plan across up to 8 workers, review the result and merge](docs/relay.svg)

[简体中文](README.zh-CN.md) · [Operator guide](docs/GUIDE.md) · [Metrics and reports](docs/METRICS.md) · [Example plans](examples/) · [Design and benchmarks](docs/ADR-002.md)

**Run up to eight Codex agents in parallel and bring their work together in one reviewed pull request per batch.**

BatchRelay is a Windows command-line tool for maintainers of trusted GitHub repositories. You define what each module owns, which changes depend on one another and which tests must pass. One coordinator handles Git, testing, independent AI review, GitHub checks, merge and handover.

Use it when you can split a change across files and test the parts independently. Declare prerequisites in `depends_on` and exclusive interfaces in `interfaces` under `tasks[].modules`. For a tightly coupled change, use the [single-writer plan](examples/python.json).

**New in v0.6 · Cross-batch scheduling** · [Three-batch tutorial](docs/V0.6.md) · [Example plan](examples/pipeline.json) · [Measurements](benchmarks/V06.md)

While batch 1 goes through testing and review, a worker can prepare an independent helper for batch 2. Delivery stays in order. Enable `pipeline` in a trusted modular plan to use six related capabilities.

- **One task pool.** Share available slots across the authorized batches in one run.
- **A dependency graph across batches.** Declare prerequisites by batch and module. Shared files and exclusive interfaces add dependencies automatically.
- **Early scheduling.** Name independent modules that may start before their batch. Limit how many batches ahead the coordinator can look.
- **Overlap development with verification.** Prepare later work during current tests, review or CI. Each batch still needs its own complete checks and approval.
- **Synchronize workspaces.** Check for conflicts, replay the change in a fresh clone on the new base and retest before integration.
- **Allocate resources dynamically.** Give current work priority. Share the 1–8 agent limit and apply module weights, CPU and memory checks.

Without `pipeline`, batches run sequentially. Keep using [v0.5 policies](docs/V0.5.md) for scheduling within a batch, recovery, tests and compiler caching, and [v0.4 policies](docs/V0.4.md) for contracts, context and base reconciliation.

## Preview your first batch offline

From the BatchRelay source directory, open PowerShell with Python 3.11 or later. The preview needs only the standard library. It runs locally without GitHub credentials, a Codex login or model calls.

Keep plans outside **all** Git checkouts. These commands copy the [parallel example](examples/parallel.json) to a unique file in your temporary directory. Use another directory if `$env:TEMP` is inside a checkout.

```powershell
$preview = Join-Path $env:TEMP "batchrelay-$([guid]::NewGuid()).json"
Copy-Item -LiteralPath .\examples\parallel.json -Destination $preview
python -B -m batchrelay plan $preview --explain
```

Look for `"launched": false`, `"waves": [["titles", "labels"], ["display"]]` and `"min_turns": 5`. Check `insights` for an explanation of the schedule.

```text
titles  ─┐
         ├─▶ display ─▶ integrated tests ─▶ read-only review ─▶ PR and CI
labels  ─┘
```

`titles` normalizes whitespace while `labels` formats a label. After both pass their checks and are integrated, `display` combines them. With an eight-worker limit, this graph still has only two independent tasks at its widest point. A live run needs at least five Codex calls for acknowledgement, three modules and review.

## How a batch reaches GitHub

1. **Pin the assignment.** A fresh session acknowledges the exact starting revision and task at formal intake. A plan can authorize 1–8 ordered batches, each with up to 32 modules.
2. **Develop in separate clones.** Each module gets a fresh session, its own local Git clone and a list of allowed paths. Shared paths or named interfaces serialize writers. A foreground module failure stops its active peers in the same dispatch group at their next checkpoint. A failed early draft blocks its target batch at intake. The preceding batch can still finish.
3. **Share context across sessions.** Workers receive versioned project and batch instructions plus compact findings from completed prerequisites. SHA-256 references identify each version outside the checkouts. Workers can reuse the same context without copying chat histories or session IDs. Context cannot grant write access.
4. **Review the combined change.** The coordinator checks Git changes against the plan and reruns the full suite, including module tests. An independent read-only reviewer inspects the actual diff and test evidence for that commit. Optional repairs use a fresh writer, repeat the tests and require the original reviewer to approve the new revision.
5. **Verify the merge.** The coordinator pushes the approved candidate, opens one PR, checks Actions and verifies the proposed merge. After merging, it verifies the parents, file tree and base-branch CI before handing the merged SHA to the next authorized batch. Intermediate and rejected commits stay local.

| Plan setting | Default | What it controls |
| --- | ---: | --- |
| `pool.max_agents` | 4 | Share 1–8 agent slots across the run. At 1, all work waits for its own batch. |
| `pipeline` | Off | [Authorize specific modules](docs/V0.6.md#policy) up to 7 batches ahead, bounded by `--through`. |
| `pool.dynamic` | 0 | Set to 1 to [dispatch ready modules](docs/V0.5.md#schedule) across eligible waves. |
| `pool.max_turns` | 64 | 1–256 Codex calls per batch, including acknowledgement, reviews and repairs. |
| `pool.max_revisions` | 0 | 0–3 automatic repairs after a valid rejection. The example allows one. |

Host checks guide scheduling. They do not enforce memory quotas or estimate account charges. See [scheduling and resource limits](docs/ADR-002.md).

## Read a batch timeline

For a project with a recorded batch 1, use its external plan. These local queries need Python only. They launch no workers and make no network calls.

```powershell
$plan = 'C:\RelayPlans\project.json'
python -B -m batchrelay metrics "$plan" --batch 1
python -B -m batchrelay history "$plan" --limit 10
```

Check `coverage` first. Older journals show `legacy` and cannot establish how long workers overlapped. With complete data, compare `concurrency.overlap_s` with `elapsed_s` and the time spent in tests, review and CI. Use the [metrics guide](docs/METRICS.md) to open the timeline, rebuild history or compare the same workload at different worker limits. Keep reports private.

## What eight workers achieved

In the [PR #12 trial](https://github.com/JayM0826/BatchRelay/pull/12), real Codex sessions implemented the same eight independent Python modules in a temporary Git repository. All three final runs passed integrated tests and review.

| Run | Peak workers | Development window | Total local time |
| --- | ---: | ---: | ---: |
| Serial | 1 | 251.4 s | 313.4 s |
| Parallel | 8 | 41.5 s | 106.1 s |
| Parallel repeat | 8 | 52.0 s | 100.0 s |

PR #12 reported **2.95–3.13×** for the individual comparisons above, including local integration, testing and review. Remote services were simulated, excluding GitHub CI and publication. The serial run overlapped other regression tests. Earlier trials hit Git checks. The final fixture pinned LF line endings. This small sample cannot predict speedups for other repositories.

The [v0.4 comparison](docs/V0.4-EVALUATION.md) used a different task graph and test policy. For a new benchmark, compare median elapsed times of successful runs on the same task and baseline, holding the test and review conditions fixed. Report failed attempts too. Scripted trials exercise the coordinator. Live Codex trials consume quota.

## Run on a trusted repository

Start with a controlled private repository. Read the [operator guide](docs/GUIDE.md) and [trust boundaries](docs/ADR-001.md) before enabling writes.

- **Host.** Use one coordinator per repository on a dedicated Windows account or isolated VM. Install Python 3.11+, Git, system curl and the native Codex CLI with local login and a working Windows sandbox. Keep the coordinator, credentials and journal outside candidate checkouts. A sandbox can still read host files. Review dependencies and workflows and keep privileged secrets away from candidate code.
- **GitHub.com.** Enable Issues, Actions and merge commits. Configure noninteractive Git authentication scoped to this repo with Contents, Issues and Pull requests read/write and Actions read. The account must be allowed to merge. An AI review report does not satisfy a separate GitHub approval rule.
- **Plan.** Replace the example placeholders in a durable external JSON file. Pin the repository, branch, full 40-character starting SHA, batch numbers, goals, paths, test arguments, workflow filenames and deadlines. End directory scopes with `/`. Goals appear in GitHub issues. Keep secrets out of plans and reports.

When multiple CLIs are installed, [select a trusted executable](docs/GUIDE.md#codex-cli) with `BATCHRELAY_CODEX`. For a reviewed plan starting at batch 1, check the schedule and run a live preflight.

```powershell
$plan = 'C:\RelayPlans\project.json'
python -B -m batchrelay plan $plan
python -B -m batchrelay doctor $plan
```

Check `codex_version` in the `doctor` output. It checks login and CLI options, verifies the pinned branch, open work and CI on GitHub, then tests cloning, temporary writes and checkout write denial. It assigns no work and cannot confirm GitHub write access or future CI.

**The next command authorizes delivery through batch 1.** It consumes Codex quota and can create an issue, push a branch, open a PR and merge it. Keep the foreground process and machine awake. No daemon or scheduled task is installed.

```powershell
python -B -m batchrelay run $plan --through 1
```

## Monitor and recover

- `python -B -m batchrelay status $plan` shows phases, revisions and recorded peak concurrency. Protect the local journal, session IDs, reports and clones in `%LOCALAPPDATA%\BatchRelay\runs\<owner>\<repo>\<batch>` like source code. Never commit them.
- `stop PLAN` persists a stop request. Children stop at checkpoints. In-flight GitHub operations can finish. `clear-stop PLAN` clears the flag only when idle.
- Use the [recovery guide](docs/V0.5.md#resume) to choose between `recover PLAN --through N` and bounded automatic recovery. Keep the exact plan bytes, private journal, clones and source branch until handover finishes. A candidate retry still requires the complete test suite and independent review.
- Completed batches are skipped. A changed plan, expired deadline, unsafe edit or unresolved remote write stops progression. Investigate the recorded state before authorizing a new batch number and baseline.
- [Early work](docs/V0.6.md#recovery) counts against its destination batch. A process restart discards unconsumed results and preserves the calls already spent.

Run `python -B -m unittest discover -s tests` for the offline suite. The optional PAOS adapter adds local simulation limits, a pinned brief generator, bilingual checkpoints, six baseline checks and path-based QEMU and Micro workflows. Review generator changes before use.
