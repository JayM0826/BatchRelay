"""Standalone HTML reports must not become an alternate channel for private data."""
from html.parser import HTMLParser
import unittest

from batchrelay.reports import render, render_history


def sample(batch=1):
    return dict(batch=batch, version="0.3.0", codex_version="1.2.3", mode="production",
                started=1750000000, status="complete", coverage="full", elapsed_s=100,
                pool_limit=4, waves=1, modules=2, max_ready=2, sessions=4, turns=5, repairs=0,
                recovery_count=0, concurrency=dict(peak_workers=2, overlap_ratio=.6,
                    overlap_s=30, agent_s=80, utilization=.4, worker_window_s=50,
                    histogram_s={"0": 0, "1": 20, "2": 30}, avg_workers=1.6),
                scheduling=dict(wait_s={"cpu": 1.25}, queue_s={"titles": 1.73}, peak_slots=2,
                                cpu_peak_percent=87.6, min_free_mib=700, critical_path_s=43, max_width=2),
                quality=dict(tests_passed=5, tests_failed=0, first_test_pass=True,
                             first_review_pass=True, reviews=1, changed_files=6),
                usage=dict(input_tokens=10234, output_tokens=700, reported_turns=5,
                           cached_input_tokens=500, reasoning_output_tokens=40))


def timeline():
    return {"spans": [
        dict(kind="turn", role="integrator", start_s=0, end_s=5, ok=True),
        dict(kind="module", wave=1, module="titles", start_s=5, end_s=54, ok=True),
        dict(kind="prepare", wave=1, module="titles", start_s=5, end_s=9, ok=True),
        dict(kind="turn", role="worker", module="titles", start_s=10, end_s=50, ok=True),
        dict(kind="turn", role="worker", module="labels", start_s=20, end_s=60, ok=True),
        dict(kind="integrate", wave=1, module="titles", start_s=63, end_s=64, ok=True),
        dict(kind="test", group=1, start_s=65, end_s=71, ok=True),
        dict(kind="stage", stage="review", start_s=71, end_s=89, ok=True),
        dict(kind="turn", role="reviewer", start_s=72, end_s=88, ok=True),
        dict(kind="stage", stage="merge", start_s=90, end_s=96, ok=True),
    ]}


class Inspector(HTMLParser):
    def handle_starttag(self, tag, attrs):
        if tag in ("script", "link", "iframe", "object", "embed", "img", "form"):
            raise AssertionError(tag)
        for key, value in attrs:
            if key.startswith("on") or key in ("src", "href"):
                raise AssertionError(key)


