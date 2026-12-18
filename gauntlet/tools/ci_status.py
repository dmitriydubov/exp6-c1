#!/usr/bin/env python3
"""Classifies CI checks on a pull request's head commit via `gh api`.

Usage:
    python3 gauntlet/tools/ci_status.py --pr <number> [--repo <owner/repo>]

The repository: --repo, else GH_REPO, else the GitHub address of the `origin` remote, else `gh repo view` (GraphQL,
which a Claude Code cloud session refuses).

Prints one line per check on the PR head commit and a final summary line:
    ci_status: passed | failed | not-started | pending

A run counts for the PR only when it is the PR's own (5.2.2): its run-name mark `#<PR> <base> (<run_id>): <title>`
names this PR and base and carries the run's own id, or - without a mark - the head branch has exactly one PR. A run
of another PR on the same head commit is left out; a run that cannot be tied to the PR (several PRs of the branch and
no mark, a PR from a fork) is pending, never passed. The required checks count only from the PR's own runs.

Exit codes distinguish all four outcomes (plus 2 for CLI/API errors):
    0  passed       all checks completed successfully (or skipped optional jobs)
    1  failed       at least one check failed for a real code/gate reason
    3  not-started  no check failed or pending, and at least one did not start
                    (Actions billing/spending limit/minutes or startup_failure)
    4  pending      no check failed, and checks are still running or not created yet
    2  error        invalid arguments, missing `gh`, or GitHub API failure
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse

EXIT_CODES = {"passed": 0, "failed": 1, "not-started": 3, "pending": 4}
PASS_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
FAIL_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "action_required", "stale"})
PENDING_STATUSES = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})

# Matches GitHub Actions infrastructure messages that prevent a job from starting (zero steps executed),
# without matching test failures such as "AssertionError: expected approved, got spending limit exceeded".
NOT_STARTED_ANNOTATION_RE = re.compile(r"\bthe job was not started because\b", re.I)
RUN_URL_RE = re.compile(r"/actions/runs/(\d+)(?:/|$)")
KIT_CHECK_BRANCH_RE = re.compile(r"^gauntlet kit unchanged \((.+)\)$")
# the mark run-name of gauntlet.yml and gauntlet-kit.yml puts before the title of the PR: number, base, the run's own id
MARK_RE = re.compile(r"^#(\d+) (\S+) \((\d+)\): ")
# the same mark in external_id of the check run `gauntlet kit unchanged` that gauntlet-kit.yml creates
KIT_EXTERNAL_RE = re.compile(r"^gauntlet-kit #(\d+) (\S+) \((\d+)\)$")
PR_EVENTS = frozenset({"pull_request", "pull_request_target"})
# the job of each kit workflow whose check is (or creates) a required check: a run that skipped it by a condition
# (`edited` without a change of the base) does not replace the PR's earlier run on the same commit
REQUIRED_JOBS = {".github/workflows/gauntlet.yml": "gauntlet", ".github/workflows/gauntlet-kit.yml": "kit files"}
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
KIT_WORKFLOW_NAMES = {".github/workflows/gauntlet.yml": "gauntlet", ".github/workflows/gauntlet-kit.yml": "gauntlet kit"}
# the GitHub address of `origin`: https://github.com/o/r(.git), git@github.com:o/r(.git), ssh://git@github.com/o/r,
# and the git proxy of a cloud session, http://…/git/o/r
ORIGIN_RES = (
    re.compile(r"^https?://(?:[^@/]+@)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"),
    re.compile(r"^(?:ssh://)?git@github\.com[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"),
    re.compile(r"^https?://[^/]+/git/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"),
)

KIT_STARTUP_HINT = (
    "startup_failure - GitHub restricts pull_request_target on public repositories by default; "
    "configure an Actions policy for .github/workflows/gauntlet-kit.yml (see gauntlet/INSTALL.md)"
)


class ApiError(RuntimeError):
    """Raised when `gh` cannot be invoked or returns a non-zero exit code / invalid JSON."""


def parse_json_stream(text):
    """Parses one or more concatenated JSON values (the format `gh api --paginate` emits)."""
    decoder = json.JSONDecoder()
    items = []
    idx = 0
    length = len(text)
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            break
        obj, end = decoder.raw_decode(text, idx)
        items.append(obj)
        idx = end
    return items


def run_gh(args):
    """Runs `gh` with the given arguments and returns UTF-8 stdout text, raising ApiError on failure."""
    if shutil.which("gh") is None:
        raise ApiError("gh CLI not found on PATH")
    proc = subprocess.run(["gh"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout = proc.stdout.decode("utf-8", "replace")
    stderr = proc.stderr.decode("utf-8", "replace")
    if proc.returncode != 0:
        detail = (stderr or stdout).strip()
        raise ApiError(f"gh {' '.join(args)} failed (exit {proc.returncode}): {detail}")
    return stdout


def gh_api_json(endpoint, paginate=False):
    """Calls `gh api` and returns a list of decoded JSON documents."""
    args = ["api"]
    if paginate:
        args.append("--paginate")
    args.append(endpoint)
    raw = run_gh(args)
    try:
        docs = parse_json_stream(raw)
    except ValueError as exc:
        raise ApiError(f"invalid JSON from gh api {endpoint}: {exc}")
    if not docs:
        raise ApiError(f"empty JSON response from gh api {endpoint}")
    return docs


def repo_from_origin_url(url):
    """owner/repo of a GitHub address of `origin` (ORIGIN_RES), or None."""
    for pattern in ORIGIN_RES:
        match = pattern.match((url or "").strip())
        if match:
            return f"{match.group(1)}/{match.group(2)}"
    return None


def origin_url():
    """The URL of the `origin` remote of the current directory's repository, or None."""
    if shutil.which("git") is None:
        return None
    proc = subprocess.run(["git", "remote", "get-url", "origin"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return proc.stdout.decode("utf-8", "replace").strip() if proc.returncode == 0 else None


def resolve_repo(explicit, env=None):
    """owner/repo: --repo, GH_REPO ([github.com/]owner/repo), the GitHub address of `origin`, and only then
    `gh repo view` - GraphQL, which the git proxy of a Claude Code cloud session refuses."""
    if explicit:
        if not REPO_RE.fullmatch(explicit):
            raise ApiError(f"invalid --repo '{explicit}' (expected owner/repo)")
        return explicit
    env = os.environ if env is None else env
    gh_repo = (env.get("GH_REPO") or "").strip()
    if gh_repo:
        name = gh_repo[len("github.com/"):] if gh_repo.startswith("github.com/") else gh_repo
        if REPO_RE.fullmatch(name):
            return name
    from_origin = repo_from_origin_url(origin_url())
    if from_origin:
        return from_origin
    try:
        out = run_gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]).strip()
    except ApiError as exc:
        raise ApiError(f"cannot tell the repository (no --repo, no GH_REPO, no GitHub address of origin; {exc}) - "
                       f"pass --repo <owner/repo>")
    if not REPO_RE.fullmatch(out):
        raise ApiError(f"cannot tell the repository from gh repo view: {out!r} - pass --repo <owner/repo>")
    return out


