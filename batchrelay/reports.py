"""Self-contained batch and history views. Only typed, public metrics reach HTML."""
from collections import defaultdict
from datetime import datetime, timezone
from html import escape
import re
from statistics import median

from .context import publishable


_CSS = """
*{box-sizing:border-box}
body{margin:0;background:#f3f6fb;color:#152641;font:15px/1.52 "Segoe UI","Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
main,header>div{width:min(1180px,94%);margin:auto}
header{color:white;background:radial-gradient(#a7caff20 1px,transparent 1px) 0 0/20px 20px,linear-gradient(120deg,#0b1225,#142e4d);padding:27px 0 45px}
.brand,header h1,.badges,.ticks,.spread{display:flex;flex-wrap:wrap;align-items:center;gap:10px}
.brand,.spread,.ticks{justify-content:space-between}
.brand b{display:flex;align-items:center;gap:9px;font-size:18px}
.brand span,header p{color:#ccddf9}
h1{font-size:clamp(26px,4vw,42px);letter-spacing:-.03em;margin:.6em 0 .22em}
h1 small{font-size:.55em;color:#d9e9ff;letter-spacing:0}
h2,h3,p{margin:0 0 10px}
h2{font-size:20px}h3{font-size:16px}
small,p,.ticks,summary,th,dt,.note{font-size:13px;color:#4f617d}
.badges span{background:#263e5e;border:1px solid #7890b6;border-radius:20px;padding:3px 11px;font-size:13px}
.badges .good{color:#7afacc;border-color:#308871}
.badges .warn{color:#ffe3ae;border-color:#c5905c}
main{margin-top:-25px;padding-bottom:30px}
section,.stats{background:white;border:1px solid #dce4f0;box-shadow:0 4px 14px #182d4d07;border-radius:14px;padding:22px;min-width:0}
main>*,details,.stack{margin:0 0 15px}
.stats,.pair,.trio{display:grid;gap:15px;grid-template-columns:repeat(4,minmax(0,1fr))}
.pair{grid-template-columns:repeat(2,minmax(0,1fr))}
.trio{grid-template-columns:repeat(3,minmax(0,1fr))}
.stats strong{display:block;font-size:clamp(22px,3vw,32px);line-height:1.3;letter-spacing:-.03em;color:#16479c}
.notice{background:#fff6df;color:#774110;border-left:4px solid #c06c16;padding:10px 14px}
details:last-child,p:last-child{margin-bottom:0}
summary{cursor:pointer;font-weight:650;padding:8px 0}
dl{margin:0}dl div{display:flex;align-items:baseline;gap:12px;justify-content:space-between;border-bottom:1px solid #edf1f6;padding:6px 0}
dd{margin:0;font-weight:600;text-align:right}
strong,dd,.name{overflow-wrap:anywhere}
.lane{display:grid;gap:12px;grid-template-columns:minmax(160px,23%) minmax(0,1fr) 106px;align-items:center;padding:5px 0;font-size:13px}
.lane small:last-child{text-align:right}
.name{font-weight:600}.lane:hover{background:#f6f9ff}
.track{height:16px;background:repeating-linear-gradient(to right,#d9e3f3 0 1px,transparent 1px 25%),#f1f5fa;border-radius:4px;position:relative;overflow:hidden}
.track i{display:block;position:absolute;inset:2px auto 2px 0;background:var(--c,#3275ce);border-radius:3px;min-width:2px}
.worker,.developer{--c:#1568c9}.integrator,.integrate{--c:#7547c2}.reviewer{--c:#008474}.repair{--c:#c4590d}
.module{--c:#08799b}.stage{--c:#536684}.prepare{--c:#9282ce}.test{--c:#39845b}
.track .fail{background:repeating-linear-gradient(120deg,#aa2443 0 5px,#dc6680 5px 9px)}
.bad{color:#a21737}.ok{color:#00694f}
.ticks{gap:0;font-size:11px}
.bar{grid-template-columns:minmax(0,44%) minmax(0,1fr) 85px}
.bar .track{background:#edf2fa;height:12px}
.plot{display:flex;gap:4px;height:94px;align-items:end;margin:12px 0 6px;border-bottom:1px solid #cad7e7;background:linear-gradient(#eaf0f7 1px,transparent 1px) 0 0/100% 33%}
.plot i{flex:1;max-width:54px;margin-inline:auto;background:var(--c,#2469bc);border-radius:4px 4px 0 0}
.plot .gap{height:100%;background:repeating-linear-gradient(135deg,#e3e8ef 0 2px,transparent 2px 6px)}
.scroll{overflow:auto;margin:10px 0}table{width:100%;border-collapse:collapse;white-space:nowrap;font-size:14px}
th,td{padding:10px;text-align:right;border-bottom:1px solid #e3eaf4}
thead th{background:#eff4fa;font-weight:600}
tbody th,thead th:first-child{text-align:left;color:#163d79;position:sticky;left:0;background:#f1f6fd}
td small,th small{display:block;font-size:12px;font-weight:400}
tbody tr:hover{background:#f2f7fe}
@media(max-width:900px){.stats,.trio{grid-template-columns:repeat(2,minmax(0,1fr))}.trio section:last-child{grid-column:1/-1}}
@media(max-width:680px){
 section,.stats{padding:15px}.pair,.trio{grid-template-columns:1fr}
 .lane{grid-template-columns:minmax(0,1fr) auto;gap:4px 10px;padding:8px 0}
 .lane .track,.ticks{grid-row:2;grid-column:1/-1}
 .axis{display:block}.axis>*:not(.ticks){display:none}
 .lane small{font-size:12px}.brand span{font-size:12px}
 .scroll::before{content:"Scroll sideways · 可横向滚动 →";font-size:12px;color:#4f617d}
}
@media print{body{background:white}header{print-color-adjust:exact}section{box-shadow:none}
 .scroll{overflow:visible}table,td small,th small{font-size:9px}th,td{padding:3px}
 .lane,tr,dl div{break-inside:avoid}.track,.plot{print-color-adjust:exact}}
"""

