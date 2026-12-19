"""Bounded GET retries and read-only reconciliation. All responses are local."""
from datetime import datetime, timezone
from email.utils import format_datetime
import json
import subprocess
import sys
import unittest
from unittest.mock import Mock, call, patch

from batchrelay.github import GitHub, TerminalGitHubError

if __package__:
    from .test_github import OTHER, SHA, SLUG, branch, collection, job, pr, run
else:
    from test_github import OTHER, SHA, SLUG, branch, collection, job, pr, run


def response(status=200, data=None, headers=()):
    head = "\r\n".join([f"HTTP/2 {status}", *headers]) + "\r\n\r\n"
    body = json.dumps({} if data is None else data)
    return (head + body + f"\n{status}").encode()


def curl(code=0, **params):
    data = response(**params) if not code else b"private transport output"
    return subprocess.CompletedProcess([], code, stdout=data)


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.gh = GitHub(SLUG, "main")
        self.gh._token = "fake-secret"
        self.sleep = self.enterContext(patch("batchrelay.github.time.sleep"))
        self.enterContext(patch("batchrelay.github.random.uniform", return_value=.75))
        self.proc = self.enterContext(patch("batchrelay.github.subprocess.run"))

    def get(self):
        return self.gh._request("GET", "actions/runs")

    def test_read_replays_only_transient_connect_and_http_errors(self):
        for item in (curl(7), curl(28), curl(35), curl(52), curl(56), curl(92),
                     subprocess.TimeoutExpired(["hidden"], 50),
                     *(curl(status=s) for s in (408, 500, 502, 503, 504))):
            with self.subTest(item=item):
                self.proc.reset_mock()
                self.sleep.reset_mock()
                self.proc.side_effect = [item, curl(52), curl(data={"ok": True})]
                self.assertEqual(self.get(), {"ok": True})
                self.assertEqual(self.proc.call_count, 3)
                self.assertEqual(self.sleep.call_args_list, [call(.75), call(1), call(.5)])
                for args, kwargs in self.proc.call_args_list:
                    self.assertNotIn("fake-secret", str(args))
                    self.assertNotIn("-L", args[0])
                    self.assertIn(b"fake-secret", kwargs["input"])
                    self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)

    def test_real_child_failures_then_success_without_network(self):
        # Exercise the transport's private cwd, stdin-only credentials and actual return codes.
        from subprocess import Popen

        statuses = iter((35, 52, 0))

        def child(args, **kw):
            self.assertEqual(args[1], "-q")
            rc = next(statuses)
            code = ("import sys; assert b'fake-secret' in sys.stdin.buffer.read(); "
                    "sys.stdout.buffer.write(" + repr(response()) + "); sys.exit(" + str(rc) + ")")
            with Popen([sys.executable, "-I", "-B", "-c", code], cwd=kw["cwd"], env=kw["env"],
                       stdin=subprocess.PIPE, stdout=kw["stdout"], stderr=kw["stderr"]) as proc:
                out, _ = proc.communicate(kw["input"], timeout=kw["timeout"])
                return subprocess.CompletedProcess(args, proc.returncode, out)

        self.proc.side_effect = child
        self.assertEqual(self.get(), {})
        self.assertEqual(self.proc.call_count, 3)

    def test_failures_do_not_leak_or_spin(self):
        for sequence in ([curl(60)], [curl(77)], [curl(status=403)], [curl(status=401)],
                         [curl(status=404)], [curl(status=302)], [curl(52)] * 3,
                         [curl(status=502, data={"error": "private"})] * 3,
                         [OSError("private")],
                         [subprocess.CompletedProcess([], 0, b"private\n200")]):
            with self.subTest(count=len(sequence)):
                self.proc.reset_mock()
                self.proc.side_effect = sequence
                with self.assertRaises(TerminalGitHubError) as exc:
                    self.get()
                self.assertNotRegex(str(exc.exception), "fake-secret|private")
                self.assertEqual(self.proc.call_count, len(sequence))

    def test_no_transport_replay_for_mutations_or_credential_helper(self):
        for method in ("POST", "PATCH", "PUT", "DELETE", "GET"):
            for item in (curl(35), curl(status=429), curl(status=503)):
                self.proc.reset_mock()
                self.proc.side_effect = [item, curl()]
                with self.subTest(method=method), self.assertRaises(RuntimeError):
                    self.gh._request(method, "issues", {"body": "private"})
                self.assertEqual(self.proc.call_count, 1)
        self.gh._token = None
        self.proc.reset_mock()
        self.proc.side_effect = [curl(52), curl()]
        with self.assertRaises(TerminalGitHubError):
            self.get()
        self.assertEqual(self.proc.call_count, 1)
        self.sleep.assert_not_called()

    def test_server_limits_stop_immediate_recovery_but_lost_writes_can_be_reconciled(self):
        for method in ("POST", "PATCH", "PUT"):
            for item in (curl(status=429), curl(status=403),
                         curl(status=503, headers=["Retry-After: 70"])):
                self.proc.side_effect = [item]
                with self.subTest(method=method), self.assertRaises(TerminalGitHubError):
                    self.gh._request(method, "issues", {"body": "private"})
            for item in (curl(52), curl(status=502)):
                self.proc.side_effect = [item]
                with self.assertRaises(RuntimeError) as exc:
                    self.gh._request(method, "issues", {"body": "private"})
                self.assertNotIsInstance(exc.exception, TerminalGitHubError)
        self.sleep.assert_not_called()

    @patch("batchrelay.github.time.time", return_value=1609459200)
    def test_apply_retry_after_and_reset_without_capping_server_wait(self, clock):
        date = format_datetime(datetime.fromtimestamp(clock() + 10, timezone.utc), usegmt=True)
        for status, headers, expected in [
                (503, ["Retry-After: 3"], 3),
                (429, [f"Retry-After: {date}"], 10),
                (429, [], 60),
                (403, ["retry-after: 2"], 2),
                (403, ["X-RateLimit-Remaining: 0", "x-ratelimit-reset: 1609459206"], 6),
                (429, ["Retry-After: 2", "X-RateLimit-Remaining: 0",
                       "X-RateLimit-Reset: 1609459204"], 4)]:
            with self.subTest(status=status, headers=headers):
                self.sleep.reset_mock()
                self.proc.side_effect = [curl(status=status, headers=headers), curl()]
                self.assertEqual(self.get(), {})
                self.assertEqual(self.sleep.call_args_list, [call(1)] * expected)
        for headers in (["retry-after: 61"], ["Retry-After: -1"], ["Retry-After: 1.5"],
                        ["Retry-After: 1", "retry-after: 2"], ["Retry-After: unknown"],
                        ["X-RateLimit-Remaining: 0", "X-RateLimit-Reset: 1609459261"]):
            self.sleep.reset_mock()
            self.proc.side_effect = [curl(status=429, headers=headers), curl()]
            with self.subTest(headers=headers), self.assertRaises(TerminalGitHubError):
                self.get()
            self.sleep.assert_not_called()

    def test_interim_headers_and_body_cannot_inject_hints(self):
        self.proc.side_effect = [subprocess.CompletedProcess([], 0,
            b"HTTP/1.1 100 Continue\r\nRetry-After: 3\r\n\r\n" +
            response(403, {"private": "Retry-After: 1"})), curl()]
        with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
            self.get()
        self.assertEqual(self.proc.call_count, 1)

    def test_stop_before_send_and_during_delay(self):
        self.gh.check = Mock(side_effect=RuntimeError("halt"))
        with self.assertRaisesRegex(RuntimeError, "halt"):
            self.get()
        self.proc.assert_not_called()
        self.gh.check = Mock(side_effect=[None, None, RuntimeError("deadline")])
        self.proc.side_effect = [curl(status=429), curl()]
        with self.assertRaisesRegex(RuntimeError, "deadline"):
            self.get()
        self.assertEqual(self.proc.call_count, 1)
        self.sleep.assert_called_once_with(1)
        self.gh.check = Mock(side_effect=[None, RuntimeError("late response")])
        with self.assertRaisesRegex(RuntimeError, "late response"):
            self.get()

    @patch("batchrelay.github._CI_REQUESTS", 3)
    def test_poll_budget_covers_pr_identity_and_every_retry(self):
        runs = collection([run(event="pull_request", head_branch="feature")])
        self.proc.side_effect = [curl(52), curl(data=pr()), curl(data=runs)]
        with self.assertRaisesRegex(TerminalGitHubError, "budget"):
            self.gh.ci(SHA, "pull_request", ["ci.yml"], "feature", 7)
        self.assertEqual(self.proc.call_count, 3)
        self.assertNotIn(SHA, self.gh.links)
        self.proc.side_effect = [curl(data=collection([run()])), curl(35),
                                 curl(data=collection([job()], "jobs"))]
        self.assertTrue(self.gh.ci(SHA, "push", ["ci.yml"], "main"))
        self.proc.side_effect = [curl(35), curl(35), curl(data=collection([run()]))]
        with self.assertRaisesRegex(RuntimeError, "budget"):
            self.gh.ci(SHA, "push", ["ci.yml"], "main")
        self.assertNotIn(SHA, self.gh.links)
        self.proc.side_effect = [curl(35), curl()]
        self.assertEqual(self.get(), {})