def collect_paged_list(docs, key):
    """Flattens a list field across paginated JSON objects (or bare JSON arrays)."""
    rows = []
    for doc in docs:
        if isinstance(doc, dict) and isinstance(doc.get(key), list):
            rows.extend(doc[key])
        elif isinstance(doc, list):
            rows.extend(doc)
    return rows


def latest_by_key(items, key_fn):
    """Keeps the item with the highest numeric id / run_attempt (or last occurrence) for each key."""
    best = {}
    for idx, item in enumerate(items):
        key = key_fn(item)
        item_id = item.get("id")
        attempt = item.get("run_attempt")
        rank = (
            int(item_id) if isinstance(item_id, int) else -1,
            int(attempt) if isinstance(attempt, int) else 0,
            idx,
        )
        if key not in best or rank > best[key][0]:
            best[key] = (rank, item)
    return [pair[1] for pair in best.values()]


def workflow_run_key(run):
    """Groups completed workflow runs by (workflow identity, event); runs across events are never collapsed. The name of
    a run is no identity: run-name (5.2.2) puts the PR and the run's own id into it."""
    wf = run.get("workflow_id") or run.get("path") or str(run.get("id") or "")
    event = (run.get("event") or "").strip().lower()
    return (str(wf), event)


def run_mark(run):
    """(PR number, base) of a run's run-name mark, or None. A mark counts only with the run's own id: the title of a
    pull request cannot know the id of a run before the run exists, so a title that looks like a mark is no mark."""
    match = MARK_RE.match(run.get("display_title") or "")
    if match and run.get("id") is not None and match.group(3) == str(run.get("id")):
        return int(match.group(1)), match.group(2)
    return None


def attribute_runs(workflow_runs, pr):
    """{run id: (owner, reason)} for the runs on the PR's head commit. owner: "own" - this PR's run; "other" - a run of
    another PR or of another head on the same commit, left out; "unconfirmed" - a PR's run that cannot be tied to this
    PR (pending, never passed); "branch" - a run of an event without a PR (push, workflow_dispatch) on this head.

    pr: number, base, head_ref, head_repo, fork and branch_prs - the numbers of every PR of the head branch, closed
    ones too. GitHub's pull_requests of a run proves nothing here: it is empty for a closed PR and for a fork."""
    owners = {}
    branch_prs = list(pr.get("branch_prs") or [])
    for run in workflow_runs:
        rid = str(run.get("id"))
        head_repo = ((run.get("head_repository") or {}).get("full_name") or "").lower()
        head_branch = run.get("head_branch")
        event = (run.get("event") or "").strip().lower()
        mark = run_mark(run)
        if (head_repo and pr.get("head_repo") and head_repo != pr["head_repo"].lower()) or (
            head_branch and pr.get("head_ref") and head_branch != pr["head_ref"]
        ):
            owners[rid] = ("other", "другая голова")
        elif event not in PR_EVENTS:
            owners[rid] = ("branch", event)
        elif pr.get("fork"):
            owners[rid] = ("unconfirmed", "PR из форка: прогон с этим PR не связать")
        elif mark is not None:
            owners[rid] = ("own", "") if mark == (pr["number"], pr["base"]) else ("other", "метка другого PR или базы")
        elif branch_prs == [pr["number"]]:
            owners[rid] = ("own", "")
        else:
            owners[rid] = ("unconfirmed", f"у ветки {pr.get('head_ref')} {len(branch_prs)} PR, прогон {rid} без метки")
    return owners


def owner_of(owners, run_id):
    """The owner of a run (attribute_runs); without owners - a direct call of the classifier - every run is the PR's."""
    if owners is None:
        return "own"
    return owners.get(str(run_id), ("unconfirmed", ""))[0] if run_id is not None else None


def check_workflow_run_id(check):
    """Extracts the Actions workflow run ID from a check's details_url/html_url, or None."""
    for field in ("details_url", "html_url"):
        url = check.get(field)
        if isinstance(url, str) and url:
            match = RUN_URL_RE.search(url)
            if match:
                return match.group(1)
    return None