_STATUS = {"complete": "Complete · 已完成", "halted": "Halted · 已停止", "incomplete": "Incomplete · 未完成"}
_COVERAGE = {"full": "Full · 完整", "partial": "Partial · 部分", "legacy": "Legacy · 旧版"}
_MODE = {"production": "Production · 正式运行", "live": "Live trial · 真实会话试跑",
         "scripted": "Scripted trial · 脚本试跑"}
_ROLES = {"worker": "Worker · 模块开发", "developer": "Developer · 开发",
          "integrator": "Integrator · 集成", "repair": "Repair · 返修", "reviewer": "Reviewer · 审核"}
_STAGES = {"intake": "Intake · 接单", "publish": "Publish · 发布", "pr_wait": "PR checks · PR 检查",
           "merge": "Merge · 合并", "main_wait": "Main CI · 主线检查", "handover": "Handover · 交接",
           "repair": "Repair · 返修", "draft_retry": "Retry · 重试", "test_suite": "Suite · 测试集",
           "review": "Review · 审核", "reconcile": "Reconcile base · 基线调整"}
_SCOPES = {"early": "Early test · 早期测试", "module": "Module test · 模块测试",
           "ci_check": "PR companion check · 与 PR 并行的检查",
           "candidate": "Candidate test · 候选测试"}
_WAITS = {"pool": "Pool · 并发限制", "cpu": "CPU · 处理器", "memory": "Memory · 内存",
          "budget": "Budget · 调用配额", "probe": "Probe · 资源探测", "weight": "Weight · 权重",
          "dependencies": "Dependencies · 依赖", "available": "Available · 可用"}
