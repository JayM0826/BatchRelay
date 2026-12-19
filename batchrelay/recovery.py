"""Bounded recovery of journalled operations. All reused evidence is revalidated."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import re
from threading import Event
import uuid

from . import paos, pipeline
from .config import min_turns, require
from .context import Context

INTAKE = {"claimed", "verified"}
DRAFT = {"developing", "module_wave", "integrating", "wave_integrated", "checkpoint_reported",
         "acknowledging", "revisiting", "repair_reported", "revising"}
CANDIDATE = {"candidate", "tested", "reviewing", "reviewed", "reconciling"}
PUBLICATION = {"publishing", "pushed", "requesting_pr"}
DELIVERY = {"pr_open", "merging", "merged", "handover"}


def issue_intent(plan, n, base, task):
    title = f"[BatchRelay #{n}] " + task["goal"].splitlines()[0][:100]
    body = (f"Base {base}\n\n{task['goal']}\n\n"
            f"Verify intake and reproduce before editing. One integrator, "
            f"one separate reviewer, {plan['minutes']} minute budget, no release.")
    return title, body


def intent_digest(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def pull_body(d):
    note = ""
    if "reconciliation" in d:
        original = d["reconciliation"]["prior"]["base"]
        note = (f"Original intake {original}. Rebuilt, retested and reviewed on {d['base']}. "
                "已在新主线重新构建、测试和审核。\n\n")
    return (f"Tracks #{d['issue']}\n\nBase {d['base']}\n\nCandidate {d['head']}\n\n{note}"
            f"Independent read-only Codex review passed. {d['passed']} local test "
            "groups passed. This is an automated report, with no human approval claim.")


def wait_for_pr(engine, j, repo, ready):
    """Keep independent extra checks mandatory, even when remote CI finishes first."""
    commands = engine.p.get("ci_checks", [])
    if not commands:
        return engine.wait(j, ready)
    head = j.data["head"]
    cancel = Event()

    def check():
        j.check()
        require(not cancel.is_set(), "PR verification stopped")

    def run():
        for i, argv in enumerate(commands, 1):
            check()
            with pipeline.slot(engine, check), j.metrics.span("test", scope="ci_check", group=i):
                engine.test(engine.exe, repo.path, argv, check, engine.p["test_seconds"])
                repo.assert_clean(head)
                check()

    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(run)
        try:
            def progress():
                if pending.done():
                    pending.result()
            engine.wait(j, ready, progress=progress)
            pending.result()
            j.check()
            repo.assert_clean(head)
            j.update(ci_check_evidence=engine._evidence(commands, head))
        finally:
            cancel.set()


REMOTE = PUBLICATION | DELIVERY
START = {"opening", "assigned", "acknowledged"}


def allowed(d, plan, *, manual):
    policy = plan.get("recovery_policy")
    if not manual and policy is None:
        return False
    if d.get("recovery_attempts", 0) >= (policy or {}).get("attempts", 2):
        return False
    phase = d["phase"]
    if phase in INTAKE | START | CANDIDATE | REMOTE:
        return True
    blocked = d.get("report", {}).get("status") == "blocked"
    if phase == "reported" and blocked:
        return manual and not d.get("retried")
    if blocked and phase in ("repair_reported", "checkpoint_reported"):
        return False
    return phase in DRAFT | {"reported"} and (policy or {}).get("restart_unpublished", False)


def charge(j, plan, manual):
    require(allowed(j.data, plan, manual=manual), "Recovery not authorized or budget exhausted")
    j.update(recovery_attempts=j.data.get("recovery_attempts", 0) + 1,
             auto_recoveries=j.data.get("auto_recoveries", 0) + int(not manual))


def _assignment(engine, j, task, reference):
    d = j.data
    store = Context(j.dir / "context")
    current = store.get("assignment", d["assignment_ref"])
    if "reconciliation" in d:
        history = d["reconciliation"]
        prior = history["prior"]
        expected = store.get("assignment", prior["assignment_ref"])
        require(expected["base"] == prior["base"] and expected["batch"] == j.n,
                "Unexpected prior assignment")
        expected.update(base=d["base"], reconciliation={
            "intake_base": prior["base"], "previous_head": prior["head"], "changed": history["changed"],
            "notice": "The intake brief is historical. Review the rebuilt candidate on the new base."})
        job = json.dumps(expected, sort_keys=True, ensure_ascii=False)
    else:
        brief = paos.brief(reference.path, j.n, d["base"]) if engine.is_paos else {}
        job = engine.assignment(j, task, brief)
    require(current == json.loads(job), "Assignment changed")
    return job


def _published(engine, j, repo):
    d = j.data
    branch, head, base, title = (d[k] for k in ("branch", "head", "base", "title"))
    engine.check_evidence(j, repo)
    body = pull_body(d)
    request = (branch, head, base, title, body)
    require(d.get("pull_intent") == intent_digest(*request), "Changed PR intent")
    require(repo.remote_tip(branch) == head, "Unconfirmed publication")
    if d["phase"] == "requesting_pr":
        number = engine.api.find_pull(*request)
        require(type(number) is int and number > 0, "Unknown PR outcome. No retry")
        j.mark("pr_open", pr=number)
    else:
        engine.guard(j)
        require(engine.api.ci(base, "push", d["initial_ci"], engine.base_branch), "Main CI changed")
        engine.request_pr(j, body)


def resume(engine, j, task):
    d = j.data
    base, branch, phase = d["base"], d["branch"], d["phase"]
    intake = d.get("reconciliation", {}).get("prior", {}).get("base", base)
    require(branch == f"relay/batch-{j.n}-{intake[:10]}", "Unexpected branch")
    token = uuid.uuid4().hex[:8]

    def checkout(name):
        return engine.checkout(j.dir / name, engine.url, engine.base_branch)

    title, body = issue_intent(engine.p, j.n, intake, task)
    require(d.get("title") == title, "Issue title changed")
    if "issue_intent" in d:
        require(d["issue_intent"] == intent_digest(title, body), "Issue intent changed")
    if phase in REMOTE:
        repo = checkout("recover-" + token)
        if phase in {"merging", "merged", "handover"}:
            # A merge may delete its source branch before the response arrives.
            # Confirm the PR first, then prove exact parent and tree identities.
            pr = engine.api.pr(d["pr"])
            merged = pr.get("merge_commit_sha")
            require(pr.get("merged") is True and pr["head"]["sha"] == d["head"]
                    and pr["head"]["ref"] == branch and merged and d.get("merged", merged) == merged,
                    "Unknown merge outcome. No retry")
            repo.recover(branch, d["head"], merged=(base, merged))
            if phase == "merging":
                j.mark("merged", merged=merged)
        else:
            repo.recover(branch, d["head"])
        if phase in PUBLICATION:
            _published(engine, j, repo)
        engine.deliver(j, repo)
        return

    name = d.get("workspace", "")
    require(re.fullmatch(r"src|(?:intake|reference|reconcile)-[0-9a-f]{8}", name),
            "Unexpected workspace")
    if phase == "opening":
        require(d.get("issue_intent") == intent_digest(title, body), "Issue intent changed")
        issue = engine.api.find_issue(title, body)
        require(type(issue) is int and issue > 0, "Unknown issue outcome. No retry")
        j.mark("assigned", issue=issue)
    engine.guard(j)
    reference = checkout("reference-" + token)
    reference.clone(base)
    flows = engine.flows(reference.previous(base))
    require(flows == d["initial_ci"] and engine.api.ci(base, "push", flows, engine.base_branch),
            "Main CI changed")
    job = _assignment(engine, j, task, reference)
    reference.assert_clean(base)
    engine.guard(j)
    if phase in START or (phase in DRAFT | {"reported"} and not d.get("head")):
        require(reference.remote_tip(branch) is None, "Feature already published")
        if "pool" in engine.p:
            need = min_turns(task, paos=engine.is_paos)
            if ahead := pipeline.active(engine):
                need -= ahead.credit(j.n)
            require(d.get("turns", 0) + need <= engine.p["pool"]["max_turns"],
                    "Insufficient budget for a fresh draft")
        reference.start(branch)
        j.update(workspace=reference.path.name, session_suffix="-" + token,
                 module_folder="modules-" + token)
        engine.begin_work(j, reference, task, job)
        return

    head = d["head"]
    if "modules" in task:
        require(set(d["receipts"]) == {m["id"] for m in task["modules"]}, "Missing module receipts")
        engine._summaries(j)
    repo = checkout(name)
    args = (reference, branch, base, head, task["allowed"])
    options = dict(implementation=d.get("implementation"),
                   checkpoints=paos.CHECKPOINTS if engine.is_paos else ())
    repair = None
    if phase in DRAFT:
        last = d["revisions"][-1]
        repair = Context(j.dir / "context").get("rejection", last["ref"])
        require(repair["head"] == head and last == repair | {"ref": last["ref"]},
                "Rejection evidence changed")
        repo = repo.restore_candidate(*args, **options)
        j.update(workspace=repo.path.name, session_suffix="-" + token)
    else:
        repo.reopen_candidate(*args, **options)
    require(sorted(repo.paths(base, head)) == sorted(d["paths"])
            and d["required"] == engine.flows(d["paths"], j.n), "Candidate scope changed")
    j.update(review_suffix="-" + token)
    if phase == "reconciling" or repair:
        engine._ack(j, repo, job, head)
    if phase == "reviewed":
        review = d["review"]
        require(review["head"] == head and review["verdict"] in ("approve", "reject"),
                "Invalid prior review")
        if review["verdict"] == "reject":
            repair = engine.rejection(j, repo, review)
    engine.guard(j)
    engine.implement(j, repo, task, job, head=head, repair=repair)