def kit_mark(check):
    """(PR number, base, run id) of the external_id mark gauntlet-kit.yml of 5.2.2 puts on `gauntlet kit unchanged`,
    or None."""
    external_id = check.get("external_id")
    match = KIT_EXTERNAL_RE.fullmatch(external_id) if isinstance(external_id, str) else None
    return (int(match.group(1)), match.group(2), match.group(3)) if match else None


def has_external_id(check):
    """5.2.2 (contract 15.2): any external_id but a missing one, null or "" - blanks are a mark that does not parse."""
    return check.get("external_id") not in (None, "")


def marked_kit_names(check_runs, pr=None):
    """The names of the kit's checks marked for this PR and base - over every check of the commit, before the checks
    of superseded runs are set aside (contract 15.2): a marked check of the PR keeps the unmarked one of 5.2.1 out."""
    return {c.get("name") for c in check_runs if is_kit_check(c) and kit_mark(c) is not None
            and (pr is None or kit_mark(c)[:2] == (pr["number"], pr["base"]))}


def is_kit_check(check):
    """Whether a check bears the name of the kit's check: `gauntlet kit unchanged` or `gauntlet kit unchanged (<base>)`."""
    name = check.get("name") or ""
    return name == "gauntlet kit unchanged" or bool(KIT_CHECK_BRANCH_RE.match(name))


def check_run_id(check):
    """The id of the workflow run a check belongs to. `gauntlet kit unchanged` goes by its external_id mark only (5.2.2,
    contract 14.2): a check a workflow creates through the API keeps no details_url it is given (GitHub stores
    .../runs/<check id>) and lands in the first check suite of github-actions on the commit, not in its run's (the
    bench, PR 7 and 8), so neither its URL nor its suite tells its run. Any other check: the run of its details_url (a
    job's check: .../actions/runs/<run>/job/<id>). None: no run tells."""
    if is_kit_check(check):
        mark = kit_mark(check)
        return mark[2] if mark else None
    return check_workflow_run_id(check)


def skipped_required_job(run, checks_by_run):
    """Whether a completed run skipped every job, or the job of its workflow whose check is or makes a required check
    (REQUIRED_JOBS) - `kit files` of gauntlet-kit.yml on `edited` without a change of the base. Such a run replaces no
    earlier run of the PR on the commit: the job decides, not the run as a whole."""
    if (run.get("conclusion") or "").lower() == "skipped":
        return True
    # 5.2.2 (contract 15.2): the job's last attempt in the run - a skip of an earlier attempt is not the run's
    attempts = required_attempts(run, checks_by_run)
    last = max(attempts, key=lambda c: c.get("id") if isinstance(c.get("id"), int) else -1, default=None)
    return last is not None and (last.get("conclusion") or "").lower() == "skipped"


def required_attempts(run, checks_by_run):
    """The attempts of a run's required job (REQUIRED_JOBS): the checks of that name GitHub Actions made for the run -
    a check of another app with the run's URL is none (5.2.2, contract 16.2)."""
    job = REQUIRED_JOBS.get((run.get("path") or "").strip())
    return [c for c in checks_by_run.get(str(run.get("id")), []) if c.get("name") == job and is_actions_check(c)]


def partition_workflow_runs(workflow_runs, check_runs=(), owners=None):
    """Splits runs into (selected_runs, superseded_run_ids, set_aside_check_ids).

    Runs of another PR or head (owners: "other") are set aside whole. Keeps every active run and, per (workflow, event,
    owner), only the newest completed run that ran its workflow's required job; earlier completed runs are returned as
    superseded_run_ids so their stale checks are ignored before annotation fetches and aggregation. A run that skipped
    that job by a condition after a run of the same key ran it gives way with that job only (5.2.2, contract 16.2): its
    attempts of the job are set_aside_check_ids, its other jobs and its own conclusion stay. One older than the run that
    ran the job is superseded whole (16.11), and so is one older than another that gave way (17.3). A run that skipped
    the job with no run of its key that ran it stays whole: its skipped required check is no pass.
    """
    checks_by_run = {}
    for check in check_runs:
        rid = check_run_id(check)
        if rid is not None:
            checks_by_run.setdefault(rid, []).append(check)
    active, completed, skipped, superseded_ids, gave_way, set_aside = [], [], [], set(), [], set()
    for run in workflow_runs:
        rid = run.get("id")
        if owner_of(owners, rid) == "other":
            if rid is not None:
                superseded_ids.add(str(rid))
        elif (run.get("status") or "").lower() != "completed":
            active.append(run)
        elif skipped_required_job(run, checks_by_run):
            skipped.append(run)
        else:
            completed.append(run)
    key = lambda r: workflow_run_key(r) + (owner_of(owners, r.get("id")),)
    ran = {}
    for r in completed:
        ran[key(r)] = max(ran.get(key(r), -1), r["id"] if isinstance(r.get("id"), int) else -1)
    for run in skipped:
        # a run that skipped the job gives way to a run of the same PR that ran it; alone, it is the run of its key
        if key(run) in ran and isinstance(run.get("id"), int) and run["id"] < ran[key(run)]:
            superseded_ids.add(str(run["id"]))
        elif key(run) in ran:
            gave_way.append(run)
        else:
            completed.append(run)
    newest = latest_by_key(gave_way, key)
    for run in gave_way:
        if any(run is n for n in newest):
            set_aside.update(c.get("id") for c in required_attempts(run, checks_by_run))
        elif run.get("id") is not None:
            superseded_ids.add(str(run["id"]))  # 17.3: of the runs of a key that gave way, the newest stays
    gave_way = newest
    latest = latest_by_key(completed, key)
    selected = active + latest + gave_way
    selected_obj_ids = {id(r) for r in selected}
    selected_run_ids = {str(r.get("id")) for r in selected if r.get("id") is not None}
    for run in completed:
        rid = run.get("id")
        if id(run) not in selected_obj_ids and rid is not None and str(rid) not in selected_run_ids:
            superseded_ids.add(str(rid))
    return selected, superseded_ids - selected_run_ids, set_aside


