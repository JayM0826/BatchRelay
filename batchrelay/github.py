"""GitHub.com transport and checks. Only the coordinator uses this module."""

from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
import json
import os
import random
import re
import subprocess
import tempfile
import time
from urllib.parse import quote, urlencode


_CI_REQUESTS = 64  # One poll across PR identity, workflow pages and all job pages.
_GET_ATTEMPTS = 3
_MAX_DELAY = 60
_TRANSIENT_CURL = {5, 6, 7, 16, 18, 28, 35, 52, 55, 56, 92}


class TerminalGitHubError(RuntimeError):
    """Do not bypass transport limits by immediately restarting the batch phase."""


class _Retryable(RuntimeError):
    def __init__(self, message, delay=0):
        super().__init__(message)
        self.delay = delay


def _response(raw):
    """Read curl's final status separately. Only consider hints from the last response."""
    data, sep, status = raw.rpartition(b"\n")
    _require(sep and re.fullmatch(rb"\d{3}", status), "Invalid GitHub HTTP response")
    headers = {}
    while data.startswith(b"HTTP/"):
        section, sep, data = data.partition(b"\r\n\r\n")
        lines = section.split(b"\r\n")
        match = re.fullmatch(rb"HTTP/[0-9.]+ (\d{3})(?: .*?)?", lines[0])
        _require(sep and match, "Malformed GitHub headers")
        if match[1].startswith(b"1") and data.startswith(b"HTTP/"):
            continue
        _require(match[1] == status, "Inconsistent GitHub status")
        for line in lines[1:]:
            name, colon, value = line.partition(b":")
            key = name.strip().lower()
            if key in (b"retry-after", b"x-ratelimit-remaining", b"x-ratelimit-reset"):
                if not colon or key in headers:
                    raise TerminalGitHubError("Ambiguous GitHub retry hint")
                headers[key] = value.strip()
        break
    return int(status), headers, data


def _retry_after(status, headers):
    """Never shorten a server-imposed wait. Leave long resets to a later recovery."""
    retry = headers.get(b"retry-after")
    empty = headers.get(b"x-ratelimit-remaining") == b"0"
    if status not in (408, 429, 500, 502, 503, 504) and not (
            status == 403 and (retry is not None or empty)):
        return None
    delays = []
    try:
        if retry is not None:
            if re.fullmatch(rb"\d{1,10}", retry):
                delays.append(int(retry))
            elif len(retry) == 29:
                date = parsedate_to_datetime(retry.decode("ascii"))
                if date.tzinfo != timezone.utc or format_datetime(date, usegmt=True).encode() != retry:
                    return None
                delays.append(date.timestamp() - time.time())
            else:
                return None
        if empty and b"x-ratelimit-reset" in headers:
            reset = headers[b"x-ratelimit-reset"]
            if not re.fullmatch(rb"\d{1,10}", reset):
                return None
            delays.append(int(reset) - time.time())
    except (ValueError, OverflowError, OSError):
        return None
    delay = max(delays, default=_MAX_DELAY if status in (403, 429) else 0)
    return max(0, delay) if delay <= _MAX_DELAY else None


