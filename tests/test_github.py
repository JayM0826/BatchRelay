import json
import unittest
from unittest.mock import Mock, call, patch

from batchrelay.github import GitHub, _credential


SHA = "a" * 40
OTHER = "b" * 40
SLUG = "example/project"
REPO = {"full_name": SLUG}
SUCCESS = {"status": "completed", "conclusion": "success"}


def branch(ref, sha=SHA):
    return {"ref": ref, "sha": sha, "repo": REPO}


def pr(**changes):
    return {"id": 5, "number": 7, "state": "open", "draft": False,
            "head": branch("feature"), "base": branch("main", OTHER),
            "mergeable": True, "mergeable_state": "clean",
            "created_at": "2026-11-02T00:00:00Z", **changes}


def run(**changes):
    return {"id": 42, "run_attempt": 2, "repository": REPO, "head_repository": REPO,
            "head_sha": SHA, "event": "push", "head_branch": "main",
            "path": ".github/workflows/ci.yml", "pull_requests": [],
            "created_at": "2026-11-02T01:00:00Z", **SUCCESS, **changes}


def job(**changes):
    return {"id": 64, "run_id": 42, "run_attempt": 2, "head_sha": SHA, **SUCCESS, **changes}


def collection(items, key="workflow_runs"):
    return {"total_count": len(items), key: items}


