"""GitHub.com transport and checks. Only the coordinator uses this module."""

import json
import os
import re
import subprocess
import tempfile
from urllib.parse import quote, urlencode


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _number(value):
    _require(type(value) is int and value > 0, "Invalid GitHub object number")
    return value


def _sha(value):
    _require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{40}", value),
             "Invalid GitHub commit")
    return value


def _branch(value):
    _require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", value)
             and ".." not in value and not value.startswith("refs/")
             and all(s and not s.startswith(".") and not s.endswith((".", ".lock"))
                     for s in value.split("/")), "Invalid GitHub branch")
    return value


def _invoke(args, payload, timeout):
    # The candidate checkout must not supply a credential helper or a curl config.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")
           and k.upper() != "SSLKEYLOGFILE"}
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never",
               GIT_CEILING_DIRECTORIES=tempfile.gettempdir())
    try:
        with tempfile.TemporaryDirectory() as cwd:
            p = subprocess.run(args, input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               env=env, cwd=cwd, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("GitHub transport unavailable or timed out") from None
    _require(p.returncode == 0, f"GitHub transport failed ({p.returncode})")
    return p.stdout


def _credential():
    data = _invoke(["git", "credential", "fill"], b"protocol=https\nhost=github.com\n\n", 30)
    fields = dict(line.split(b"=", 1) for line in data.splitlines() if b"=" in line)
    token = fields.get(b"password", b"")
    _require(re.fullmatch(rb"[A-Za-z0-9_.-]+", token), "GitHub credential unavailable")
    return token.decode("ascii")


def _passed(items):
    """Pending is retryable. A failed or skipped result stops delivery."""
    ready = True
    for item in items:
        if item.get("status") in ("queued", "in_progress", "waiting", "pending", "requested"):
            ready = False
        else:
            _require(item.get("status") == "completed" and item.get("conclusion") == "success",
                     "GitHub Actions did not succeed for this revision")
    return ready


class GitHub:
    def __init__(self, slug: str, branch: str, known_prs: dict[int, str] | None = None):
        _require(isinstance(slug, str) and re.fullmatch(r"[\w-]+/[\w.-]+", slug, re.ASCII)
                 and slug.split("/")[1] not in (".", ".."), "Invalid GitHub repository")
        self.slug = slug
        self.branch = _branch(branch)
        self.known_prs = {_number(n): _sha(sha) for n, sha in (known_prs or {}).items()}
        self._token = None
        self._actor_id = None
        self._evidence: dict[tuple[str, str], list[str]] = {}
        self.links: dict[str, list[str]] = {}

    def _request(self, method, path, body=None):
        if self._token is None:
            self._token = _credential()
        # curl -q ignores .curlrc. No redirects, no token or request body on argv.
        # System curl uses the Windows certificate store on this installation.
        config = f'header = "Authorization: Bearer {self._token}"\n'
        if body is not None:
            config += "data-binary = " + json.dumps(json.dumps(body)) + "\n"
        route = "/user" if method == "GET" and path == "/user" else f"/repos/{self.slug}/{path}"
        args = ["curl.exe" if os.name == "nt" else "curl", "-q", "-sS", "--globoff",
                "--proto", "=https", "--max-time", "45", "--connect-timeout", "12",
                "-X", method, "-H", "Accept: application/vnd.github+json",
                "-H", "Content-Type: application/json", "-H", "X-GitHub-Api-Version: 2022-11-28",
                "-w", "\n%{http_code}", "-K", "-", f"https://api.github.com{route}"]
        raw = _invoke(args, config.encode("ascii"), 50)
        data, sep, status = raw.rpartition(b"\n")
        _require(sep and re.fullmatch(rb"\d{3}", status), "Invalid GitHub HTTP response")
        _require(200 <= int(status) < 300, f"GitHub {method} failed (HTTP {int(status)})")
        try:
            result = json.loads(data)
        except (UnicodeError, ValueError):
            raise RuntimeError("Malformed GitHub response") from None
        collection = re.fullmatch(r"issues|pulls|issues/[1-9][0-9]*/comments", path.partition("?")[0])
        expected = list if collection and method == "GET" else dict
        _require(isinstance(result, expected), "Unexpected GitHub response")
        return result

    def _pages(self, path, key=None, **filters):
        # Filtered Actions searches cap results at 1,000. Never accept a partial view.
        seen = set()
        for page in range(1, 11):
            query = urlencode(dict(filters, per_page=100, page=page))
            result = self._request("GET", f"{path}?{query}")
            entries = result.get(key) if key is not None else result
            _require(isinstance(entries, list), "Expected a GitHub collection")
            for entry in entries:
                _require(isinstance(entry, dict), "Invalid GitHub entry")
                identifier = _number(entry.get("id"))
                _require(identifier not in seen, "GitHub results shifted during pagination")
                seen.add(identifier)
                yield entry
            if len(entries) < 100:
                if key:
                    _require(result.get("total_count") == len(seen), "Incomplete GitHub results")
                return
        raise RuntimeError("GitHub collection exceeds safe pagination budget")

    def main(self) -> str:
        ref = self._request("GET", f"git/ref/heads/{quote(self.branch)}")
        _require(ref.get("ref") == f"refs/heads/{self.branch}"
                 and ref.get("object", {}).get("type") == "commit", "Wrong GitHub ref")
        return _sha(ref["object"].get("sha"))

    def blockers(self, batch: int, own_issue: int | None = None,
                 own_pr: int | None = None) -> list[str]:
        _number(batch)
        blocked = []
        prs = {}
        for pr in self._pages("pulls", state="open"):
            n = _number(pr.get("number"))
            prs[n] = _sha(pr.get("head", {}).get("sha"))
            if n != own_pr and self.known_prs.get(n) != prs[n]:
                blocked.append(f"Unrecognized open PR #{n}")
        for issue in self._pages("issues", state="open"):
            n = _number(issue.get("number"))
            if any(label["name"].strip().casefold() in {"blocked", "blocker", "status: blocked"}
                   for label in issue["labels"]):
                blocked.append(f"Blocking label on #{n}")
            if "pull_request" in issue:
                if n not in prs:
                    blocked.append(f"PR #{n} appeared during intake")
                continue
            if n != own_issue and re.match(r"^\[BatchRelay #\d+\]", issue["title"].strip(), re.I):
                blocked.append(f"Open BatchRelay issue #{n}")
        return blocked

    def issue(self, title: str, body: str) -> int:
        result = self._request("POST", "issues", {"title": title, "body": body})
        return _number(result.get("number"))

    def pull(self, head_branch: str, title: str, body: str) -> int:
        result = self._request("POST", "pulls", {
            "title": title, "body": body, "head": _branch(head_branch), "base": self.branch,
        })
        return _number(result.get("number"))

    def comment(self, number: int, body: str) -> None:
        result = self._request("POST", f"issues/{_number(number)}/comments", {"body": body})
        _number(result.get("id"))

    def comment_once(self, number: int, body: str) -> None:
        """Reconcile a possibly acknowledged write against the credential owner's comments."""
        _number(number)
        if self._actor_id is None:
            self._actor_id = _number(self._request("GET", "/user").get("id"))
        for comment in self._pages(f"issues/{number}/comments"):
            if (comment.get("user") or {}).get("id") == self._actor_id and comment.get("body") == body:
                return
        self.comment(number, body)

    def close(self, number: int) -> None:
        result = self._request("PATCH", f"issues/{_number(number)}", {"state": "closed"})
        _require(result.get("number") == number and result.get("state") == "closed",
                 "GitHub issue closure not confirmed")

    def pr(self, number: int) -> dict:
        result = self._request("GET", f"pulls/{_number(number)}")
        _require(result.get("number") == number and result.get("base", {}).get("ref") == self.branch
                 and all(((result.get(side) or {}).get("repo") or {}).get("full_name", "").casefold()
                         == self.slug.casefold()
                         for side in ("base", "head")), "GitHub PR identity mismatch")
        return result

    def merge(self, number: int, sha: str, expected_base: str, expected_branch: str) -> str:
        pr = self.pr(number)
        _require(pr["state"] == "open" and pr["draft"] is False and pr["head"]["sha"] == _sha(sha)
                 and pr["base"]["sha"] == _sha(expected_base)
                 and pr["head"]["ref"] == _branch(expected_branch)
                 and pr["mergeable"] is True and pr["mergeable_state"] == "clean",
                 "PR is not cleanly mergeable at the approved revision")
        result = self._request("PUT", f"pulls/{number}/merge", {"sha": sha, "merge_method": "merge"})
        _require(result.get("merged") is True, "GitHub merge not confirmed")
        return _sha(result.get("sha"))

    def _record(self, sha, event, runs):
        # Rechecking a gate invalidates its previous evidence. Keep the other
        # event's proof if the feature push and PR share the same commit.
        self._evidence[sha, event] = [
            f"https://github.com/{self.slug}/actions/runs/{_number(r['id'])}" for r in runs
        ]
        urls = self._evidence.get((sha, "push"), []) + self._evidence.get((sha, "pull_request"), [])
        if urls:
            self.links[sha] = list(dict.fromkeys(urls))
        else:
            self.links.pop(sha, None)

    def ci(self, sha: str, event: str, workflows: list[str], ref: str,
           number: int | None = None) -> bool:
        """Bind Actions evidence to exact commit, event, repo, branch and PR."""
        _sha(sha)
        _branch(ref)
        _require(event in ("pull_request", "push"), "Invalid GitHub Actions event")
        self._record(sha, event, [])
        _require(workflows and all(re.fullmatch(r"[\w.-]+\.ya?ml", f) for f in workflows),
                 "Expected GitHub Actions workflow filenames")
        required = {".github/workflows/" + f for f in workflows}
        if event == "pull_request":
            pr = self.pr(_number(number))
            _require(pr["state"] == "open" and pr["head"]["ref"] == ref
                     and pr["head"]["sha"] == sha, "GitHub Actions PR head changed")
        runs = []
        for run in self._pages("actions/runs", "workflow_runs", head_sha=sha, event=event):
            if run["head_sha"] != sha or run["event"] != event or run["head_branch"] != ref:
                continue
            if any((run.get(key) or {}).get("full_name", "").casefold() != self.slug.casefold()
                   for key in ("repository", "head_repository")):
                continue
            if event == "pull_request":
                # GitHub can return [] here. The live PR identity and timestamp
                # still disallow stale checks from another life of the branch.
                if run["created_at"] < pr["created_at"]:
                    continue
                links = run["pull_requests"]
                if links and not any(p.get("number") == number and p["head"]["sha"] == sha
                                     and p["base"]["ref"] == self.branch
                                     and p["base"]["sha"] == pr["base"]["sha"] for p in links):
                    continue
            runs.append(run)
        if not _passed(runs) or not required.issubset(r["path"] for r in runs):
            return False
        # A workflow can be green despite a skipped job. Inspect the current
        # attempt only and reject evidence from other attempts or commits.
        for run in runs:
            rid, attempt = _number(run["id"]), _number(run["run_attempt"])
            jobs = list(self._pages(f"actions/runs/{rid}/attempts/{attempt}/jobs", "jobs"))
            if not jobs or not _passed(jobs):
                return False
            _require(all(j["run_id"] == rid and j["run_attempt"] == attempt
                         and j["head_sha"] == sha for j in jobs), "Stale GitHub Actions job")
        self._record(sha, event, runs)
        return True