class ReportTests(unittest.TestCase):
    def test_bilingual_offline_timeline_roles_geometry_and_metrics(self):
        row, data = sample(), timeline()
        data["spans"].append(dict(kind="turn", role="repair", start_s=63, end_s=64, ok=False))
        page = render(row, data, [row])
        Inspector().feed(page)
        for text in ("Batch #001", "批次报告", "执行时间线", "viewport", "@media", "default-src 'none'",
                     "titles", "labels", "left:10.00000%;width:40.00000%", "Failed · 失败",
                     "1.25 s", "1.73 s", "10,234", "87.6%", "700 MiB", "60.0%", "1.6", "40.0%"):
            self.assertIn(text, page)
        for role in ("worker", "integrator", "reviewer", "module", "prepare", "integrate", "stage", "test"):
            self.assertIn(f'<i class="{role}"', page)

    def test_never_interpolate_hostile_or_private_fields_into_content_or_style(self):
        attack = '"><img src=x onerror=bad()><script>magic123</script>'
        row = {k: attack for k in sample()}
        row.update(coverage="full", concurrency=dict(histogram_s={"1": attack}, peak_workers=attack),
                   usage={"input_tokens": attack}, phase_s={attack: 5}, quality={"first_test_pass": attack},
                   scheduling=dict(wait_s={attack: 123}, queue_s={attack: 1}), error="raw123",
                   command="raw456", session_id="raw789", prompt="raw101")
        hidden = [attack, "ghp_fakeabc", "session-tid", "sk-abc", "private-key",
                  "00000000-0000-0000-0000-000000000001", r"C:\private\file"]
        spans = [dict(kind="turn", role="worker", start_s=0, end_s=1, module=key) for key in hidden]
        spans.extend((dict(kind="stage", stage=attack, start_s=0, end_s=1),
                      dict(kind="turn", role=attack, start_s=0, end_s=1),
                      dict(kind="turn", role="worker", start_s=attack, end_s=5)))
        for page in (render(row, {"spans": spans}, [row]), render_history([row])):
            Inspector().feed(page)
            for private in hidden + ["magic123", "raw123", "raw456", "raw789", "raw101"]:
                self.assertNotIn(private, page)

    def test_missing_and_partial_coverage_are_distinct_from_zero(self):
        for coverage in ("legacy", "partial", None):
            row = dict(batch=42, elapsed_s=None, version=None, coverage=coverage,
                       status="complete", concurrency={"avg_workers": 3.14}, quality=None)
            for page in (render(row, {}, [row]), render_history([row])):
                self.assertIn('class="notice"', page)
                self.assertIn('class="gap"', page)
                self.assertNotIn("3.14", page)
                self.assertNotIn("0.0%", page)
                self.assertNotIn("None", page)
        row = sample()
        row["concurrency"].update(overlap_ratio=0, avg_workers=None)
        self.assertIn("<strong>0.0%</strong>", render(row, {}, []))

    def test_empty_nonfinite_and_zero_duration(self):
        self.assertIn("暂无批次记录", render_history([]))
        self.assertIn("暂无可配对", render({}, {}, []))
        row = dict(batch=9, elapsed_s=float("inf"), started=float("nan"), coverage="full")
        data = {"spans": [dict(kind="turn", role="developer", start_s=0, end_s=0),
                          dict(kind="turn", role="worker", start_s=50, end_s=4)]}
        page = render(row, data, [row])
        self.assertIn("Developer · 开发", page)
        self.assertNotIn("nan%", page)
        self.assertNotIn("inf%", page)

    def test_journal_fallback_is_labeled_and_never_used_as_measured_peak(self):
        legacy = dict(batch=2, coverage="legacy", recorded_peak_workers=7,
                      phase_s={"revising": 11.75, "private_journal_data": 31},
                      quality={"candidate_groups": 16})
        page = render(legacy, {}, [legacy, sample(3)])
        for part in ("Journal peak · 日志记录峰值 7", "revising · 返修", "11.75 s",
                     "最近通过组数</dt><dd>16</dd>", "Peak / limit · 峰值 / 上限</small><strong>— / —"):
            self.assertIn(part, page)
        self.assertNotIn("private_journal_data", page)
        self.assertNotIn("#003", page)
        self.assertNotIn("Journal peak", render(sample() | {"recorded_peak_workers": 7}, {}, []))
        history = render_history([sample()])
        self.assertIn("Overlap<br>重叠用时", history)
        self.assertIn("<td>30 s</td><td>40.0%</td>", history)

    def test_history_windows_use_known_outcomes_and_completed_times_only(self):
        rows = [sample(i) | {"elapsed_s": i} for i in range(1, 32)]
        rows[-1].update(status="halted", elapsed_s=999, quality={"first_review_pass": False})
        rows[-2].update(quality={"first_test_pass": None}, version="0.4.0")
        rows[-3].update(mode="scripted")
        rows[-4].update(mode="live")
        history = render_history(rows)
        Inspector().feed(history)
        for needle in ("Project history", "版本对比", "0.4.0", "Codex 1.2.3", "Last 10", "Last 30",
                       "26 s <small>n=9", "16 s <small>n=29", "88.9%", "8/9",
                       "Scripted trial", "Live trial", "模拟 CI", 'scope="row"', 'scope="col"'):
            self.assertIn(needle, history)
        self.assertIn("999 s", history)
        self.assertLess(history.index(">#001<"), history.index(">#002<", history.index(">#001<")))