def select_workflow_runs(workflow_runs):
    """Keeps every active (non-completed) run and only the newest completed run per (workflow, event)."""
    return partition_workflow_runs(workflow_runs)[0]


def filter_superseded_checks(check_runs, superseded_run_ids, set_aside=(), owners=None, pr=None):
    """Drops the checks that belong to a superseded or another PR's workflow run (check_run_id) and the checks set aside
    (partition_workflow_runs). A kit check marked for this PR and base stays when its run is another PR's: the mark
    and the run contradict each other, and attributed_checks makes it pending (5.2.2, contract 16.2)."""
    def contradicts(check):
        mark = kit_mark(check) if is_kit_check(check) else None
        return (mark is not None and pr is not None and mark[:2] == (pr["number"], pr["base"])
                and owner_of(owners, mark[2]) == "other")
    return [c for c in check_runs if c.get("id") not in set_aside
            and (check_run_id(c) not in superseded_run_ids or contradicts(c))]


def workflow_runs_snapshot(workflow_runs):
    """Canonical comparable snapshot of workflow run states on a head commit."""
    return sorted(
        (
            str(run.get("id") if run.get("id") is not None else ""),
            str(run.get("run_attempt") if run.get("run_attempt") is not None else ""),
            str(run.get("check_suite_id") if run.get("check_suite_id") is not None else ""),
            (run.get("event") or "").strip().lower(),
            (run.get("status") or "").strip().lower(),
            (run.get("conclusion") or "").strip().lower(),
        )
        for run in workflow_runs
    )


def check_group_key(check):
    """Groups reruns of the same logical check by (app, workflow run, name): the run the check belongs to
    (check_run_id), or - a check no run tells - its check suite. A check of the kit's own name without a run (the API
    check of gauntlet-kit.yml of 5.2.1) lands in whatever suite comes first on the commit: the newest of its name wins."""
    app = check.get("app") if isinstance(check.get("app"), dict) else {}
    app_key = app.get("slug") or app.get("id") or ""
    name = check.get("name") or str(check.get("id") or "")
    rid = check_run_id(check)
    if rid is not None:
        return (str(app_key), "run", rid, name)
    if is_kit_check(check):
        # 5.2.2 (contract 15.2): a mark that does not parse and the unmarked check of 5.2.1 are two groups
        return (str(app_key), "kit", "unparsed" if has_external_id(check) else None, name)
    suite = check.get("check_suite") if isinstance(check.get("check_suite"), dict) else {}
    return (str(app_key), "suite", suite.get("id"), name)


def is_gauntlet_workflow(run):
    """True only when a workflow run's path is .github/workflows/gauntlet.yml: run-name changes the name of the run."""
    return (run.get("path") or "").strip() == ".github/workflows/gauntlet.yml"


def run_label(run):
    """The workflow of a run as the output names it: run-name (5.2.2) puts the mark and the PR's title into the run's
    name, so the kit's workflows go by their path."""
    path = (run.get("path") or "").strip()
    if path in KIT_WORKFLOW_NAMES:
        return KIT_WORKFLOW_NAMES[path]
    return run.get("name") or path or "(unnamed workflow)"


def is_kit_workflow(run):
    """True only when a workflow run's path is .github/workflows/gauntlet-kit.yml."""
    return (run.get("path") or "").strip() == ".github/workflows/gauntlet-kit.yml"


def is_actions_check(check):
    """True when check is from GitHub Actions (or app metadata is absent in minimal synthetic input)."""
    app = check.get("app")
    if not isinstance(app, dict):
        return True
    return (app.get("slug") or "").strip() == "github-actions"


def kit_check_spec(base_ref=None, default_branch=None):
    """Returns (display_name, matcher_fn) for the required gauntlet-kit check on the PR's base branch."""
    if base_ref and default_branch:
        expected = "gauntlet kit unchanged" if base_ref == default_branch else f"gauntlet kit unchanged ({base_ref})"
        return expected, (lambda name, exp=expected: name == exp)
    if base_ref:
        if base_ref in ("main", "master"):
            return "gauntlet kit unchanged", (lambda name: name == "gauntlet kit unchanged")
        scoped = f"gauntlet kit unchanged ({base_ref})"
        return scoped, (lambda name, sc=scoped: name in (sc, "gauntlet kit unchanged"))
    return "gauntlet kit unchanged", (
        lambda name: name == "gauntlet kit unchanged" or bool(KIT_CHECK_BRANCH_RE.match(name))
    )


def has_no_executed_steps(check, jobs_by_id):
    """True when Actions job metadata confirms 0 executed steps (or when job data was not passed to classify_entries)."""
    cid = check.get("id")
    if jobs_by_id is not None and cid in jobs_by_id:
        job = jobs_by_id[cid]
        if not isinstance(job, dict):
            return False
        steps = job.get("steps")
        return isinstance(steps, list) and len(steps) == 0
    if "steps" in check:
        steps = check.get("steps")
        return isinstance(steps, list) and len(steps) == 0
    return True


