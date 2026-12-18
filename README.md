# ![BatchRelay · Split a plan across up to 8 workers, review the result and merge](docs/relay.svg)

[简体中文](README.zh-CN.md) · [Operator guide](docs/GUIDE.md) · [Metrics and reports](docs/METRICS.md) · [Example plans](examples/) · [Design and benchmarks](docs/ADR-002.md)

**Run up to eight Codex agents in parallel and bring their work together in one reviewed pull request per batch.**

BatchRelay is a Windows command-line tool for maintainers of trusted GitHub repositories. You define what each module owns, which changes depend on one another and which tests must pass. One coordinator handles Git, testing, independent AI review, GitHub checks, merge and handover.

Use it when you can split a change across files and test the parts independently. Declare prerequisites in `depends_on` and exclusive interfaces in `interfaces` under `tasks[].modules`. For a tightly coupled change, use the [single-writer plan](examples/python.json).

**v0.4 gives operators five ways to control delivery.** Use the [eight-module example](examples/eight.json) and [v0.4 guide](docs/V0.4.md) to preview each choice before changing an external plan.

- Inspect dependency bottlenecks with `plan --explain`. Share frozen contracts across implementations and tests, and prioritize ready work.
- Run acceptance checks after integration. Start selected checks early and run independent test commands together. The full candidate suite remains required.
- Inspect CI queue and execution times when available. Review the optional input cache examples before changing any repository workflow.
- Limit the size of predecessor summaries and compare per-module usage with outcomes in [local reports](docs/METRICS.md).
- Handle one narrowly authorized update to documentation or media on the base branch before the first push. The changed candidate must pass tests and independent review again.

New policies are opt-in. Neither the graph analysis nor the reports change your plan. See the [upgrade steps](docs/V0.4.md#upgrade) and [controlled comparisons](benchmarks/README.md).

In one eight-module live Codex trial, peak concurrency rose from 4 to 8 and local acceptance time fell from 93.87 to 71.11 seconds. The task graph and test policy changed together. See the [measurements, methodology and limits](docs/V0.4-EVALUATION.md) before applying the results to your repository.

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

1. **Pin the assignment.** A fresh session acknowledges the exact starting revision and task. A plan can authorize 1–8 sequential batches, each with up to 32 modules.
2. **Develop in separate clones.** Each module gets a fresh session, its own local Git clone and a list of allowed paths. Shared paths or named interfaces put writers in separate waves. A failed module stops its peers at their next checkpoint.
3. **Share context across sessions.** Workers receive versioned project and batch instructions plus compact findings from completed prerequisites. SHA-256 references identify each version outside the checkouts. Workers can reuse the same context without copying chat histories or session IDs. Context cannot grant write access.
4. **Review the combined change.** The coordinator checks Git changes against the plan and reruns the full suite, including module tests. An independent read-only reviewer inspects the actual diff and test evidence for that commit. Optional repairs use a fresh writer, repeat the tests and require the original reviewer to approve the new revision.
5. **Verify the merge.** The coordinator pushes the approved candidate, opens one PR, checks Actions and verifies the proposed merge. After merging, it verifies the parents, file tree and base-branch CI before handing the merged SHA to the next authorized batch. Intermediate and rejected commits stay local.

| Plan setting | Default | What it controls |
| --- | ---: | --- |
| `pool.max_agents` | 4 | 1–8 concurrent module workers. Dependencies, weights, CPU and available RAM can lower actual concurrency. |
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

For a new benchmark, compare median elapsed times of successful runs on the same task and baseline, holding the test and review conditions fixed. Report failed attempts too. Scripted trials exercise the coordinator. Only `--live` measures real Codex calls and consumes quota.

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
- `recover PLAN --through N` can recheck an unchanged plan during preflight, PR checks, merge reconciliation or handover. Keep the source branch until handover finishes. An uncertain merge is checked with GitHub before proceeding. A single writer that explicitly reported `blocked` before committing may revisit its draft once in the original session and deadline.
- An interrupted module wave, unknown worker launch, expired deadline, changed plan, unsafe edit or unresolved rejection calls for investigation. Preserve the journal. Completed batches are skipped on rerun. A new plan needs a new batch number and pinned baseline.

Run `python -B -m unittest discover -s tests` for the offline suite. The optional PAOS adapter adds local simulation limits, a pinned brief generator, bilingual checkpoints, six baseline checks and path-based QEMU and Micro workflows. Review generator changes before use.