_PHASES = {
    "claimed": "领取", "verified": "已核验", "opening": "创建议题", "assigned": "已分配",
    "acknowledging": "确认任务", "acknowledged": "已确认", "revisiting": "复核草稿",
    "developing": "开发", "module_wave": "模块执行", "integrating": "集成",
    "wave_integrated": "集成完成", "checkpoint_reported": "交接已报告", "reported": "已报告",
    "repair_reported": "返修已报告", "candidate": "候选提交", "tested": "已测试",
    "reviewing": "审核", "reviewed": "已审核", "revising": "返修", "publishing": "发布",
    "pushed": "分支已推送", "requesting_pr": "创建 PR",
    "pr_open": "等待 PR", "merging": "合并", "merged": "合并后核验", "handover": "交接",
    "reconciling": "基线调整", "complete": "完成",
}


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _number(value, upper=10**18):
    return value if type(value) in (int, float) and 0 <= value <= upper else None


def _fmt(value, suffix=""):
    if _number(value) is None:
        return "—"
    if suffix == "%":
        return f"{value:.1f}%" if value <= 100 else "—"
    if value and value < .01:
        return "&lt;0.01" + suffix
    return f"{value:,.2f}".rstrip("0").rstrip(".") + suffix


def _ratio(value):
    return _fmt(value * 100, "%") if _number(value, 1) is not None else "—"


def _ver(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}", value):
        return escape(value)
    return "—"


def _label(mapping, key):
    return mapping.get(key, "—") if isinstance(key, str) else "—"


def _module(key):
    if isinstance(key, str) and re.fullmatch("[a-z0-9][a-z0-9_-]{0,47}", key):
        if not re.search(r"session|thread|[a-f0-9]{32}|^sk-", key):
            return escape(publishable({"summary": key})["summary"])
    return "—"


def _pass(value):
    if value is True:
        return '<b class="ok">Pass · 通过</b>'
    if value is False:
        return '<b class="bad">Fail · 未通过</b>'
    return "—"


def _batch(row):
    n = row.get("batch")
    return f"#{n:03d}" if type(n) is int and 0 < n < 10**9 else "—"


def _metrics(row):
    return _mapping(row.get("concurrency")) if row.get("coverage") == "full" else {}


def _stats(items):
    return '<div class="stats">' + "".join(
        f'<div><small>{name}</small><strong>{value}</strong></div>' for name, value in items) + '</div>'


def _facts(title, items):
    return f'<section><h2>{title}</h2><dl>' + "".join(
        f"<div><dt>{name}</dt><dd>{value}</dd></div>" for name, value in items) + "</dl></section>"