def infra_not_started_message(annotations, output):
    """Returns verbatim Actions infrastructure 'The job was not started because ...' message, else None."""
    for ann in annotations or ():
        path = (ann.get("path") or "").strip()
        msg = (ann.get("message") or "").strip()
        if path in ("", ".github") and msg and NOT_STARTED_ANNOTATION_RE.search(msg):
            return msg
    for field in ("summary", "title"):
        text = ((output or {}).get(field) or "").strip()
        if text and NOT_STARTED_ANNOTATION_RE.search(text):
            return text
    return None


def not_started_reason(check, annotations, output, jobs_by_id=None):
    """Returns verbatim Actions infrastructure not-started message only for zero-step GitHub Actions jobs."""
    if not is_actions_check(check) or not has_no_executed_steps(check, jobs_by_id):
        return None
    return infra_not_started_message(annotations, output)


def first_failure_detail(annotations, output):
    """Returns a concise failure annotation or output title for a failed check run."""
    for ann in annotations or ():
        msg = (ann.get("message") or "").strip()
        if msg:
            return msg
    for field in ("title", "summary"):
        text = ((output or {}).get(field) or "").strip()
        if text:
            return text.splitlines()[0].strip()
    return ""


def unlinked_owner(pr):
    """The owner of `gauntlet kit unchanged` without external_id (gauntlet-kit.yml of 5.2.1): the PR's when its branch
    has this PR alone and it comes from no fork; else pending with the reason. Without pr (a direct call): the PR's."""
    if pr is None:
        return "own", ""
    if pr.get("fork"):
        return "unconfirmed", "PR из форка: проверку с этим PR не связать"
    if list(pr.get("branch_prs") or []) == [pr["number"]]:
        return "own", ""
    return "unconfirmed", (f"у ветки {pr.get('head_ref')} {len(pr.get('branch_prs') or [])} PR, проверка без метки "
                           f"прогона")


def attributed_checks(check_runs, runs_by_id, owners=None, pr=None, marked=()):
    """The checks of the PR with their owner (_owner: own, branch or unconfirmed; _reason) and the run they belong to
    (_run, or None); the checks of another PR or head are left out (5.2.2, contract 14.2).

    `gauntlet kit unchanged` goes by its external_id only, never by its details_url: with the mark of gauntlet-kit.yml
    5.2.2 it counts only when the mark names this PR and base, its run is on this commit, is a run of gauntlet-kit.yml
    and that run's run-name mark names the same PR and base; a mark of another PR or base is left out; an external_id
    that does not parse, or a run that does not fit, is pending with the reason. Without external_id (gauntlet-kit.yml of
    5.2.1) it counts only when the PR has no marked check of that name (unlinked_owner).

    Any other check goes by the run of its details_url: a run that is not among the runs of the head commit is pending
    with the reason. A check no run tells belongs to the head commit (owner "branch"): its state counts - red is red for
    every PR of the head - but it gives no required check, which comes from the PR's own run only (classify_entries); a
    required check of GitHub Actions no run tells (_unlinked) leaves it pending with the reason, not "не создана"
    (5.2.2, contract 16.2).
    Without owners (a direct call) every check given is the PR's. marked: the names marked_kit_names found over every
    check of the commit."""
    out, unlinked, marked = [], [], set(marked)
    for check in check_runs:
        if is_kit_check(check):
            external_id = check.get("external_id")
            mark = kit_mark(check)
            if not has_external_id(check):
                unlinked.append(check)
                continue
            if mark is None:
                out.append(dict(check, _owner="unconfirmed", _run=None,
                                _reason=f"external_id {external_id!r} не разобран"))
                continue
            if pr is not None and mark[:2] != (pr["number"], pr["base"]):
                continue
            run = runs_by_id.get(mark[2])
            if run is None:
                reason = f"прогон {mark[2]} из external_id нет среди прогонов головы"
            elif not is_kit_workflow(run):
                reason = f"прогон {mark[2]} из external_id - не прогон gauntlet-kit.yml"
            elif owner_of(owners, mark[2]) == "other":
                reason = f"external_id называет этот PR, а прогон {mark[2]} помечен для другого PR или головы"
            elif owner_of(owners, mark[2]) != "own" or (owners is not None and run_mark(run) != mark[:2]):
                reason = f"метка прогона {mark[2]} не совпадает с external_id"
            else:
                marked.add(check.get("name"))
                out.append(dict(check, _owner="own", _run=run, _reason=""))
                continue
            out.append(dict(check, _owner="unconfirmed", _run=None, _reason=reason))
            continue
        job_run = check_workflow_run_id(check)
        if job_run is not None:
            run = runs_by_id.get(job_run)
            if run is None and owners is not None:
                out.append(dict(check, _owner="unconfirmed", _run=None,
                                _reason=f"прогон {job_run} из URL задания нет среди прогонов головы"))
                continue
            owner = owner_of(owners, job_run)
            if owner != "other":
                out.append(dict(check, _owner=owner, _run=run, _reason=((owners or {}).get(job_run) or ("", ""))[1]))
            continue
        out.append(dict(check, _owner="own" if owners is None else "branch", _run=None, _reason="",
                        _unlinked=owners is not None and is_actions_check(check)))
    owner, reason = unlinked_owner(pr)
    out += [dict(check, _owner=owner, _run=None, _reason=reason) for check in unlinked
            if check.get("name") not in marked]
    return out