def _seconds(start, end):
    """GitHub timestamps are offset-aware. Never estimate missing or reversed times."""
    try:
        a, b = datetime.fromisoformat(start), datetime.fromisoformat(end)
        if a.tzinfo and b.tzinfo and b >= a:
            return (b - a).total_seconds()
    except (TypeError, ValueError, OverflowError):
        pass
    return None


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
    except subprocess.TimeoutExpired:
        raise _Retryable("GitHub transport timed out") from None
    except OSError:
        raise RuntimeError("GitHub transport unavailable or timed out") from None
    if p.returncode in _TRANSIENT_CURL:
        raise _Retryable(f"GitHub transport failed ({p.returncode})")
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
        self.observe_ci = self._observer = None
        self._observations = {}
        self._attempts = {}
        self.check = lambda: None
        self._poll = ContextVar("github_poll_budget", default=None)

    def _charge(self):
        budget = self._poll.get()
        if budget is not None and next(budget, None) is None:
            raise TerminalGitHubError("CI poll request budget exceeded")

    def _request(self, method, path, body=None):
        if self._token is None:
            self.check()
            try:
                self._token = _credential()
            except RuntimeError:
                raise TerminalGitHubError("GitHub credential unavailable") from None
        read = method == "GET" and body is None
        for attempt in range(_GET_ATTEMPTS):
            self.check()
            try:
                result = self._send(method, path, body)
            except _Retryable as error:
                if not read:
                    raise
                if attempt + 1 == _GET_ATTEMPTS:
                    raise TerminalGitHubError(str(error)) from None
                self._charge()
                delay = max(error.delay, 2 ** attempt * random.uniform(.5, 1))
                while delay > 0:
                    self.check()
                    time.sleep(min(delay, 1))
                    delay -= 1
            except RuntimeError as error:
                if read:
                    raise TerminalGitHubError(str(error)) from None
                raise
            else:
                if read:
                    self.check()
                return result

    def _send(self, method, path, body):
        # curl -q ignores .curlrc. No redirects, no token or request body on argv.
        # System curl uses the Windows certificate store on this installation.
        config = f'header = "Authorization: Bearer {self._token}"\n'
        if body is not None:
            config += "data-binary = " + json.dumps(json.dumps(body)) + "\n"
        route = "/user" if method == "GET" and path == "/user" else f"/repos/{self.slug}/{path}"
        args = ["curl.exe" if os.name == "nt" else "curl", "-q", "-sS", "--globoff",
                "--proto", "=https", "--max-time", "45", "--connect-timeout", "12",
                "--include", "--suppress-connect-headers",
                "-X", method, "-H", "Accept: application/vnd.github+json",
                "-H", "Content-Type: application/json", "-H", "X-GitHub-Api-Version: 2022-11-28",
                "-w", "\n%{http_code}", "-K", "-", f"https://api.github.com{route}"]
        raw = _invoke(args, config.encode("ascii"), 50)
        status, headers, data = _response(raw)
        if not 200 <= status < 300:
            message = f"GitHub {method} failed (HTTP {status})"
            delay = _retry_after(status, headers) if method == "GET" else None
            if delay is not None:
                raise _Retryable(message, delay)
            if (status in (401, 403, 429) or b"retry-after" in headers
                    or headers.get(b"x-ratelimit-remaining") == b"0"):
                raise TerminalGitHubError(message)
            raise RuntimeError(message)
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
        total = None
        for page in range(1, 11):
            self._charge()
            query = urlencode(dict(filters, per_page=100, page=page))
            result = self._request("GET", f"{path}?{query}")
            entries = result.get(key) if key is not None else result
            _require(isinstance(entries, list) and len(entries) <= 100, "Invalid GitHub collection")
            if key:
                count = result.get("total_count")
                _require(type(count) is int and 0 <= count <= 1000 and total in (None, count),
                         "Inconsistent GitHub result count")
                total = count
            local = {}
            for entry in entries:
                _require(isinstance(entry, dict), "Invalid GitHub entry")
                identifier = _number(entry.get("id"))
                # A repeated row on one page needs only one attempt/jobs request.
                # Distinct IDs must still match the server count. Never hide page drift.
                if key == "workflow_runs" and local.get(identifier) == entry:
                    _number(entry.get("run_attempt"))
                    continue
                _require(identifier not in seen, "GitHub results shifted during pagination")
                seen.add(identifier)
                local[identifier] = entry
                yield entry
            # A full final page can also mean GitHub hit the filtered-results cap.
            if len(entries) < 100:
                _require(total is None or total == len(seen), "Incomplete GitHub results")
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

    def _actor(self):
        if self._actor_id is None:
            self._actor_id = _number(self._request("GET", "/user").get("id"))
        return self._actor_id

    def _issue_in_repo(self, item):
        return ("pull_request" not in item and
                str(item.get("repository_url", "")).casefold() ==
                f"https://api.github.com/repos/{self.slug}".casefold())

    def _find(self, kind, title, body, refs=None):
        """A missing result does not prove a failed write. Never create on lookup."""
        _require(all(type(s) is str and s.strip() for s in (title, body)),
                 "Missing recorded GitHub publication")
        actor = self._actor()

        def matches(item):
            user = item.get("user")
            if not (item.get("title") == title and item.get("body") == body
                    and item.get("state") == "open" and isinstance(user, dict)
                    and _number(user.get("id")) == actor):
                return False
            if not refs:
                return self._issue_in_repo(item)
            if item.get("draft") is not False or item.get("merged_at") is not None:
                return False
            for side, (branch, sha) in refs.items():
                ref = item.get(side)
                if not (isinstance(ref, dict) and ref.get("ref") == branch
                        and ref.get("sha") == sha and isinstance(ref.get("repo"), dict)
                        and str(ref["repo"].get("full_name")).casefold() == self.slug.casefold()):
                    return False
            return True

        match = None
        for row in self._pages(kind, state="all"):
            if kind == "issues" and "pull_request" in row:
                continue
            if (row.get("title") == title or row.get("body") == body
                    or (refs and isinstance(row.get("head"), dict)
                        and row["head"].get("ref") == refs["head"][0])):
                _require(match is None and matches(row), "Ambiguous GitHub publication")
                match = _number(row.get("number")), _number(row.get("id"))
        if not match:
            return None
        number, identifier = match
        live = self._request("GET", f"{kind}/{number}")
        _require(matches(live) and _number(live.get("id")) == identifier
                 and _number(live.get("number")) == number, "GitHub publication changed")
        return number

    def find_issue(self, title: str, body: str) -> int | None:
        return self._find("issues", title, body)

    def find_pull(self, head_branch: str, head: str, base: str, title: str, body: str) -> int | None:
        _require(_branch(head_branch) != self.branch, "Expected distinct GitHub branches")
        return self._find("pulls", title, body,
                          {"head": (head_branch, _sha(head)), "base": (self.branch, _sha(base))})

    def comment(self, number: int, body: str) -> None:
        result = self._request("POST", f"issues/{_number(number)}/comments", {"body": body})
        _number(result.get("id"))

    def comment_once(self, number: int, body: str, *, confirm_only=False) -> None:
        """Reconcile a possibly acknowledged write against the credential owner's comments."""
        _number(number)
        _require(type(body) is str and body.strip(), "Missing handover comment")
        actor = self._actor()
        found = False
        for comment in self._pages(f"issues/{number}/comments"):
            user = comment.get("user")
            if (comment.get("body") == body and isinstance(user, dict)
                    and _number(user.get("id")) == actor):
                _require(not found, "Ambiguous GitHub handover comment")
                found = True
        if found:
            return
        _require(not confirm_only, "Unknown comment outcome. No retry")
        self.comment(number, body)

    def close(self, number: int, *, confirm_only=False) -> None:
        """Check ownership and reconcile a lost close response without repeating the PATCH."""
        path = f"issues/{_number(number)}"
        actor = self._actor()

        def identity(item):
            user = item.get("user")
            _require(self._issue_in_repo(item) and _number(item.get("number")) == number
                     and isinstance(user, dict) and _number(user.get("id")) == actor,
                     "GitHub issue identity mismatch")
            return _number(item.get("id"))

        issue = self._request("GET", path)
        identifier = identity(issue)
        if issue.get("state") == "closed":
            return
        _require(issue.get("state") == "open", "Invalid GitHub issue state")
        _require(not confirm_only, "Unknown issue close outcome. No retry")
        result = self._request("PATCH", path, {"state": "closed"})
        _require(identity(result) == identifier and result.get("state") == "closed",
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

    def _observe(self, run, result, jobs=()):
        """Deduplicate measurements only. Never reuse them as approval evidence."""
        callback = self.observe_ci
        if callback is None:
            return
        if callback is not self._observer:
            self._observer = callback
            self._observations.clear()
        rid, attempt = run["id"], run["run_attempt"]
        started = run.get("run_started_at")
        # created_at belongs to the original run even on subsequent attempts.
        queued = _seconds(run.get("created_at"), started) if attempt == 1 else None
        elapsed = [_seconds(started, job.get("completed_at")) for job in jobs]
        execution = max(elapsed) if elapsed and None not in elapsed else None
        key = run["event"], rid, attempt
        value = result, queued, execution
        if self._observations.get(key) == value:
            return
        try:
            callback(event=run["event"], run_id=rid, attempt=attempt, result=result,
                     queue_s=queued, execution_s=execution)
        except Exception:
            return  # A broken metrics sink cannot change the gate.
        self._observations[key] = value

    def ci(self, sha: str, event: str, workflows: list[str], ref: str,
           number: int | None = None) -> bool:
        """Bind Actions evidence to exact commit, event, repo, branch and PR."""
        token = self._poll.set(iter(range(_CI_REQUESTS)))
        try:
            return self._ci(sha, event, workflows, ref, number)
        finally:
            self._poll.reset(token)

    def _ci(self, sha, event, workflows, ref, number):
        _sha(sha)
        _branch(ref)
        _require(event in ("pull_request", "push"), "Invalid GitHub Actions event")
        self._record(sha, event, [])
        _require(workflows and all(re.fullmatch(r"[\w.-]+\.ya?ml", f) for f in workflows),
                 "Expected GitHub Actions workflow filenames")
        required = {".github/workflows/" + f for f in workflows}
        if event == "pull_request":
            self._charge()
            pr = self.pr(_number(number))
            _require(pr["state"] == "open" and pr["draft"] is False and pr["head"]["ref"] == ref
                     and pr["head"]["sha"] == sha, "GitHub Actions PR head changed")
            _sha(pr["base"]["sha"])
        runs = []
        for run in self._pages("actions/runs", "workflow_runs",
                               head_sha=sha, event=event):
            if run["head_sha"] != sha or run["event"] != event or run["head_branch"] != ref:
                continue
            if any((run.get(key) or {}).get("full_name", "").casefold() != self.slug.casefold()
                   for key in ("repository", "head_repository")):
                continue
            if event == "pull_request":
                # GitHub can return [] here. The live PR identity and timestamp
                # still disallow stale checks from another life of the branch.
                if _seconds(pr.get("created_at"), run.get("created_at")) is None:
                    continue
                links = run["pull_requests"]
                _require(isinstance(links, list), "Invalid GitHub Actions PR association")
                if links and not any(_number(p.get("number")) == number
                                     and p["head"]["sha"] == sha
                                     and p["head"].get("ref", ref) == ref
                                     and p["base"]["ref"] == self.branch
                                     and p["base"]["sha"] == pr["base"]["sha"] for p in links):
                    continue
            runs.append(run)
        # Retain only a lower bound on attempts. A rerun invalidates old evidence,
        # including when a subsequent poll serves a stale first attempt.
        previous = self._attempts.setdefault((sha, event, ref, number), {})
        ready = True
        for run in runs:
            rid, attempt = _number(run["id"]), _number(run["run_attempt"])
            _require(attempt >= previous.get(rid, 0), "Stale GitHub Actions run attempt")
            previous[rid] = attempt
            try:
                passed = _passed([run])
            except RuntimeError:
                self._observe(run, "failed")
                raise
            if not passed:
                self._observe(run, "pending")
                ready = False
        if not ready or len(previous) != len(runs) or not required.issubset(r["path"] for r in runs):
            return False
        # A workflow can be green despite a skipped job. Inspect the current
        # attempt only and reject evidence from other attempts or commits.
        for run in runs:
            rid, attempt = _number(run["id"]), _number(run["run_attempt"])
            jobs = list(self._pages(f"actions/runs/{rid}/attempts/{attempt}/jobs", "jobs"))
            _require(all(_number(j["run_id"]) == rid and _number(j["run_attempt"]) == attempt
                         and j["head_sha"] == sha for j in jobs), "Stale GitHub Actions job")
            try:
                passed = bool(jobs) and _passed(jobs)
            except RuntimeError:
                self._observe(run, "failed", jobs)
                raise
            if not passed:
                self._observe(run, "pending")
                return False
            self._observe(run, "success", jobs)
        self._record(sha, event, runs)
        return True