class RecoveryLookupTests(unittest.TestCase):
    def setUp(self):
        self.gh = GitHub(SLUG, "main")
        self.request = self.gh._request = Mock()
        self.issue = dict(id=31, number=10, state="open", user={"id": 8}, title="title",
                          body="recorded\nbody", repository_url=f"https://api.github.com/repos/{SLUG}")
        self.pull = pr(user={"id": 8}, title="title", body="recorded\nbody")

    def lookup(self, kind):
        if kind == "issues":
            return self.gh.find_issue("title", "recorded\nbody")
        return self.gh.find_pull("feature", SHA, OTHER, "title", "recorded\nbody")

    def test_lost_comment_response_only_allows_exact_confirmation(self):
        comment = {"id": 23, "user": {"id": 8}, "body": "handover"}
        self.request.side_effect = [{"id": 8}, [], RuntimeError("response lost"), [],
                                    [dict(comment, body="handover "), dict(comment, id=24, user={"id": 9})],
                                    [comment, dict(comment, id=24)], [comment]]
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            self.gh.comment_once(7, "handover")
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "Unknown comment"):
                self.gh.comment_once(7, "handover", confirm_only=True)
        with self.assertRaisesRegex(RuntimeError, "Ambiguous"):
            self.gh.comment_once(7, "handover", confirm_only=True)
        self.gh.comment_once(7, "handover", confirm_only=True)
        self.assertEqual([c for c in self.request.call_args_list if c.args[0] != "GET"],
                         [call("POST", "issues/7/comments", {"body": "handover"})])

    def test_lost_close_response_cannot_repeat_patch(self):
        closed = dict(self.issue, state="closed")
        self.request.side_effect = [{"id": 8}, self.issue, RuntimeError("response lost"),
                                    self.issue, closed, closed]
        with self.assertRaisesRegex(RuntimeError, "response lost"):
            self.gh.close(10)
        with self.assertRaisesRegex(RuntimeError, "Unknown issue close"):
            self.gh.close(10, confirm_only=True)
        self.gh.close(10, confirm_only=True)
        self.gh.close(10)
        self.assertEqual([c for c in self.request.call_args_list if c.args[0] != "GET"],
                         [call("PATCH", "issues/10", {"state": "closed"})])

    def test_close_rejects_wrong_identity_pr_and_unknown_state_before_write(self):
        self.gh._actor_id = 8
        for change in ({"user": None}, {"user": {"id": 9}}, {"number": 3}, {"id": True},
                       {"repository_url": "https://api.github.com/repos/other/project"},
                       {"state": "pending"}, {"state": None}, {"pull_request": {}}):
            self.request.return_value = self.issue | change
            for confirm in (False, True):
                with self.subTest(change=change, confirm=confirm), self.assertRaises(RuntimeError):
                    self.gh.close(10, confirm_only=confirm)
        self.assertTrue(all(c == call("GET", "issues/10") for c in self.request.call_args_list))

    def test_close_requires_the_same_issue_in_patch_confirmation(self):
        self.gh._actor_id = 8
        for change in ({"id": 33}, {"number": 9}, {"user": {"id": 7}}, {"state": "open"}):
            self.request.side_effect = [self.issue, dict(self.issue, state="closed") | change]
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.gh.close(10)

    def test_exact_unique_match_reverified_and_no_write_on_absence(self):
        unrelated = [dict(id=i, number=i, title="other") for i in range(100, 200)]
        self.request.side_effect = [{"id": 8}, unrelated, [self.pull], self.pull,
                                    [dict(self.issue, id=3, pull_request={}), self.issue], self.issue,
                                    [], []]
        self.assertEqual(self.lookup("pulls"), 7)
        self.assertEqual(self.lookup("issues"), 10)
        self.assertIsNone(self.lookup("issues"))
        self.assertIsNone(self.lookup("pulls"))
        self.assertIn(call("GET", "pulls/7"), self.request.call_args_list)
        self.assertIn(call("GET", "issues/10"), self.request.call_args_list)
        self.assertTrue(all(args[0] == "GET" for args, _ in self.request.call_args_list))

    def test_reject_changed_owner_body_identity_closed_draft_and_fork(self):
        self.gh._actor_id = 8
        for kind, original in [("issues", self.issue), ("pulls", self.pull)]:
            changes = [{"state": "closed"}, {"title": "wrong"}, {"body": "changed"},
                       {"user": {"id": 9}}, {"user": {"id": True}}, {"id": 9}, {"number": 5}]
            if kind == "pulls":
                changes += [{"head": branch("foreign")}, {"base": branch("other", OTHER)},
                            {"head": branch("feature", OTHER)}, {"base": branch("main", SHA)},
                            {"head": branch("feature") | {"repo": {"full_name": "fork/repo"}}},
                            {"base": None}, {"draft": True}, {"merged_at": "yesterday"}]
            else:
                changes += [{"repository_url": "https://api.github.com/repos/foreign/project"},
                            {"pull_request": {}}]
            for change in changes:
                self.request.side_effect = [[original], original | change]
                with self.subTest(kind=kind, change=change), self.assertRaises(RuntimeError):
                    self.lookup(kind)
            for other in (original | {"id": 77}, original | {"id": 78, "body": "changed"}):
                self.request.side_effect = [[original, other]]
                with self.assertRaisesRegex(RuntimeError, "Ambiguous"):
                    self.lookup(kind)
        self.assertTrue(all(args[0] == "GET" for args, _ in self.request.call_args_list))