def is_required_gauntlet_run(run):
    """Whether a run gives the required check `gauntlet`: a run of .github/workflows/gauntlet.yml on pull_request (a job
    of that name in another workflow does not)."""
    return run is not None and is_gauntlet_workflow(run) and (run.get("event") or "").strip().lower() == "pull_request"


def classify_entries(
    check_runs,
    workflow_runs,
    annotations_by_id,
    jobs_by_id=None,
    state_changed=False,
    head_changed=False,
    mergeable=None,
    base_ref=None,
    default_branch=None,
    owners=None,
    pr=None,
):
    """Classifies latest check runs, workflow runs, and required kit checks into entries and verdict.

    owners: {run id: (owner, reason)} of attribute_runs - which runs are the PR's own; pr: the PR (pr_context). Without
    them (a direct call) every run and check given is the PR's. A required check counts only from the PR's own run; a
    check or run that cannot be tied to the PR is pending with the reason."""
    if head_changed:
        return [{"name": "pull request", "state": "pending", "detail": "голова PR изменилась во время чтения"}], "pending"
    if state_changed:
        return [{"name": "workflow runs", "state": "pending", "detail": "состояние изменилось во время чтения"}], "pending"

    selected_runs, superseded_run_ids, set_aside = partition_workflow_runs(workflow_runs, check_runs, owners)
    active_checks = filter_superseded_checks(check_runs, superseded_run_ids, set_aside, owners, pr)
    runs_by_id = {str(r.get("id")): r for r in workflow_runs if r.get("id") is not None}
    latest_checks = latest_by_key(attributed_checks(active_checks, runs_by_id, owners, pr,
                                                    marked_kit_names(check_runs, pr)), check_group_key)

    def reason_of(run_id):
        return ((owners or {}).get(str(run_id)) or ("", ""))[1]

    kit_display_name, kit_name_matches = kit_check_spec(base_ref=base_ref, default_branch=default_branch)
    # (name, name matcher, workflow of the required check, whether the check's own run may give it)
    required_specs = (
        ("gauntlet", lambda n: n == "gauntlet", is_gauntlet_workflow, lambda c: is_required_gauntlet_run(c.get("_run"))),
        (kit_display_name, kit_name_matches, is_kit_workflow, is_kit_check),
    )

    entries = []
    suite_ids_failed = set()
    suite_ids_not_started = set()
    has_active_pending = False
    found_required = [False, False]
    unconfirmed_required = [False, False]
    unlinked_required = [False, False]

    if mergeable is False:
        entries.append(
            {
                "name": "merge conflict",
                "state": "failed",
                "detail": "конфликт с базовой веткой: проверки PR не запускаются",
            }
        )

    for check in sorted(latest_checks, key=lambda c: (c.get("name") or "", c.get("id") or 0)):
        name = check.get("name") or "(unnamed check)"
        status = (check.get("status") or "").lower()
        conclusion = (check.get("conclusion") or "").lower()
        suite_id = (check.get("check_suite") or {}).get("id") if isinstance(check.get("check_suite"), dict) else None
        anns = annotations_by_id.get(check.get("id"), [])
        output = check.get("output") or {}
        owner = check["_owner"]

        if owner == "unconfirmed":
            entries.append({"name": name, "state": "pending",
                            "detail": f"принадлежность PR не подтверждена: {check['_reason']}"})
            has_active_pending = True
            # 5.2.2 (contract 15.2): the pending of a required check that cannot be tied to the PR is its verdict - no
            # "не создана" next to it
            for idx, (_, name_matches, _, _) in enumerate(required_specs):
                unconfirmed_required[idx] = unconfirmed_required[idx] or name_matches(name)
            continue

        for idx, (_, name_matches, _, _) in enumerate(required_specs):
            unlinked_required[idx] = unlinked_required[idx] or (check.get("_unlinked") and name_matches(name))
        matched_req = False
        if is_actions_check(check) and owner == "own":
            for idx, (_, name_matches, _, gives) in enumerate(required_specs):
                if name_matches(name) and gives(check):
                    found_required[idx] = True
                    matched_req = True

        if status != "completed":
            entries.append({"name": name, "state": "pending", "detail": status or "pending"})
            has_active_pending = True
        elif conclusion == "startup_failure":
            reason = not_started_reason(check, anns, output, jobs_by_id) or "startup_failure"
            entries.append({"name": name, "state": "not-started", "detail": reason})
            if suite_id is not None:
                suite_ids_not_started.add(suite_id)
        elif conclusion in PASS_CONCLUSIONS:
            if matched_req and conclusion != "success":
                entries.append(
                    {
                        "name": name,
                        "state": "failed",
                        "detail": f"обязательная проверка {name} не выполнена ({conclusion})",
                    }
                )
                if suite_id is not None:
                    suite_ids_failed.add(suite_id)
            else:
                entries.append({"name": name, "state": "passed", "detail": conclusion})
        else:
            reason = not_started_reason(check, anns, output, jobs_by_id)
            if reason is not None:
                entries.append({"name": name, "state": "not-started", "detail": reason})
                if suite_id is not None:
                    suite_ids_not_started.add(suite_id)
            else:
                detail = first_failure_detail(anns, output)
                entries.append(
                    {
                        "name": name,
                        "state": "failed",
                        "detail": f"{conclusion}: {detail}" if detail else (conclusion or "failed"),
                    }
                )
                if suite_id is not None:
                    suite_ids_failed.add(suite_id)

    for run in sorted(selected_runs, key=lambda r: (run_label(r), r.get("event") or "", r.get("id") or 0)):
        name = run_label(run)
        status = (run.get("status") or "").lower()
        conclusion = (run.get("conclusion") or "").lower()
        suite_id = run.get("check_suite_id")
        if owner_of(owners, run.get("id")) == "unconfirmed":
            entries.append({"name": name, "state": "pending",
                            "detail": f"принадлежность PR не подтверждена: {reason_of(run.get('id'))}"})
            has_active_pending = True
        elif status != "completed":
            entries.append({"name": name, "state": "pending", "detail": status or "pending"})
            has_active_pending = True
        elif conclusion == "startup_failure":
            covered = (suite_id in suite_ids_not_started) if suite_id is not None else any(
                e["name"] == name and e["state"] == "not-started" for e in entries
            )
            if not covered:
                detail = KIT_STARTUP_HINT if is_kit_workflow(run) else "startup_failure"
                entries.append({"name": name, "state": "not-started", "detail": detail})
        elif conclusion in FAIL_CONCLUSIONS and (
            suite_id is None or (suite_id not in suite_ids_failed and suite_id not in suite_ids_not_started)
        ):
            entries.append({"name": name, "state": "failed", "detail": conclusion})

    has_missing_pending = False
    for idx, (req_name, _, is_req_wf, _) in enumerate(required_specs):
        if found_required[idx] or unconfirmed_required[idx]:
            continue
        if unlinked_required[idx]:
            # its state is in the entries already; the required check stays pending, after a failure and not-started
            entries.append({"name": req_name, "state": "pending",
                            "detail": "принадлежность PR не подтверждена: у проверки нет ссылки на прогон"})
            has_missing_pending = True
            continue
        req_runs = [r for r in selected_runs if is_req_wf(r) and owner_of(owners, r.get("id")) == "own"]
        unconfirmed = [r for r in selected_runs if is_req_wf(r) and owner_of(owners, r.get("id")) == "unconfirmed"]
        if any((r.get("status") or "").lower() != "completed" for r in req_runs):
            if not any(e["name"] == req_name and e["state"] == "pending" for e in entries):
                entries.append({"name": req_name, "state": "pending", "detail": "обязательная проверка ещё не создана"})
            has_active_pending = True
        elif any(
            (r.get("conclusion") or "").lower() == "startup_failure"
            or (r.get("check_suite_id") is not None and r.get("check_suite_id") in suite_ids_not_started)
            for r in req_runs
        ):
            continue
        elif any(
            (r.get("conclusion") or "").lower() in FAIL_CONCLUSIONS
            or (r.get("check_suite_id") is not None and r.get("check_suite_id") in suite_ids_failed)
            for r in req_runs
        ):
            continue
        elif req_runs:
            entries.append(
                {
                    "name": req_name,
                    "state": "failed",
                    "detail": f"обязательная проверка {req_name} не создана",
                }
            )
        elif unconfirmed:
            entries.append({"name": req_name, "state": "pending",
                            "detail": "обязательная проверка - только из прогона, принадлежность которого PR не "
                                      f"подтверждена: {reason_of(unconfirmed[0].get('id'))}"})
            has_active_pending = True
        else:
            entries.append({"name": req_name, "state": "pending", "detail": "обязательная проверка ещё не создана"})
            has_missing_pending = True

    states = {e["state"] for e in entries}
    if not entries:
        verdict = "pending"
    elif "failed" in states:
        verdict = "failed"
    elif has_active_pending:
        verdict = "pending"
    elif "not-started" in states:
        verdict = "not-started"
    elif has_missing_pending:
        verdict = "pending"
    else:
        verdict = "passed"
    return entries, verdict


