# BatchRelay

[中文](README.zh-CN.md) · [Decision and limits / 设计决策与边界](docs/ADR-001.md) · [Examples / 示例](examples/)

BatchRelay runs a finite development plan on a trusted machine. Up to eight Codex agents implement modules in separate clones. One coordinator integrates their work in dependency order, tests the result, requests an independent read-only review and verifies CI and the merged revision before the next batch.

## Parallel modules

The [parallel example](examples/parallel.json) gives title normalization and label formatting to separate workers. A third worker composes their functions after both have passed. Dependencies, host capacity and the remaining budget determine actual concurrency. Plans without modules retain the original single-writer path.

- Set `pool.max_agents` to 1–8. Module plans default to 4. The example sets 8. Define each module's goal, scope, dependencies and tests under `tasks[].modules`.
- Sessions read versioned project and batch context plus summaries from completed prerequisites. The context store lives outside worker sessions. The reviewer inspects the code and observed test results independently.
- Set `pool.max_revisions` to 1 to allow one automatic repair. The default is 0. The same reviewer must approve the new, retested revision before the coordinator pushes.
- See [scheduling, isolation and benchmarks](docs/ADR-002.md). Use `plan` for an offline dependency and budget preview without starting agents.

## Before a run

Use a dedicated operator account or isolated VM for trusted projects. This release targets Windows with Python 3.11+, native Codex CLI with a working Windows sandbox and local login, Git with noninteractive GitHub credentials, and system curl. No Python packages are required. Keep the coordinator, credentials, local plans and journals outside any candidate checkout. Review [ADR-001](docs/ADR-001.md) before enabling writes.

The GitHub.com repository must have Issues, Actions and merge commits enabled. Configure a repository-scoped credential with contents, issues and pull requests read/write and Actions read. The account must be permitted to merge through normal rules. Independent AI review is recorded as a report. Branch rules that require a distinct GitHub approval still apply. Use a single coordinator per repository.

1. Copy a reviewed JSON plan into an external directory. Pin the exact repository, branch, 40-character initial SHA, first batch, tasks, allowed paths, tests, workflow filenames and deadlines. Directory scopes end in a slash. Keep goals suitable for issue titles and bodies.
2. Run from the trusted BatchRelay installation. The following example authorizes only through batch 2 of a two-task plan starting at 1.

```powershell
python -B -m batchrelay plan C:\RelayPlans\project.json
python -B -m batchrelay doctor C:\RelayPlans\project.json
python -B -m batchrelay run C:\RelayPlans\project.json --through 2
python -B -m batchrelay status C:\RelayPlans\project.json
```

The doctor checks login, pinned main, open work, required CI, clone and sandbox startup without issuing an assignment. It cannot prove write access or future CI availability. A run executes in the foreground and exits at its bound. Do not close the process or put the machine to sleep during delivery. No scheduled task or permanent daemon is installed.

## Recovery after a confirmed block

Each writable turn gets a private temporary directory outside Git. In a single-writer batch, if the integrator explicitly returns `blocked` before committing, resolve the environment issue first. A single `recover` may then revisit the draft with the same issue, session, plan, revision and original deadline. It checks the draft against a fresh clone and runs the full tests and independent review before publication. It cannot revive a failed review, unknown launch, altered scope or a second blocked attempt.

## Operations

- `stop PLAN` sets a durable stop flag. A running child is interrupted at its next checkpoint. An already submitted GitHub call can finish. `clear-stop PLAN` only clears the flag when idle.
- `status PLAN` shows safe identifiers and phases. Private records, session IDs, reports and clones remain in `%LOCALAPPDATA%\BatchRelay\runs\<owner>\<repo>\<batch>`. Protect this directory like source code. Never commit it.
- `recover PLAN --through N` revalidates a matching plan after interruption during preflight, PR checks, confirmed merge or evidence publication. It reconciles an uncertain merge with GitHub and never resends the merge request blindly. Keep the source branch until handover completes. A changed plan, exhausted deadline, missing evidence, uncertain worker launch, unresolved rejection or unsafe change stops processing. Inspect the journal and reconcile outside the tool. Never erase claims to trigger retries.
- Passing CI alone cannot authorize new tasks. A subsequent batch requires its own entry within the original bound and starts at the verified merged SHA. A separate plan can start at a new batch number with a newly pinned baseline. A repeated completed assignment is a no-op.
- `python -B -m unittest discover -s tests` runs the offline suite. No Codex or GitHub account is required for these tests.

PAOS uses a separate adapter with signed-off local simulation boundaries, bilingual checkpoint validation, a pinned brief generator, six baseline checks and path-based QEMU and Micro CI. The operator must review any change to the pinned generator. The generic adapter reads no repository-supplied launch policy.
