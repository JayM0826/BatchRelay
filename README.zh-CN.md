# BatchRelay

[English](README.md) · [设计决策与边界](docs/ADR-001.md) · [项目示例](examples/)

一次授权一组有限的研发任务。每批启动一个全新的 Codex CLI 会话，先只读回执，再让同一个会话在独立克隆中开发。另一个只读会话审核实际提交差异。调度器负责执行测试、创建跟踪任务与 PR、核对 CI、合并、复验主线和交接下一批。

## 运行条件

使用独立账号或隔离虚拟机处理可信项目。当前验证环境为 Windows、Python 3.11 及以上、已登录且沙箱可用的原生 Codex CLI、配置了 GitHub 非交互认证的 Git、系统 curl。无需安装 Python 依赖。调度程序、凭据、本地计划与状态记录应放在候选代码目录外。启用前阅读 [ADR-001](docs/ADR-001.md)。

目标 GitHub.com 仓库需开启 Issues、Actions 和合并提交。建议凭据仅授权目标仓库的代码、议题、拉取请求读写与 Actions 只读。独立 AI 评审会留下审核记录。若分支规则要求其他 GitHub 账号批准，程序会保留该要求。一个仓库只运行一个调度端。

1. 把审核后的 JSON 计划放在所有 Git 目录外。固定仓库、分支、40 位起始提交、批次号、每批目标和可写路径、测试参数、工作流文件名及时间上限。目录以斜杠结尾。目标会写进 GitHub 跟踪任务。
2. 从可信的 BatchRelay 安装目录执行命令。以下示例假定计划从第 1 批开始，授权到第 2 批结束。

```powershell
python -B -m batchrelay doctor C:\RelayPlans\project.json
python -B -m batchrelay run C:\RelayPlans\project.json --through 2
python -B -m batchrelay status C:\RelayPlans\project.json
```

预检核对登录、主线、在途任务、CI、克隆与沙箱启动，不创建开发任务。写权限和后续 CI 仍以实际运行为准。进程在当前机器运行，到达批次上限即退出。运行期间保持进程和机器在线。不会安装常驻服务或定时任务。

## 处理已确认的开发阻塞

每轮开发可使用 Git 目录外的独立临时目录。若集成会话在提交前明确返回 `blocked`，排除环境问题后可用 `recover` 复核一次原草稿。沿用原任务、原会话、计划、版本和截止时间。调度器对照全新克隆检查草稿，发布前仍需完整测试与独立审核。审核失败、启动结果未知、范围变化或第二次阻塞时停止。

## 运行与恢复

- `stop PLAN` 写入停止标志。子进程在下一次检查时中断，已发出的 GitHub 请求可能完成。`clear-stop PLAN` 在空闲时清除标志，不自动启动。
- `status PLAN` 显示阶段和提交编号。会话 ID、审核结果和代码副本仅保存在本机 `%LOCALAPPDATA%\BatchRelay\runs\<owner>\<repo>\<batch>`。按源码级别保护该目录，禁止提交。
- `recover PLAN --through N` 仅接续同一份计划。预检、PR 检查、已确认合并和交接阶段可复核后接续。合并请求结果未知时先查询 GitHub，禁止盲目重发。交接完成前保留分支。授权变化、超时、启动结果不明、审核拒绝或证据缺失都会停机。保留现场，完成核对后再处理。
- 下一批必须在授权清单内，并从上一批复验通过的合并提交开始。独立的新计划需给出新的批次号和基线。重复运行已完成的任务不会再次交付。
- `python -B -m unittest discover -s tests` 运行离线测试，无需登录 Codex 或 GitHub。

PAOS 适配器保留本地模拟边界，核验双语交接、摘要生成器指纹、六组本地检查和按路径选择的 QEMU 与 Micro 工作流。生成器发生变化需重新审核。通用适配器只接受外部计划。