def pr_context(repo, pr_doc, branch_prs):
    """What attribute_runs needs to know of the PR: its number and base, its head branch and repository, whether it
    comes from a fork, and the numbers of every PR of its head branch."""
    head = pr_doc.get("head") or {}
    head_repo = (head.get("repo") or {}).get("full_name") if isinstance(head.get("repo"), dict) else None
    return {
        "number": int(pr_doc.get("number")),
        "base": ((pr_doc.get("base") or {}).get("ref") or "").strip(),
        "head_ref": (head.get("ref") or "").strip() or None,
        "head_repo": head_repo,
        "fork": not head_repo or head_repo.lower() != repo.lower(),
        "branch_prs": sorted({int(p.get("number")) for p in branch_prs if p.get("number") is not None}),
    }


def branch_pulls(repo, pr_doc):
    """Every PR of the PR's head branch, closed ones too (GET pulls?head=<owner>:<branch>&state=all)."""
    head = pr_doc.get("head") or {}
    head_repo = head.get("repo") if isinstance(head.get("repo"), dict) else {}
    owner = ((head_repo or {}).get("owner") or {}).get("login") or (head.get("user") or {}).get("login") \
        or repo.split("/")[0]
    ref = (head.get("ref") or "").strip()
    if not ref:
        return []
    head_filter = urllib.parse.quote(f"{owner}:{ref}", safe=":/")
    docs = gh_api_json(f"repos/{repo}/pulls?head={head_filter}&state=all&per_page=100", paginate=True)
    return collect_paged_list(docs, "pulls")