class GitHubTests(unittest.TestCase):
    def setUp(self):
        self.gh = GitHub(SLUG, "main", {7: SHA})
        self.request = self.gh._request = Mock()

    def test_ref_and_identity(self):
        self.request.return_value = {"ref": "refs/heads/main",
                                     "object": {"type": "commit", "sha": SHA}}
        self.assertEqual(self.gh.main(), SHA)
        self.request.assert_called_once_with("GET", "git/ref/heads/main")
        self.request.return_value["ref"] = "refs/heads/other"
        with self.assertRaises(RuntimeError):
            self.gh.main()
        for slug, ref in [("owner/..", "main"), ("user/repo?x=1", "main"),
                          (SLUG, "main/../../unsafe"), (SLUG, "refs/heads/main")]:
            with self.subTest(slug=slug, ref=ref), self.assertRaises(RuntimeError):
                GitHub(slug, ref)

    def test_intake_pins_existing_pr_and_allows_own_issue(self):
        own = {"number": 10, "id": 11, "title": "[BatchRelay #6] delivery", "labels": []}
        self.request.side_effect = [[pr(), pr(id=6, number=8)], [own]]
        self.assertEqual(self.gh.blockers(6, own_issue=10, own_pr=8), [])
        self.request.side_effect = [[pr(head=branch("feature", OTHER)),
                                     pr(id=6, number=8, draft=True)], [
            own, dict(own, number=13, id=12, title="[BatchRelay #7] other"),
            {"id": 13, "number": 12, "title": "Bug", "labels": [{"name": "BLOCKER"}]},
        ]]
        self.assertEqual(len(self.gh.blockers(6)), 5)

    def test_pagination_observes_late_and_duplicate_entries(self):
        issues = [dict(id=i, number=i, title="test", labels=[]) for i in range(1, 101)]
        late = {"id": 101, "number": 101, "title": "[BatchRelay #6]", "labels": []}
        self.request.side_effect = [[], issues, [late]]
        self.assertEqual(self.gh.blockers(6), ["Open BatchRelay issue #101"])
        self.request.side_effect = [[], issues, issues[:1]]
        with self.assertRaisesRegex(RuntimeError, "pagination"):
            self.gh.blockers(6)

    def test_issue_pull_comment_and_close(self):
        issue = {"id": 12, "number": 6, "state": "open", "user": {"id": 4},
                 "repository_url": f"https://api.github.com/repos/{SLUG}"}
        self.request.side_effect = [issue, {"number": 7}, {"id": 8}, {"id": 4}, issue,
                                    dict(issue, state="closed")]
        self.assertEqual(self.gh.issue("title", "body"), 6)
        self.assertEqual(self.gh.pull("feature", "title", "body"), 7)
        self.gh.comment(7, "review")
        self.gh.close(6)
        self.assertEqual(self.request.call_args_list, [
            call("POST", "issues", {"title": "title", "body": "body"}),
            call("POST", "pulls", {"title": "title", "body": "body", "head": "feature",
                                   "base": "main"}),
            call("POST", "issues/7/comments", {"body": "review"}),
            call("GET", "/user"),
            call("GET", "issues/6"),
            call("PATCH", "issues/6", {"state": "closed"}),
        ])

    def test_comment_once_requires_same_author_and_exact_body_across_pages(self):
        fakes = [{"id": i, "body": "review", "user": {"id": 8}} for i in range(1, 101)]
        match = {"id": 101, "body": "review", "user": {"id": 7}}
        self.request.side_effect = [{"id": 7}, fakes, [match],
                                    [fakes[0], dict(match, body="review ")], {"id": 200}]
        self.gh.comment_once(7, "review")
        self.assertEqual(self.request.call_args_list, [
            call("GET", "/user"),
            call("GET", "issues/7/comments?per_page=100&page=1"),
            call("GET", "issues/7/comments?per_page=100&page=2"),
        ])
        self.gh.comment_once(7, "review")
        self.request.assert_called_with("POST", "issues/7/comments", {"body": "review"})
        self.assertEqual(self.request.call_count, 5)

    def test_merge_requires_same_repository_clean_pr_and_current_head(self):
        for change in [{"head": branch("feature", OTHER)}, {"mergeable_state": "blocked"},
                       {"base": branch("other")}, {"draft": True}, {"state": "closed"},
                       {"head": branch("other")}, {"base": branch("main", "c" * 40)},
                       {"head": dict(branch("feature"), repo=None)},
                       {"head": dict(branch("feature"), repo={"full_name": "fork/project"})}]:
            self.request.reset_mock()
            self.request.return_value = pr(**change)
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.gh.merge(7, SHA, OTHER, "feature")
            self.request.assert_called_once_with("GET", "pulls/7")
        self.request.side_effect = [pr(), {"merged": True, "sha": OTHER}]
        self.assertEqual(self.gh.merge(7, SHA, OTHER, "feature"), OTHER)
        self.request.assert_called_with("PUT", "pulls/7/merge", {"sha": SHA, "merge_method": "merge"})

    def push_gate(self, runs, jobs=None):
        self.request.side_effect = [collection(runs),
                                    collection([job()] if jobs is None else jobs, "jobs")]
        return self.gh.ci(SHA, "push", ["ci.yml"], "main")

    def test_actions_requires_matching_scope_and_all_actual_runs(self):
        self.assertTrue(self.push_gate([run()]))
        self.request.assert_called_with("GET", "actions/runs/42/attempts/2/jobs?per_page=100&page=1")
        for changes in [{"head_sha": OTHER}, {"head_repository": {"full_name": "other/repo"}},
                        {"event": "pull_request"}, {"head_branch": "feature"},
                        {"path": "ci.yml"}, {"status": "in_progress"}]:
            with self.subTest(changes=changes):
                self.assertFalse(self.push_gate([run(**changes)]))
        self.assertFalse(self.push_gate([]))
        self.assertFalse(self.push_gate([run(), run(id=43, status="queued", path="another.yml")]))
        with self.assertRaises(RuntimeError):
            self.push_gate([run(), run(id=43, conclusion="failure", path="another.yml")])

    def test_job_must_be_current_and_successful(self):
        self.assertFalse(self.push_gate([run()], []))
        for change in [{"run_attempt": 1}, {"head_sha": OTHER}, {"run_id": 43},
                       {"conclusion": "skipped"}, {"conclusion": "cancelled"}]:
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.push_gate([run()], [job(**change)])

    def test_action_links_are_derived_from_verified_ids_and_scoped_to_current_attempt(self):
        self.assertTrue(self.push_gate([run(html_url="https://untrusted.invalid")]))
        push_url = f"https://github.com/{SLUG}/actions/runs/42"
        pr_url = f"https://github.com/{SLUG}/actions/runs/43"
        self.assertEqual(self.gh.links, {SHA: [push_url]})
        self.request.side_effect = [
            pr(), collection([run(id=43, event="pull_request", head_branch="feature")]),
            collection([job(run_id=43)], "jobs"),
        ]
        self.assertTrue(self.gh.ci(SHA, "pull_request", ["ci.yml"], "feature", 7))
        self.assertEqual(self.gh.links, {SHA: [push_url, pr_url]})
        self.assertFalse(self.push_gate([run(status="in_progress")]))
        self.assertEqual(self.gh.links, {SHA: [pr_url]})
        self.request.side_effect = [pr(), collection([])]
        self.assertFalse(self.gh.ci(SHA, "pull_request", ["ci.yml"], "feature", 7))
        self.assertEqual(self.gh.links, {})

    def test_pr_identity_excludes_wrong_or_stale_runs(self):
        def gate(**change):
            item = run(event="pull_request", head_branch="feature", **change)
            self.request.side_effect = [pr(), collection([item]), collection([job()], "jobs")]
            return self.gh.ci(SHA, "pull_request", ["ci.yml"], "feature", 7)

        self.assertTrue(gate(pull_requests=[pr()]))
        self.assertTrue(gate(pull_requests=[]))
        self.assertFalse(gate(pull_requests=[pr(number=6)]))
        self.assertFalse(gate(pull_requests=[pr(base=branch("main", "c" * 40))]))
        self.assertFalse(gate(created_at="2026-11-01T00:00:00Z"))
        self.request.side_effect = [pr(head=branch("feature", OTHER))]
        with self.assertRaises(RuntimeError):
            self.gh.ci(SHA, "pull_request", ["ci.yml"], "feature", 7)

    @patch("batchrelay.github._invoke")
    def test_transport_hides_credential_and_json_from_argv_and_errors(self, invoke):
        gh = GitHub(SLUG, "main")
        invoke.side_effect = [b"username=test\npassword=dummy_secret\n\n", b'{"number":7}\n201',
                              b"dummy_secret\n302"]
        body = 'Unicode \u4f60\u597d\nheader="trap"\n@token'
        self.assertEqual(gh.issue("subject", body), 7)
        args, config, _ = invoke.call_args.args
        self.assertNotIn("dummy_secret", " ".join(args))
        self.assertNotIn("trap", " ".join(args))
        self.assertEqual(args[1], "-q")
        self.assertNotIn("-L", args)
        self.assertEqual(args[-1], f"https://api.github.com/repos/{SLUG}/issues")
        header, content = config.decode().splitlines()
        self.assertIn("Authorization: Bearer dummy_secret", header)
        self.assertEqual(json.loads(json.loads(content.split(" = ", 1)[1]))["body"], body)
        with self.assertRaisesRegex(RuntimeError, "HTTP 302") as denied:
            gh.main()
        self.assertNotIn("dummy_secret", str(denied.exception))
        self.assertEqual(invoke.call_count, 3)

    @patch("batchrelay.github._invoke", return_value=b'password=bad"config\n')
    def test_credential_cannot_inject_curl_options(self, invoke):
        with self.assertRaises(RuntimeError):
            _credential()