def _page(title, meta, chips, content):
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>BatchRelay · {title}</title><style>{_CSS}</style></head>
<body><header><div><div class="brand"><b>
<svg aria-hidden="true" viewBox="0 0 44 36" width="40" height="35" fill="none" stroke-width="4" stroke-linecap="round">
<path stroke="#a397ff" d="M3 18h6c11 0 9-13 18-13h11M9 18h29M9 18c11 0 9 13 18 13h11"/>
<path stroke="#5ef6bc" d="M35 2l4 3-4 3m0 7 4 3-4 3m0 7 4 3-4 3"/></svg>
BatchRelay</b><span>{meta}</span></div><h1>{title}</h1><div class="badges">{chips}</div></div></header>
<main>{content}<p>— Unknown or unavailable · 数据未知或缺失，不按零计算</p></main></body></html>"""


def _track(start, end, maximum, color, failed=False):
    if maximum <= 0 or end <= start:
        return '<div class="track"></div>'
    left, width = 100 * start / maximum, 100 * (end - start) / maximum
    style = f"left:{left:.5f}%;width:{width:.5f}%"
    tag = "fail" if failed else color
    return f'<div class="track" aria-hidden="true"><i class="{tag}" style="{style}"></i></div>'


def _bars(values, color):
    pairs = [(name, value) for name, value in values if _number(value) is not None]
    if not pairs:
        return '<p>— No samples · 暂无样本</p>'
    maximum = max(v for _, v in pairs)
    return "".join(
        f'<div class="lane bar"><span class="name">{label}</span>{_track(0, value, maximum, color)}'
        f'<small>{_fmt(value, " s")}</small></div>' for label, value in pairs)


def _timeline(timeline, row):
    groups = {"turn": [], "module": [], "stage": [], "test": []}
    maximum = _number(row.get("elapsed_s")) or 0
    spans = timeline.get("spans")
    for s in spans if isinstance(spans, list) else ():
        if not isinstance(s, dict):
            continue
        kind = s.get("kind")
        start, end = _number(s.get("start_s")), _number(s.get("end_s"))
        if start is None or end is None or end < start:
            continue
        color = kind
        if kind == "turn":
            color = s.get("role")
            label = _label(_ROLES, color)
        elif kind == "stage":
            label = _label(_STAGES, s.get("stage"))
        elif kind in ("module", "prepare", "integrate"):
            label = {"module": "Module · 模块", "prepare": "Prepare · 准备",
                     "integrate": "Integrate · 集成"}[kind]
            kind = "module"
        elif kind == "test":
            scope = _label(_SCOPES, s.get("scope"))
            label = (scope if scope != "—" else "Test · 测试") + " " + _fmt(s.get("group"))
            if "attempt" in s:
                label += " · ×" + _fmt(s["attempt"])
        else:
            continue
        if label == "—":
            continue
        if "module" in s:
            label += " / " + _module(s["module"])
        if "wave" in s:
            label += " · W" + _fmt(s["wave"])
        maximum = max(maximum, end)
        groups[kind].append((start, end, color, label, s.get("ok")))

    html = '<section><h2>Execution timeline · 执行时间线</h2>'
    phases = _mapping(row.get("phase_s"))
    if any(key in phases for key in _PHASES):
        expanded = "" if any(groups.values()) else " open"
        html += f'<details{expanded}><summary>Journal phases · 日志阶段耗时</summary>'
        html += _bars(((f"{k} · {v}", phases.get(k)) for k, v in _PHASES.items()), "stage")
        html += "</details>"
    if not any(groups.values()):
        return html + '<p>— No matched intervals · 暂无可配对的时间记录</p></section>'
    html += ('<p>Seconds from start. Rows can overlap. · 时间从批次开始计算，单位为秒，各行可重叠。</p>')
    ticks = "".join(f"<span>{_fmt(maximum*i/4)}</span>" for i in range(5))
    ruler = (f'<div class="lane axis"><small>Activity · 活动</small><div class="ticks">{ticks}</div>'
             '<small>Duration · 用时</small></div>')
    for kind, title in (("turn", "Agent turns · 会话调用"), ("module", "Module work · 模块执行"),
                        ("stage", "Stages · 研发阶段"), ("test", "Tests · 测试")):
        items = groups[kind]
        if not items:
            continue
        opened = " open" if kind == "turn" or kind == "stage" else ""
        html += f"<details{opened}><summary>{title} · {len(items)}</summary>" + ruler
        for start, end, color, label, ok in sorted(items, key=lambda item: item[0]):
            status = '<b class="bad">Failed · 失败</b> ' if ok is False else ""
            html += (f'<div class="lane"><div class="name">{status}{label}'
                     f'<br><small>{_fmt(start)} – {_fmt(end)} s</small></div>'
                     + _track(start, end, maximum, color, ok is False)
                     + f'<small>{_fmt(end-start, " s")}</small></div>')
        html += "</details>"
    return html + "</section>"


def _diagnostics(row):
    concurrency = _metrics(row)
    sched, quality, usage = (_mapping(row.get(k)) for k in ("scheduling", "quality", "usage"))
    hist = _mapping(concurrency.get("histogram_s"))
    wait = _mapping(sched.get("wait_s"))
    queue = _mapping(sched.get("queue_s"))
    result = ('<div class="pair"><section><h2>Concurrent workers · 并发分布</h2>'
              '<p>Time at each worker count in the development window. · 开发窗口内各并发数的持续时间。</p>')
    result += _bars(((f"{n} active · {n} 路", hist.get(str(n))) for n in range(9)), "worker")
    result += (f'<p>Window · 开发窗口 {_fmt(concurrency.get("worker_window_s"), " s")}　'
               f'Overlap · 重叠 {_fmt(concurrency.get("overlap_s"), " s")}　'
               f'Agent time · 累计 {_fmt(concurrency.get("agent_s"), " s")}</p></section>'
               '<section><h2>Scheduling waits · 调度等待</h2>')
    result += _bars(((label, wait.get(key)) for key, label in _WAITS.items()), "repair")
    if queue:
        result += '<details><summary>Queue by module · 各模块排队时间</summary>'
        result += _bars(((_module(k), v) for k, v in queue.items()), "module") + "</details>"
    result += '</section></div><div class="trio">'
    result += _facts("Quality · 质量", (
        ("Tests passed · 测试通过", _fmt(quality.get("tests_passed"))),
        ("Tests failed · 测试失败", _fmt(quality.get("tests_failed"))),
        ("Last passing suite · 最近通过组数", _fmt(quality.get("candidate_groups"))),
        ("First tests · 首轮测试", _pass(quality.get("first_test_pass"))),
        ("First review · 首次审核", _pass(quality.get("first_review_pass"))),
        ("Reviews · 审核轮次", _fmt(quality.get("reviews"))),
        ("Repairs · 返修", _fmt(quality.get("repairs", row.get("repairs")))),
        ("Repair time · 返修用时", _fmt(quality.get("repair_s"), " s")),
        ("Changed files · 改动文件", _fmt(quality.get("changed_files"))),
        ("Recoveries · 恢复次数", _fmt(row.get("recovery_count")))))
    result += _facts("Capacity · 资源", (
        ("Modules / waves · 模块 / 轮次", _fmt(row.get("modules")) + " / " + _fmt(row.get("waves"))),
        ("Graph width · 最大反链宽度", _fmt(sched.get("max_width"))),
        ("Dependency edges · 依赖边数", _fmt(sched.get("edges"))),
        ("Widest wave · 最宽调度轮", _fmt(row.get("max_ready"))),
        ("Peak slots · 峰值槽位", _fmt(sched.get("peak_slots"))),
        ("Critical path · 关键路径", _fmt(sched.get("critical_path_s"), " s")),
        ("Utilization · 并发利用率", _ratio(concurrency.get("utilization"))),
        ("Peak / wave limit · 峰值占轮次上限", _ratio(sched.get("peak_vs_wave_limit"))),
        ("Overlap / batch · 重叠占全程", _ratio(concurrency.get("batch_overlap_ratio"))),
        ("Peak CPU · 峰值", _fmt(sched.get("cpu_peak_percent"), "%")),
        ("Min free RAM · 最低可用内存", _fmt(sched.get("min_free_mib"), " MiB"))))
    result += _facts("Usage · 用量", (
        ("Sessions · 会话", _fmt(row.get("sessions"))),
        ("Turns · 调用", _fmt(row.get("turns"))),
        ("Failed turns · 失败调用", _fmt(quality.get("failed_turns"))),
        ("Prompt bytes · 提示字节数", _fmt(usage.get("prompt_bytes"))),
        ("Reported turns · 有用量记录", _fmt(usage.get("reported_turns"))),
        ("Input tokens · 输入", _fmt(usage.get("input_tokens"))),
        ("Cached input · 缓存输入", _fmt(usage.get("cached_input_tokens"))),
        ("Output tokens · 输出", _fmt(usage.get("output_tokens"))),
        ("Reasoning output · 推理输出", _fmt(usage.get("reasoning_output_tokens")))))
    return result + ('</div><p>Usage covers reported calls only. Cached and reasoning counts may be subsets. '
                     '· 用量仅覆盖已上报的调用，缓存和推理数可能已包含在输入和输出中。</p>')


def _completed_elapsed(row):
    return _number(row.get("elapsed_s")) if row.get("status") == "complete" else None


def _average(row):
    return _number(_metrics(row).get("avg_workers"))


def _sample(rows, fn, suffix=""):
    values = [n for r in rows if (n := fn(r)) is not None]
    return f'{_fmt(median(values), suffix)} <small>n={len(values)}</small>' if values else "—"


def _rate(rows, field):
    flags = [_mapping(row.get("quality")).get(field) for row in rows]
    known = [v for v in flags if type(v) is bool]
    return f'{_ratio(sum(known)/len(known))} <small>{sum(known)}/{len(known)}</small>' if known else "—"


def _table(label, columns, records):
    headings = "".join(f'<th scope="col">{name}</th>' for name in columns)
    body = []
    for name, *values in records:
        cells = "".join(f"<td>{v}</td>" for v in values)
        body.append(f'<tr><th scope="row">{name}</th>{cells}</tr>')
    return (f'<div class="scroll" role="region" tabindex="0" aria-label="{label}">'
            f'<table aria-label="{label}"><thead><tr>{headings}</tr></thead>'
            '<tbody>' + "".join(body) + "</tbody></table></div>")


def _observed(row, key):
    return _mapping(row.get(key)) if row.get("coverage") == "full" else {}


def _delivery(row):
    modules = _observed(row, "module_metrics")
    early = _observed(row, "early_tests")
    base = _observed(row, "reconciliations")
    ci = _observed(row, "ci")
    result = ""
    if modules:
        def module_row(name, m):
            return (_module(name), _pass(m.get("completed")), _pass(m.get("integrated")),
                    _fmt(m.get("tests_passed")), _fmt(m.get("tests_failed")),
                    _fmt(m.get("worker_s"), " s"), _fmt(m.get("module_s"), " s"),
                    _fmt(m.get("prompt_bytes")), _fmt(m.get("input_tokens")),
                    _fmt(m.get("cached_input_tokens")), _fmt(m.get("output_tokens")),
                    _fmt(m.get("reasoning_output_tokens")),
                    _fmt(m.get("reported_turns")) + "/" + _fmt(m.get("turns")))

        result += ('<section><h2>Module work and usage · 模块产出与用量</h2>'
                   '<p>Worker time is part of module time. Cached input and reasoning output '
                   'are shown separately within token totals. · 开发调用耗时计入模块耗时。'
                   '缓存输入和推理输出是对应总量中的分项。</p>')
        result += _table("Modules · 模块", (
            "Module<br>模块", "Completed<br>完成", "Integrated<br>已集成",
            "Passed<br>测试通过", "Failed<br>测试失败", "Worker<br>开发耗时", "Module<br>模块耗时",
            "Prompt bytes<br>提示字节", "Input<br>输入", "Cached<br>缓存输入", "Output<br>输出",
            "Reasoning<br>推理输出", "Reported / turns<br>已上报 / 调用"),
            (module_row(k, _mapping(v)) for k, v in modules.items())) + "</section>"
    if early or base:
        result += '<div class="pair">'
        result += _facts("Early tests · 早期测试", (
            ("Passed · 已通过", _fmt(early.get("passed"))),
            ("Failed · 未通过", _fmt(early.get("failed"))),
            ("Cumulative duration · 累计用时", _fmt(early.get("elapsed_s"), " s"))))
        result += _facts("Base reconciliation · 基线调整", (
            ("Completed / attempts · 成功 / 尝试",
             _fmt(base.get("count")) + " / " + _fmt(base.get("attempts"))),
            ("Changes · 累计改动数", _fmt(base.get("changed"))),
            ("Cumulative duration · 累计用时", _fmt(base.get("elapsed_s"), " s"))))
        result += "</div>"
    if ci:
        def ci_row(label, group):
            def timing(field):
                return (_fmt(group.get(field + "_s"), " s") + "<small>n="
                        + _fmt(group.get(field + "_samples")) + "</small>")
            return (label, _fmt(group.get("attempts")), _fmt(group.get("success")),
                    _fmt(group.get("failed")), _fmt(group.get("pending")),
                    timing("queue"), timing("execution"))

        events = _mapping(ci.get("by_event"))
        result += ('<section><h2>CI queue and execution · CI 排队与执行</h2>'
                   '<p>Each run attempt counts once. Totals sum available durations across attempts '
                   'that may overlap. · 每次运行尝试仅计一次。累计已知用时，多个尝试可能并行。</p>')
        result += _table("CI", ("Event<br>事件", "Attempts<br>尝试", "Passed<br>成功",
                                "Failed<br>失败", "Pending<br>未完成", "Queue<br>排队",
                                "Execution<br>执行"), [
            ci_row("Push · 推送", _mapping(events.get("push"))),
            ci_row("PR · 拉取请求", _mapping(events.get("pull_request"))),
            ci_row("Total · 合计", ci),
        ]) + "</section>"
    return result


def _comparison(label, grouped):
    def summarize(name, rows):
        complete = sum(row.get("status") == "complete" for row in rows)
        full = sum(row.get("coverage") == "full" for row in rows)
        return (name, f"{complete}/{len(rows)}", f"{full}/{len(rows)}",
                _sample(rows, _completed_elapsed, " s"), _sample(rows, _average),
                _sample(rows, lambda r: _number(_metrics(r).get("overlap_s")), " s"),
                _rate(rows, "first_test_pass"), _rate(rows, "first_review_pass"))
    return _table(label, (label, "Completed<br>完成", "Full data<br>完整覆盖", "Time<br>耗时",
                          "Workers<br>平均并发", "Overlap<br>重叠时长",
                          "First tests<br>首测通过率", "First review<br>首审通过率"),
                  (summarize(name, rows) for name, rows in grouped))


def _plot(rows, title, fn, color, suffix=""):
    values = [fn(row) for row in rows]
    maximum = max((v for v in values if v is not None), default=0)
    result = f'<section><h3>{title}</h3><div class="plot {color}">'
    for row, val in zip(rows, values):
        name = _batch(row) + " · " + _fmt(val, suffix)
        if val is None:
            result += f'<i class="gap" role="img" aria-label="{name}" title="{name}"></i>'
        else:
            height = 100 * val / maximum if maximum else 0
            result += (f'<i role="img" aria-label="{name}" title="{name}" '
                       f'style="height:{height:.4f}%"></i>')
    return (result + f'</div><div class="ticks"><span>{_batch(rows[0])}</span>'
            f'<span>Max · 最高 {_fmt(maximum, suffix) if any(v is not None for v in values) else "—"}</span>'
            f'<span>{_batch(rows[-1])}</span></div></section>')


def _trends(rows):
    if not rows:
        return '<section><h2>Trends · 趋势</h2><p>No batches recorded · 暂无批次记录</p></section>'
    recent = rows[-30:]
    return ('<div class="pair">'
            + _plot(recent, "Elapsed · 完成批次耗时", _completed_elapsed, "worker", " s")
            + _plot(recent, "Mean workers · 批次平均并发", _average, "reviewer")
            + '</div><section><h2>Recent trends · 近期趋势</h2>'
              '<p>Up to 30 batches, oldest first. Hatching marks missing observations. '
              '· 图表按批次顺序展示最近 30 批，斜纹表示缺失。</p>'
            + _comparison("Window · 窗口", [(f"Last {n} · 近 {n} 批", rows[-n:]) for n in (10, 30)])
            + '<p>Time, mean workers and overlap show medians. Time uses completed batches. '
              'Concurrency uses full coverage. Pass rates count known outcomes only. '
              '· 耗时取已完成批次的中位数，平均并发和重叠时长取完整记录的中位数，通过率仅统计有结果的批次。</p></section>')


def _warning(rows):
    notices = []
    if any(r.get("coverage") != "full" for r in rows):
        notices.append("Partial, legacy or unknown coverage. Missing intervals cannot establish concurrency. "
                       "· 含部分、旧版或覆盖未知的记录，无法据此推算完整并发。")
    if any(r.get("mode") in ("live", "scripted") for r in rows):
        notices.append("Trials use local Git and simulated CI. · 试跑使用本地 Git 和模拟 CI。")
    return "".join(f'<p class="notice">{msg}</p>' for msg in notices)


def render(summary: dict, timeline: dict, rows: list[dict]) -> str:
    row = summary
    c = _metrics(row)
    started = _number(row.get("started"), 253402300799)
    meta = "BatchRelay " + _ver(row.get("version")) + " · Codex " + _ver(row.get("codex_version"))
    if started is not None:
        meta += " · " + datetime.fromtimestamp(started, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    chips = "".join(f'<span class="{"good" if row.get(key) == success else "warn"}">'
                    f'{_label(labels, row.get(key))}</span>' for key, labels, success in (
                        ("status", _STATUS, "complete"), ("coverage", _COVERAGE, "full"),
                        ("mode", _MODE, "production")))
    output = _stats((
        ("Elapsed · 批次耗时", _fmt(row.get("elapsed_s"), " s")),
        ("Peak / limit · 峰值 / 上限", _fmt(c.get("peak_workers")) + " / " + _fmt(row.get("pool_limit"))),
        ("Mean workers · 平均并发", _fmt(c.get("avg_workers"))),
        ("Overlap · 重叠时间占比", _ratio(c.get("overlap_ratio")))))
    output += _warning([row])
    if _number(c.get("peak_workers")) is None and _number(row.get("recorded_peak_workers")) is not None:
        output += (f'<p class="notice">Journal peak · 日志记录峰值 {_fmt(row["recorded_peak_workers"])}. '
                   'Event-based peak unavailable. · 无法从事件区间核验该峰值。</p>')
    output += _timeline(timeline, row) + _diagnostics(row) + _delivery(row)
    # Rebuilding old reports may supply later batches from the same project.
    if _number(row.get("batch")) is not None:
        rows = [r for r in rows if _number(r.get("batch"), row["batch"]) is not None]
    output += _trends(rows)
    return _page("Batch " + _batch(row) + " · 批次报告", meta, chips, output)


def render_history(rows: list[dict]) -> str:
    """Compare only available observations, preserving unknown observations in the ledger."""
    output = _warning(rows) + _trends(rows)
    if rows:
        versions = defaultdict(list)
        records = []
        for row in rows:
            version = _ver(row.get("version")) + '<small>Codex ' + _ver(row.get("codex_version")) + '</small>'
            mode = _label(_MODE, row.get("mode"))
            versions[version + f"<small>{mode}</small>"].append(row)
            quality = _mapping(row.get("quality"))
            status = _label(_STATUS, row.get("status"))
            coverage = _label(_COVERAGE, row.get("coverage"))
            ci = _observed(row, "ci")
            records.append((_batch(row), version, mode, f'{status}<small>{coverage}</small>',
                            _fmt(row.get("elapsed_s"), " s"), _fmt(_metrics(row).get("peak_workers")),
                            _fmt(_average(row)), _fmt(_metrics(row).get("overlap_s"), " s"),
                            _ratio(_metrics(row).get("utilization")),
                            _pass(quality.get("first_test_pass")), _pass(quality.get("first_review_pass")),
                            _fmt(row.get("repairs")),
                            _fmt(_observed(row, "early_tests").get("failed")),
                            _fmt(_observed(row, "reconciliations").get("count")),
                            _fmt(ci.get("queue_s"), " s"), _fmt(ci.get("execution_s"), " s")))
        output += ('<section><h2>Version comparison · 版本对比</h2>'
                   + _comparison("BatchRelay / Codex", versions.items())
                   + '</section><section><h2>Batch history · 批次明细</h2>'
                   + _table("Batch history · 批次明细", ("Batch<br>批次", "Version<br>版本", "Mode<br>模式",
                            "Status<br>状态", "Time<br>耗时", "Peak<br>峰值", "Mean<br>平均",
                            "Overlap<br>重叠用时", "Utilization<br>利用率", "First test<br>首测", "First review<br>首审",
                            "Repairs<br>返修", "Early failures<br>早测失败",
                            "Reconciled<br>基线调整", "CI queue sum<br>已知排队用时",
                            "CI execution sum<br>已知执行用时"), records) + '</section>')
    return _page("Project history · 项目历史", "BatchRelay · Engineering metrics · 研发指标",
                 f"<span>{len(rows)} batches · 共 {len(rows)} 批</span>", output)