def fetch_pr_ci(repo, pr_number):
    """Fetches PR metadata (before and after checks), the PRs of its head branch, workflow runs, check runs,
    annotations, and job steps."""
    pr_before = gh_api_json(f"repos/{repo}/pulls/{pr_number}")[0]
    head_sha = ((pr_before.get("head") or {}).get("sha") or "").strip()
    if not head_sha:
        raise ApiError(f"PR #{pr_number} in {repo} returned no head.sha")
    pr = pr_context(repo, pr_before, branch_pulls(repo, pr_before))
    runs_before = collect_paged_list(
        gh_api_json(f"repos/{repo}/actions/runs?head_sha={head_sha}", paginate=True), "workflow_runs"
    )
    # 5.2.2 (contract 14.2): every check of the commit - the default filter=latest keeps one check per name, and after a
    # re-run of an older run its check stood in for the one of the newer run this script selects
    check_docs = gh_api_json(f"repos/{repo}/commits/{head_sha}/check-runs?filter=all", paginate=True)
    check_runs = collect_paged_list(check_docs, "check_runs")
    owners_before = attribute_runs(runs_before, pr)
    _, superseded_before, set_aside_before = partition_workflow_runs(runs_before, check_runs, owners_before)
    active_checks = filter_superseded_checks(check_runs, superseded_before, set_aside_before, owners_before, pr)
    runs_by_id = {str(r.get("id")): r for r in runs_before if r.get("id") is not None}
    latest_checks = latest_by_key(attributed_checks(active_checks, runs_by_id, owners_before, pr,
                                                    marked_kit_names(check_runs, pr)), check_group_key)
    annotations_by_id = {}
    jobs_by_id = {}
    for check in latest_checks:
        cid = check.get("id")
        status = (check.get("status") or "").lower()
        conclusion = (check.get("conclusion") or "").lower()
        output = check.get("output") or {}
        count = output.get("annotations_count") or 0
        if cid is not None and status == "completed" and conclusion not in PASS_CONCLUSIONS:
            if count > 0:
                ann_docs = gh_api_json(f"repos/{repo}/check-runs/{cid}/annotations", paginate=True)
                annotations_by_id[cid] = collect_paged_list(ann_docs, "annotations")
            if is_actions_check(check) and infra_not_started_message(annotations_by_id.get(cid, []), output):
                jobs_by_id[cid] = gh_api_json(f"repos/{repo}/actions/jobs/{cid}")[0]
    runs_after = collect_paged_list(
        gh_api_json(f"repos/{repo}/actions/runs?head_sha={head_sha}", paginate=True), "workflow_runs"
    )
    pr_after = gh_api_json(f"repos/{repo}/pulls/{pr_number}")[0]
    head_sha_after = ((pr_after.get("head") or {}).get("sha") or "").strip()
    if not head_sha_after:
        raise ApiError(f"PR #{pr_number} in {repo} returned no head.sha on re-read")
    head_changed = head_sha_after != head_sha
    base_before = ((pr_before.get("base") or {}).get("ref") or "").strip() or None
    base_after_doc = pr_after.get("base") or pr_before.get("base") or {}
    base_ref = (base_after_doc.get("ref") or "").strip() or None
    base_changed = bool(base_before and base_ref and base_before != base_ref)
    state_changed = base_changed or workflow_runs_snapshot(runs_before) != workflow_runs_snapshot(runs_after)
    base_repo = base_after_doc.get("repo") if isinstance(base_after_doc.get("repo"), dict) else {}
    default_branch = (base_repo.get("default_branch") or "").strip() or None
    mergeable = pr_after.get("mergeable")
    if mergeable is None:
        mergeable = pr_before.get("mergeable")
    return {
        "head_sha": head_sha,
        "check_runs": check_runs,
        "workflow_runs": runs_after,
        "annotations_by_id": annotations_by_id,
        "jobs_by_id": jobs_by_id,
        "state_changed": state_changed,
        "head_changed": head_changed,
        "mergeable": mergeable,
        "base_ref": base_ref,
        "default_branch": default_branch,
        "owners": attribute_runs(runs_after, pr),
        "pr": pr,
    }


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="surrogateescape")
    ap = argparse.ArgumentParser(description="Classify CI checks on a PR head commit via gh api.")
    ap.add_argument("--pr", required=True, type=int, help="Pull request number.")
    ap.add_argument("--repo", help="GitHub repository in owner/repo form (default: GH_REPO, the GitHub address of "
                                   "origin, then gh repo view).")
    args = ap.parse_args(argv)
    if args.pr < 1:
        sys.stderr.write(f"ci_status: --pr must be a positive integer, got {args.pr}\n")
        return 2
    try:
        repo = resolve_repo(args.repo)
        pr_ci = fetch_pr_ci(repo, args.pr)
    except ApiError as exc:
        sys.stderr.write(f"ci_status: {exc}\n")
        return 2
    entries, verdict = classify_entries(
        pr_ci["check_runs"],
        pr_ci["workflow_runs"],
        pr_ci["annotations_by_id"],
        pr_ci["jobs_by_id"],
        state_changed=pr_ci["state_changed"],
        head_changed=pr_ci["head_changed"],
        mergeable=pr_ci["mergeable"],
        base_ref=pr_ci["base_ref"],
        default_branch=pr_ci["default_branch"],
        owners=pr_ci["owners"],
        pr=pr_ci["pr"],
    )
    print(f"PR #{args.pr} ({repo} @ {pr_ci['head_sha'][:12]}):")
    others = sorted(rid for rid, (owner, _) in pr_ci["owners"].items() if owner == "other")
    if others:
        print(f"  (runs of another PR or head on this commit, left out: {', '.join(others)})")
    if not entries:
        print("  (no checks or workflow runs reported yet)")
    for entry in entries:
        detail = f" ({entry['detail']})" if entry.get("detail") else ""
        print(f"  {entry['name']}: {entry['state']}{detail}")
    print(f"ci_status: {verdict}")
    return EXIT_CODES[verdict]


if __name__ == "__main__":
    sys.exit(main())
