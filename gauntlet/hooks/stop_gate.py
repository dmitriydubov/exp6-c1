#!/usr/bin/env python3
"""Stop / SubagentStop gate for the gauntlet (Claude Code hook).

An agent may not finish while the gauntlet is red.

  stop_gate.py --record-start                              # SessionStart: remember the working tree
  stop_gate.py --task gauntletFast [--max-attempts 3]      # Stop / SubagentStop
  stop_gate.py --run-logged gauntletFast [--log <log>] [--module <dir>] [--timeout <s>, 0 = no limit]
                                                           # run Gradle into default or --log + content stamp
  stop_gate.py --verify-green gauntletFast [--log <log>] [--module <dir>]  # read-only check of green stamped log
  stop_gate.py --diff-digest <base> [--since <rev>] [--list]  # read-only M=<count> sha256=<16 hex> (+ delta/paths)
  stop_gate.py --verify-ran gauntlet --journal <journal>  # CI: did Gradle run every gate task?
  stop_gate.py --classify-run gauntlet --exit-code <rc> --log <output> --journal <journal>  # CI: pass|fail|infra_error

The gate runs only when the content of the working tree differs from what it was when the session
started (the developer's pre-existing uncommitted work does not count, and committing it changes
nothing) and that exact content has not been verified before - so questions and read-only turns cost
nothing, and a red result is not re-run until something changes. A turn that changed nothing but
uncommitted feature files never runs the gate: the draft specification waits for the human, not for the
gauntlet; once the feature files are committed (`spec:`), the full gate runs so the session cannot stop
right after freezing the spec without implementing it. While uncommitted feature changes wait for the
human's approval in the chat, the acceptance tests are left out of the run (the agent must be able to
stop and ask), but every other check still runs. On red it exits 2 and feeds the failing lines back to
the agent, which keeps working. After --max-attempts consecutive red stops it lets the agent stop and
warns instead, so a session can never loop forever.

A green `--run-logged` run counts as the gate's own: it leaves its stamp in the hook's state directory
(.git/gauntlet-hook, where the agent does not write), and the gate takes it instead of running Gradle again when the
task covers the gate's (gauntlet covers gauntletFast and mutationGate), every affected build has the stamped content
and Gradle would get the same program and environment. A stamp next to the log (/tmp) is never taken. --log is given
once, and names a file outside the repository and outside the user's configuration of the agent tools (USER_CONFIG).
A --run-logged run takes the stamps of the tasks that cover its task and of those it covers out of the state
directory while it runs: green on the same content and in the same environment it puts them back, red or cut short
it leaves them removed (set_aside_stamps). Its own stamp and theirs are written under one lock and only while the
run still holds the turn: a run that another --run-logged of the same build overtook writes nothing (settle_stamps).

Humans can switch it off for a session:  GAUNTLET_STOP_HOOK=off (environment variable at start-up)
Extra Gradle arguments (e.g. --offline):  GAUNTLET_GRADLE_ARGS="--offline"
"""
import argparse
import contextlib
import errno
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

try:
    import fcntl
except ImportError:                 # no flock: the stamps of related tasks are taken away and never put back
    fcntl = None

sys.dont_write_bytecode = True

# buildSrc is build logic too: IntegrityCheck scans it, so a change there must reach the gate, not only CI
BUILD_FILES = ["src", "gradle", "buildSrc", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
               "gradle.properties"]
PROPERTIES = "gauntlet/config/gauntlet.properties"
DEFAULT_FEATURES = "src/acceptanceTest/resources/features"
# an uncommitted spec draft waits for the human: what runs the feature files waits with it (the risk census judges the
# tagged scenarios too, so it waits as a whole). 5.2.2: riskTest enters the graph of gauntletFast only through
# riskCoverage and riskCensus - left out with them, Gradle drops it, and the hook must not ask for it
SPEC_DEPENDENT_TASKS = ["acceptanceTest", "acceptanceCheck", "riskAcceptanceTest", "riskCoverage", "riskCensus",
                        "riskTest"]
# "module" in gauntlet.properties: the Gradle build directories inside a monorepo, comma-separated
# ("" = one build at the repository root). Gradle runs in each changed module; every path below is
# relative to the repository root.
MODULES = []
WATCHED = list(BUILD_FILES) + ["gauntlet"]
INPUT_KEYS = ["acceptance.inputs", "test.inputs"]   # files the tests read outside the source sets
WAIVERS_KEY, WAIVERS_DEFAULT = "risk.waivers", "risk-waivers.txt"   # the waivers riskCensus reads (risks.gradle)
INPUTS = []          # those files and the waivers, relative to the repository root: watched even when missing
LOCK_WAIT_S = 1500
REPORT_DIRS = ["build/test-results", "build/reports"]   # newer files here = the agent ran Gradle itself
INTERESTING = re.compile(
    r"^(CRAP FAIL|DUPLICATE|DRY gate: FAILED|INTEGRITY|GHERKIN (VACUOUS|LOOKUP|ERROR)|"
    r"MUTANT (SURVIVED|ERROR)|SURVIVED|NO_COVERAGE|RUN_ERROR|MEMORY_ERROR|NON_VIABLE|mutationGate: |"
    r"\s+\S+#\S+ \w+Mutator\w*$|ACCEPTANCE (SKIPPED|F2|ERROR)|WARNING .*mutation sites|"
    r"\[ERROR\]|\[ant:checkstyle\]|> Task .*FAILED|.*\bFAILED$|Execution failed for task|"
    r".*[A-Za-z](Exception|Error)(:|\s|$)|.*expected:?\s|Caused by|Architecture Violation|Rule '|"
    r"\s+at [a-z][\w.$]*\(\w+Test\.java:\d+\)|.*tests? completed, \d+ failed|gauntlet: |gauntlet scope: empty - |"
    r"risk(?:Census|Probes): |\s+risk-[a-z]+(?:-[a-z]+)* \S)")
NOISE = re.compile(r"^(Picked up (JAVA_TOOL_OPTIONS|_JAVA_OPTIONS|JDK_JAVA_OPTIONS)|"
                   r"> Task .*(UP-TO-DATE|NO-SOURCE|SKIPPED)$|\s*$)")
CONTINUATION_MARGIN_S = 10 * 60   # added to the total run budget (modules * timeout): a slow Gradle run must not reset the counter
# What a verdict of the gate rests on: the task the hook (or CI) runs and every gauntlet task under it, as
# gauntlet/gauntlet.gradle wires them; 5.3.1: by the journal of task outcomes (gradle/journal.gradle), not the console.
GATE_TASKS = {
    "gauntletQuick": ["gauntletScope", "integrityCheck", "checkstyleGate", "pmdGate", "test", "archTest",
                      "testCensus", "jacocoTestReport", "crapGate", "cpdReport", "dryGate"],
    "gauntletFast": ["gauntletScope", "integrityCheck", "checkstyleGate", "pmdGate", "test", "archTest", "testCensus",
                     "acceptanceTest", "acceptanceCheck", "jacocoTestReport", "crapGate", "cpdReport", "dryGate",
                     "riskTest", "riskAcceptanceTest", "riskCoverage", "riskCensus", "riskProbes"],
    "mutationGate": ["gauntletScope", "pitest", "pitSummary"],
    "gherkinMutation": ["gauntletScope", "acceptanceTest", "gherkinMutants", "gherkinMutantsRun"],
    "gauntlet": ["gauntletFast", "mutationGate", "gherkinMutation"],
}
# 5.3.1: the variable that names a run's journal; the outcomes of a task's record
JOURNAL_VAR = "GAUNTLET_TASK_JOURNAL"
OUTCOMES = {"EXECUTED", "UP-TO-DATE", "FROM-CACHE", "SKIPPED", "NO-SOURCE", "FAILED"}
# 5.2.2 (contract 15.4): the tasks only the kit creates - a project that printed one of them is guarded. test,
# archTest, acceptanceTest, pitest, jacocoTestReport and cpdReport are names a build has without the kit too
KIT_TASKS = {"gauntletScope", "integrityCheck", "testCensus", "acceptanceCheck", "crapGate", "dryGate", "checkstyleGate",
             "pmdGate", "censusListener", "riskListener", "riskTest", "riskAcceptanceTest", "riskCoverage", "riskCensus",
             "riskProbeClasses", "riskProbes", "gherkinMutants", "gherkinMutantsRun", "gherkinMutation", "pitSummary",
             "mutationGate", "gauntletPitImpact", "gauntletInfo", "gauntletQuick", "gauntletFast", "gauntlet"}
# Gates with no onlyIf of the kit's own and no outputs: Gradle executes them on every run. SKIPPED, NO-SOURCE,
# UP-TO-DATE or FROM-CACHE there means the build switched them off - tasks.named('integrityCheck') { enabled = false }
# after apply, an onlyIf of its own, an empty input that skips, outputs that are up to date - and the skipped
# integrityCheck cannot name the line that skipped it.
MUST_EXECUTE = {"gauntletScope", "integrityCheck", "testCensus", "acceptanceCheck", "crapGate", "dryGate",
                "riskCensus", "gherkinMutants", "gherkinMutation"}
# Gates the kit itself skips when there is nothing to judge: SKIPPED counts as run only with the kit's own line
KIT_SKIPS = {"checkstyleGate", "pmdGate", "cpdReport", "acceptanceTest", "riskTest", "riskAcceptanceTest", "riskCoverage",
             "riskProbes", "pitest", "pitSummary", "gherkinMutantsRun"}
# 5.2.2: riskProbes has no output a gate reads (outputs.upToDateWhen { false }): NO-SOURCE (a filter on the task),
# UP-TO-DATE, FROM-CACHE and SKIPPED count as run only with the kit's own line
KIT_RUNS_ONLY = {"riskProbes"}
# 5.2.2: the risk-* tests and their coverage leave this build's data on disk when UP-TO-DATE or FROM-CACHE (ranInThisBuild
# in gauntlet/gradle/risks.gradle) - a run; NO-SOURCE and SKIPPED count as run only with the kit's own line
KIT_SKIPS_NO_SOURCE = {"riskTest", "riskAcceptanceTest", "riskCoverage"}
NOT_A_RUN = {"NO-SOURCE", "UP-TO-DATE", "FROM-CACHE", "SKIPPED"}
JUDGEMENT_GATES = {"integrityCheck", "checkstyleGate", "pmdGate", "test", "archTest", "testCensus",
                   "acceptanceTest", "acceptanceCheck", "crapGate", "dryGate", "riskTest", "riskAcceptanceTest",
                   "riskCensus", "riskProbes", "pitest", "pitSummary",
                   "gherkinMutants", "gherkinMutantsRun", "gherkinMutation"}
INFRA_ERROR_LINE = re.compile(
    r"(?:Could not resolve all (?:files|dependencies|artifacts|task dependencies) for configuration|"
    r"Could not download [^\s]+|Could not (?:GET|HEAD) 'https?://|"
    r"Received status code (?:401|403|407|408|429|5\d\d) from server|"
    r"A problem occurred (?:configuring|evaluating) |"
    r"Gradle build daemon disappeared unexpectedly|The daemon has terminated unexpectedly|"
    r"Unable to start the daemon process|Connected to daemon .* was lost|"
    r"Cannot connect to the Docker daemon|gauntlet: timed out waiting for |"
    r"java\.lang\.OutOfMemoryError|finished with non-zero exit value (?:[2-9]|\d{2,})|"
    r"gauntlet: gherkinMutantsRun shard \S+ failed with exit code)",
    re.M,
)
# What reaches Gradle besides the tree and changes a build: the extra arguments of the hook, project properties and
# system properties (ORG_GRADLE_*, GRADLE_OPTS, the JVM options), the JDK and the gate's JDK, the Gradle home with its
# init scripts, the CI mode the scripts read, and the variables the project declares as test inputs (test.env,
# acceptance.env). A --run-logged stamp counts for the gate only when they are the same as the gate's own.
GRADLE_ENVIRONMENT = re.compile(r"^(?:GAUNTLET_GRADLE_ARGS|GAUNTLET_GATE_JAVA_HOME|GRADLE_USER_HOME|GRADLE_OPTS|"
                                r"JAVA_OPTS|JAVA_HOME|JAVA_TOOL_OPTIONS|_JAVA_OPTIONS|JDK_JAVA_OPTIONS|CI|GITHUB_ACTIONS|"
                                r"ORG_GRADLE_.*)$")
ENV_INPUT_KEYS = ["test.env", "acceptance.env"]     # names of variables the tests read (gauntlet.gradle)
# Revision 4.15: what the Stop hook names as a failure of the environment in a red run - only what the code under test
# does not cause: no Docker daemon, Testcontainers without Docker, a repository or registry that cannot be reached
# (network, DNS, rate limit). A build script that does not evaluate, a coordinate that does not resolve, a timeout of
# the application's own client and an OutOfMemoryError may well be the agent's change: they get the usual message
# (INFRA_ERROR_LINE above stays what it was - the CI parity classifier and the green-log check read it).
ENVIRONMENT_FAILURE_LINE = re.compile(
    r"^.*(?:Cannot connect to the Docker daemon|Is the docker daemon running|"
    r"Could not find a valid Docker environment|docker\.sock: connect: |"
    r"Could not (?:GET|HEAD) 'https?://|Error response from daemon: (?:Get|Head) \"https?://|toomanyrequests: |"
    r"Temporary failure in name resolution|Name or service not known|dial tcp: lookup \S+.*no such host).*$",
    re.M,
)


class GivenOnce(argparse.Action):
    """An option that may be given once, in every spelling argparse takes for it (--log x, --log=x, the prefix --lo).
    Of several argparse keeps the last, and guard.py judges the first: `--log /tmp/ok.log --log <a protected file>`
    passed the guard and wrote the second."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            name = self.option_strings[0]
            parser.exit(2, f"gauntlet: {name} is given more than once (a prefix such as {name[:-1]} counts too): "
                           f"name one file.\n")
        setattr(namespace, self.dest, values)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--record-start", action="store_true")
    ap.add_argument("--task", default="gauntletFast")
    ap.add_argument("--max-attempts", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=1500)
    ap.add_argument("--run-logged", metavar="TASK", help="run Gradle TASK into --log and record a content-bound stamp on green")
    ap.add_argument("--verify-green", metavar="TASK", help="read-only check: does a green stamped log match the current tree?")
    ap.add_argument("--diff-digest", metavar="BASE", help="read-only canonical changed-file count and 16-hex SHA-256 against BASE")
    ap.add_argument("--since", metavar="REV", help="with --diff-digest, classify PR paths as CHANGED/UNCHANGED since REV")
    ap.add_argument("--list", action="store_true", help="with --diff-digest, also print the sorted UTF-8 paths")
    ap.add_argument("--module", help="guarded build directory relative to repository root (optional when cwd is inside it)")
    ap.add_argument("--verify-ran", metavar="TASK", help="judge the Gradle output in --log: did it run every gate task of TASK")
    ap.add_argument("--classify-run", metavar="TASK", help="classify the Gradle run in --log into pass, fail or infra_error")
    ap.add_argument("--exit-code", type=int, default=0, help="the exit code of Gradle for --classify-run")
    ap.add_argument("--journal", help="the journal of the run --verify-ran / --classify-run judge")
    ap.add_argument("--log", action=GivenOnce,
                    help="the Gradle output that --run-logged / --verify-green / --verify-ran / --classify-run uses")
    opts = ap.parse_args()
    if opts.list and opts.diff_digest is None:
        sys.stderr.write("gauntlet: --list requires --diff-digest <base>\n")
        return 2
    if opts.since is not None and opts.diff_digest is None:
        sys.stderr.write("gauntlet: --since requires --diff-digest <base>\n")
        return 2
    if opts.diff_digest is not None:
        return diff_digest(opts.diff_digest, opts.list, opts.since)
    if (opts.classify_run or opts.verify_ran) and not opts.journal:
        sys.stderr.write("gauntlet: --verify-ran and --classify-run need --journal <file>\n")
        return 2
    if opts.classify_run:
        return classify_run(opts.classify_run, opts.exit_code, opts.log, opts.journal)
    if opts.verify_ran:
        return verify_ran(opts.verify_ran, opts.journal)
    if opts.verify_green:
        return verify_green(opts.verify_green, opts.log, opts.module)
    if opts.run_logged:
        return run_logged(opts.run_logged, opts.log, opts.module, opts.timeout)
    try:
        event = json.load(sys.stdin)
    except Exception:
        event = {}
    project = os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or os.getcwd()
    os.chdir(project)
    configure_module()
    state = state_dir()
    if state is None:
        # no .git/gauntlet-hook: no attempts to count, no gate - said aloud (a silent 0 read as green)
        if not opts.record_start and os.environ.get("GAUNTLET_STOP_HOOK", "").lower() != "off":
            print(json.dumps({"systemMessage":
                              f"[gauntlet] {opts.task} did NOT run: {project} is not inside a git repository, or git "
                              f"cannot keep the hook's state there (.git/gauntlet-hook). Nothing was checked - say so "
                              f"in your report."}))
        return 0
    session = safe(event.get("session_id", "unknown"))
    if opts.record_start:
        start_file = os.path.join(state, session + ".start")
        if not os.path.exists(start_file):
            write(start_file, json.dumps({"head": git("rev-parse", "HEAD"), "tree": tree_fingerprint(),
                                          "dirty": dirty_files()}))
        return 0
    if os.environ.get("GAUNTLET_STOP_HOOK", "").lower() == "off":
        return 0
    return gate(opts, event, state, session)


def gate(opts, event, state, session):
    start_file = os.path.join(state, session + ".start")
    try:
        start = json.loads(read(start_file))
    except ValueError:
        start = None
    if not isinstance(start, dict) or not isinstance(start.get("head"), str) or not start.get("head"):
        # SessionStart recorded no baseline, or the file is not what it wrote: HEAD as the baseline would hide every
        # commit of the session (nothing changed -> the agent stops unchecked). Everything since the branch left the
        # base counts instead; with no merge base, everything in the tree does
        start = {"head": fallback_baseline(), "tree": None}
        try_write(start_file, json.dumps(start))
    tree = tree_fingerprint()
    if tree == start.get("tree"):
        return 0  # nothing changed in this session
    changed = changed_paths(start.get("head", ""))
    # the developer's own uncommitted work from before the session is not the agent's change (unless touched since)
    baseline = start.get("dirty") or {}
    changed.update(baseline)  # a pre-existing dirty path restored to HEAD is still a change made in this session
    changed = {p for p in changed if baseline.get(p) != file_hash(p)}
    if not changed:
        return 0
    daily = event.get("profile") == "daily"
    features = features_dirs()
    pending = False if daily else specs_pending_approval(features)
    if pending and all(any(("/" + p).startswith("/" + f + "/") for f in features) for p in changed):
        return 0  # only an uncommitted spec draft changed: it waits for the human's approval, not for the gauntlet
    affected = affected_modules(changed)
    if not affected:
        return 0  # nothing inside a guarded build changed
    excluded = SPEC_DEPENDENT_TASKS if pending else []
    key = session + "-" + safe(event.get("agent_id") or "main")
    fingerprint = hashlib.sha256((opts.task + ("|pending" if pending else "") + "|".join(affected) + tree).encode()).hexdigest()
    is_agy = bool(event.get("agy") or event.get("vendor") == "agy")
    is_subagent = event.get("hook_event_name") == "SubagentStop"
    raw_sid = event.get("session_id")
    req_sid = raw_sid if isinstance(raw_sid, str) and raw_sid.strip() else ""
    live_desc = live_logged_run_desc(state, affected, opts.task, None if (is_agy or is_subagent) else req_sid)
    if live_desc is not None:
        live_rc = handle_live_logged_run(opts, event, state, key, affected, tree, live_desc)
        if live_rc is not None:
            return live_rc
    green_file = os.path.join(state, "last-green-" + safe(opts.task))
    # The last-stop mark (code tree without the spec | pending/approved | ok/red) remembers the state in
    # which this agent was last allowed to stop. Same code since then = this turn changed only an uncommitted
    # spec draft (or nothing): the question to the human must not wait for Gradle. Once the spec is committed
    # (not pending), any unverified tree - including a spec committed in a single turn - must run the gate;
    # the last stop released a RED result - remind the agent, and re-run when it ran Gradle itself since
    # (newer test reports) unless a spec draft is waiting for the human, whose question goes first.
    code_tree = tree if daily else tree_fingerprint(exclude=features)
    state_tag = "pending" if pending else "approved"
    stop_mark = os.path.join(state, key + ".last-stop")
    last = read(stop_mark).split("|")
    if len(last) == 3 and last[0] == code_tree and not (last[1] == "pending" and not pending):
        if last[2] == "ok" and (pending or read(green_file) == fingerprint):
            try_write(stop_mark, f"{code_tree}|{state_tag}|ok")
            return 0
        if last[2] == "red" and (pending or not newer_than(mtime(stop_mark), REPORT_DIRS)):
            try_write(stop_mark, f"{code_tree}|{state_tag}|red")
            print(json.dumps({"systemMessage":
                              f"[gauntlet] reminder: {opts.task} was still RED when you were last allowed to stop and the "
                              f"code has not changed since. The work is NOT done - say so in your report."}))
            return 0
    if read(green_file) == fingerprint:
        try_write(stop_mark, f"{code_tree}|{state_tag}|ok")
        return 0
    attempts_file = os.path.join(state, key + ".attempts")
    red_file = os.path.join(state, "last-red-" + safe(opts.task))
    note = (" Acceptance tests were left out, and the risk census with them: the changed feature files wait for the "
            "human's approval in the chat (commit them only after the human said yes).") if pending else ""
    if logged_green(state, opts.task, affected):
        # the agent's own green --run-logged on exactly this content: the same as a green run of the gate
        try_write(green_file, fingerprint)
        try_write(stop_mark, f"{code_tree}|{state_tag}|ok")
        remove(attempts_file)
        remove(red_file)
        if pending:
            print(json.dumps({"systemMessage": f"[gauntlet] {opts.task} is green (your --run-logged run).{note}"}))
        return 0
    logs = [log_file(m, opts.task) for m in affected]
    # Judge each module's cache against its OWN reports: a recent Gradle run in module B must not be
    # compared with module A's log (the old min(logs) vs all REPORT_DIRS conflated the two modules).
    # isfile: a log path that is a directory reads as "" - a cached red without its causes
    cached = read(red_file) == fingerprint and all(usable_cached_hook_log(l) for l in logs) \
        and not any(newer_than(mtime(log_file(m, opts.task)), module_report_dirs(m)) for m in affected)
    if cached:
        code, output = 1, "\n".join(read(l) for l in logs)   # nothing changed since the last red run: no re-run
    else:
        code, output = run_all(affected, opts.task, excluded, opts.timeout)
    log_path = ", ".join(logs)
    if code == 0:
        try_write(green_file, fingerprint)
        try_write(stop_mark, f"{code_tree}|{state_tag}|ok")
        remove(attempts_file)
        remove(red_file)
        if pending:
            print(json.dumps({"systemMessage": f"[gauntlet] {opts.task} is green.{note}"}))
        return 0
    try_write(red_file, fingerprint)
    try:
        attempts = next_attempt(attempts_file, event, opts.timeout, len(affected))
    except OSError:
        attempts = opts.max_attempts + 1
    if attempts > opts.max_attempts:
        remove(attempts_file)
        try_write(stop_mark, f"{code_tree}|{state_tag}|red")
        print(json.dumps({"systemMessage":
                          f"[gauntlet] {opts.task} is still RED after {opts.max_attempts} attempts - stopping anyway. "
                          f"The work is NOT done: say so in your report, with the causes; see {log_path}.{note}"}))
        return 0
    environment = ENVIRONMENT_FAILURE_LINE.search(output)
    if environment:
        cause = (f". This looks like a failure of the environment, not of the code - `{environment.group(0).strip()[:300]}`"
                 f": restore the environment (Docker, the network) and run again, or report it. If the cause is your own "
                 f"change of the build, the dependencies or the tests, fix that. Do not weaken tests, specs or checks.")
    else:
        cause = ". You cannot finish yet: fix the causes below. Do not weaken tests, specs or checks."
    sys.stderr.write(
        f"[gauntlet] ./gradlew {opts.task} is RED (attempt {attempts}/{opts.max_attempts}){cause}{note}"
        f"\n\n{summarize(output)}\n\nFull log: {log_path}\n")
    return 2


MAX_LIVE_RELEASES = 3
LIVE_LOCK_RETRY_S = 2.0


def flock_within(fd, operation, deadline=None):
    """flock without waiting, tried again while the file is busy (EAGAIN, EWOULDBLOCK) for at most LIVE_LOCK_RETRY_S
    seconds - or, with `deadline` (a value of time.monotonic()), until then: the caller has one time for several
    files. None when the lock is held, else why it is not: a holder that stays ("busy after 2s"), or an error that
    is no busy file - waiting for that one would only lose the time. The pause between two tries grows from 1 ms to
    20 ms: a holder that goes at once (another probe, another Stop of the session) costs a millisecond."""
    if deadline is None:
        deadline = time.monotonic() + LIVE_LOCK_RETRY_S
    pause = 0.001
    while True:
        try:
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
            return None
        except OSError as e:
            if e.errno not in (errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)):
                return e.strerror or str(e)
            if time.monotonic() >= deadline:
                return f"busy after {LIVE_LOCK_RETRY_S:g}s"
            time.sleep(pause)
            pause = min(pause * 2, 0.02)


def live_releases_file(state, key):
    """The count of the releases a session's main agent got while its --run-logged was alive, kept by session key:
    {"tree", "count"} - the tree the count is for. Another tree starts the count with 1; nothing else does: a green
    result of any kind leaves it, and so does the end of a run. A file of an earlier revision, which kept more fields
    beside the two, reads as the count of its tree."""
    return os.path.join(state, key + ".live-releases")


@contextlib.contextmanager
def live_releases_lock(state, key):
    """The lock of one session key (flock on <key>.live-releases.lock): the count is read, checked against the limit
    and raised only under it, so Stop events of one session that overlap get 1, 2, 3 and then the former path - not
    the same number each. It is taken without waiting and tried again for at most LIVE_LOCK_RETRY_S: a holder from
    outside must not hang the hook. Yields False when the lock cannot be had, and stderr says why: the caller then
    releases nothing."""
    fd, why = None, "no flock on this platform"
    if fcntl is not None:
        try:
            fd = os.open(live_releases_file(state, key) + ".lock",
                         os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
            why = flock_within(fd, fcntl.LOCK_EX) if stat.S_ISREG(os.fstat(fd).st_mode) else "not a regular file"
        except OSError as e:
            why = e.strerror or str(e)
    if why is not None:
        sys.stderr.write(f"gauntlet: no lock on the count of live releases ({live_releases_file(state, key)}.lock: "
                         f"{why}): the count stays as it is\n")
    try:
        yield why is None
    finally:
        if fd is not None:
            os.close(fd)


def read_live_releases(rel_file):
    """The count as the gate wrote it, or None: no file, or not what the gate writes."""
    try:
        stored = json.loads(read(rel_file))
    except ValueError:
        return None
    count = stored.get("count") if isinstance(stored, dict) else None
    if not isinstance(count, int) or isinstance(count, bool) or count < 0 or not isinstance(stored.get("tree"), str):
        return None
    return stored


def pid_alive(pid):
    """True when a process with this pid exists (one of another user too: PermissionError). The pid comes from the
    turn mark, a file: a number that fits no pid (OverflowError, ValueError of os.kill) is no process."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, OverflowError, ValueError):
        return False


def _probe_module_live(dfd, state, module, busy, deadline=None):
    """True when a --run-logged holds the liveness file of the module. The probe first takes the module's .probe file:
    two probes at once would each take the other's exclusive try at .live for a run. That lock is asked for without
    waiting and tried again for at most LIVE_LOCK_RETRY_S, or until `deadline` (flock_within): any process may hold
    the file, and a probe that waited for it kept Stop and SubagentStop from answering. A .probe that cannot be
    opened, is no regular file or stays with its holder gives no answer - False, .live is not tried, stderr says why
    -, and the gate goes on as it does without a live run."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    pfd, lfd = None, None
    probe_name = os.path.basename(live_probe_lock_file(state, module))
    try:
        try:
            try:
                pfd = os.open(probe_name, os.O_RDWR | os.O_CREAT | nofollow | nonblock, 0o600, dir_fd=dfd)
            except OSError:
                pfd = os.open(probe_name, os.O_RDONLY | nofollow | nonblock, dir_fd=dfd)
            os.set_inheritable(pfd, False)
            why = (flock_within(pfd, fcntl.LOCK_EX, deadline) if stat.S_ISREG(os.fstat(pfd).st_mode)
                   else "not a regular file")
        except OSError as e:
            why = e.strerror or str(e)
        if why is not None:
            sys.stderr.write(f"gauntlet: no lock on {live_probe_lock_file(state, module)} ({why}): a live "
                             f"--run-logged of this build is not looked for\n")
            return False
        lfd = os.open(os.path.basename(live_run_lock_file(state, module)), os.O_RDONLY | nofollow | nonblock, dir_fd=dfd)
        if not stat.S_ISREG(os.fstat(lfd).st_mode):
            return False
        fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(lfd, fcntl.LOCK_UN)
        return False
    except OSError as e:
        return lfd is not None and e.errno in busy
    finally:
        if lfd is not None:
            os.close(lfd)
        if pfd is not None:
            os.close(pfd)


def live_logged_run_desc(state, modules, gate_task="gauntletFast", require_session=None):
    """Describe the first `module` with a live, related (and, when required, session-matched) --run-logged, or None.
    The look at all the modules has one LIVE_LOCK_RETRY_S, not one for each: a holder of their .probe files from
    outside delays the hook by that time, however many builds the change touched. When the time is out the modules
    that are left are not looked at - None, the gate goes on as it does without a live run -, and stderr names them."""
    if not state or fcntl is None or not modules:
        return None
    related = set(covering_tasks(gate_task)) | set(covered_tasks(gate_task))
    try:
        dfd = os.open(state, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        busy = (errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN))
        deadline = time.monotonic() + LIVE_LOCK_RETRY_S
        for i, module in enumerate(modules):
            if time.monotonic() >= deadline:
                sys.stderr.write(f"gauntlet: the {LIVE_LOCK_RETRY_S:g}s to look for a live --run-logged are out: "
                                 f"not looked for in {', '.join(modules[i:])}\n")
                break
            if not _probe_module_live(dfd, state, module, busy, deadline):
                continue
            try:
                raw = read_regular_no_follow(dfd, os.path.basename(stamp_turn_file(state, module)))
                info = json.loads(raw.decode("utf-8", "replace"))
            except (OSError, ValueError):
                continue
            if not isinstance(info, dict):
                continue
            pid, task, started = info.get("pid"), info.get("task"), info.get("started")
            if not (pid_alive(pid) and isinstance(task, str) and task in related
                    and isinstance(started, str) and re.fullmatch(r"\d{2}:\d{2}", started)):
                continue
            if require_session is not None:
                turn_session = info.get("session")
                if not (isinstance(turn_session, str) and turn_session.strip()
                        and require_session and turn_session == require_session):
                    continue
            return f"your --run-logged {task} (pid {pid}, started {started})"
    finally:
        os.close(dfd)
    return None


def handle_live_logged_run(opts, event, state, key, affected, tree, live_desc):
    """Release Claude Code's main Stop (<=3/tree) without touching last-green/last-stop/last-red; hold SubagentStop/agy."""
    is_agy = bool(event.get("agy") or event.get("vendor") == "agy")
    is_subagent = event.get("hook_event_name") == "SubagentStop"
    if not is_agy and not is_subagent:
        rel_file = live_releases_file(state, key)
        with live_releases_lock(state, key) as locked:
            if not locked:
                return None
            stored = read_live_releases(rel_file)
            count = (stored["count"] if stored is not None and stored["tree"] == tree else 0) + 1
            if count > MAX_LIVE_RELEASES:
                return None
            try:
                write(rel_file, json.dumps({"tree": tree, "count": count}))
            except OSError:
                return None
        print(json.dumps({"systemMessage":
                          f"[gauntlet] {live_desc} is still running (release {count}/{MAX_LIVE_RELEASES} on this tree; "
                          f"after {MAX_LIVE_RELEASES} releases the gate checks the tree as usual: a green result of this "
                          f"tree counts, otherwise the gate runs Gradle itself): its result is not checked yet. "
                          f"You will be re-invoked when it ends; do not report the work as done before that"}))
        return 0
    attempts_file = os.path.join(state, key + ".attempts")
    try:
        attempts = next_attempt(attempts_file, event, opts.timeout, len(affected))
    except OSError:
        return None
    if attempts > opts.max_attempts:
        remove(attempts_file)
        print(json.dumps({"systemMessage":
                          f"[gauntlet] {live_desc} is still running after {opts.max_attempts} attempts - stopping "
                          f"anyway: its result is not checked yet. Wait for the run to finish; the work is NOT done - "
                          f"say so in your report."}))
        return 0
    if is_agy:
        sys.stderr.write(f"[gauntlet] {live_desc} is still running: wait for it with manage_task (status) "
                         f"before you end the turn (attempt {attempts}/{opts.max_attempts}).\n")
    else:
        sys.stderr.write(f"[gauntlet] {live_desc} is still running: its result is not checked yet "
                         f"(attempt {attempts}/{opts.max_attempts}). Do not end your turn while it runs: "
                         f"wait for the background run to print `exit code:` in its output.\n")
    return 2


EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def fallback_baseline():
    """The commit a session without a recorded baseline is judged against: the merge base of HEAD and the base branch,
    named by its full ref (full_base_ref) - or the empty tree, so that every watched file counts as changed."""
    base = full_base_ref(properties().get("baseRef", "").strip() or "origin/main", run_git)
    merge_base = git("merge-base", base, "HEAD")
    return merge_base or git("hash-object", "-t", "tree", os.devnull) or EMPTY_TREE


def uncommitted_paths():
    paths = set()
    entries = git_bytes("status", "--porcelain", "-z", "--untracked-files=all", "--", *watched()).split(b"\0")
    i = 0
    while i < len(entries):
        raw = entries[i]
        i += 1
        if len(raw) < 4:
            continue
        xy = raw[:2].decode("ascii", "replace")
        paths.add(raw[3:].decode("utf-8", "replace"))
        if ("R" in xy or "C" in xy) and i < len(entries) and entries[i]:
            paths.add(entries[i].decode("utf-8", "replace"))
            i += 1
    return {p for p in paths if p}


def dirty_files():
    """Uncommitted files at session start with their content hash."""
    return {p: file_hash(p) for p in uncommitted_paths()}


def file_hash(path):
    h = hashlib.sha256()
    if not regular_file(path):
        return "<missing>"
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
    except OSError:
        return "<missing>"
    return h.hexdigest()


def regular_file(path):
    """A regular file, also behind a link. What the hook hashes is read to its end: a link to a device or a fifo
    (/dev/zero) would never end the read, and a hook that hangs is cut off by its timeout - the agent stops."""
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return False


def changed_paths(start_head):
    """Paths changed in this session: uncommitted changes plus commits made since the session started."""
    paths = uncommitted_paths()
    if start_head and git("rev-parse", "HEAD") != start_head:
        # --name-status -M -z reports a rename/copy as "R100\0old\0new\0": a committed move across modules
        # touches BOTH ends, so the source module's build must run too, not only the destination's.
        # Pass WATCHED + INPUTS unfiltered - a committed deletion is gone from disk/index/HEAD, and dropping it
        # from the pathspec would hide the deletion and skip the module's build.
        tokens = git_bytes("diff", "--name-status", "-M", "-z", start_head, "HEAD", "--", *(WATCHED + INPUTS)).split(b"\0")
        i = 0
        while i < len(tokens):
            status = tokens[i].decode("ascii", "replace")
            i += 1
            if not status:
                continue
            count = 2 if status[0] in ("R", "C") else 1
            for _ in range(count):
                if i < len(tokens) and tokens[i]:
                    paths.add(tokens[i].decode("utf-8", "replace"))
                i += 1
    return {p for p in paths if p}


def next_attempt(attempts_file, event, timeout, modules=1):
    previous, stamp = 0, 0.0
    raw = read(attempts_file)
    if raw:
        try:
            previous, stamp = int(raw.split()[0]), float(raw.split()[1])
        except (ValueError, IndexError):
            previous = 0
    # Stop: stop_hook_active is set by Claude Code after a blocked stop. SubagentStop: the same field only says
    # whether the subagent has Stop hooks of its own (hooks docs), so its retries are told apart by time.
    # The window must outlast the WHOLE run: run_all runs the task in every affected module sequentially, each
    # up to `timeout`, so the budget is modules * timeout. A run slower than the window would otherwise look
    # like a fresh start and reset the counter to 1 forever (a slow two-module mutationGate must not loop).
    if event.get("hook_event_name") == "Stop" or ("stop_hook_active" in event
                                                  and event.get("hook_event_name") != "SubagentStop"):
        continuing = bool(event.get("stop_hook_active"))
    else:
        continuing = time.time() - stamp < timeout * max(1, modules) + CONTINUATION_MARGIN_S
    attempts = previous + 1 if continuing else 1
    write(attempts_file, f"{attempts} {time.time()}")
    return attempts


def log_file(module, task):
    return os.path.join(module, "build", "gauntlet", f"{task}-hook.log")


def fast_failfast_enabled(task, excluded):
    clean = task.rsplit(":", 1)[-1]
    if clean != "gauntletFast" or os.environ.get("GAUNTLET_FAST_FAILFAST", "1").strip() == "0":
        return False
    quick_set = set(gate_tasks("gauntletQuick"))
    excl_set = {e.rsplit(":", 1)[-1] for e in excluded}
    return not (excl_set & quick_set) and "acceptanceTest" not in excl_set


def _call_run_gradle(task, excluded, timeout, module, custom_log=None, write_stamp=True, report_task=None,
                     logged_run=False, log_dir_fd=None):
    if run_gradle is _REAL_RUN_GRADLE:
        return run_gradle(task, excluded, timeout, module, custom_log=custom_log, write_stamp=write_stamp,
                          report_task=report_task, logged_run=logged_run, log_dir_fd=log_dir_fd)
    return run_gradle(task, excluded, timeout, module)


def run_gradle_fast(task, excluded, timeout, module=".", custom_log=None, write_stamp=True, logged_run=False,
                    log_dir_fd=None):
    """Two-stage fail-fast for gauntletFast: run gauntletQuick first so fast non-container failures never start
    acceptanceTest / Testcontainers; only when stage 1 is green run full gauntletFast with the remaining timeout."""
    if not fast_failfast_enabled(task, excluded):
        return _call_run_gradle(task, excluded, timeout, module, custom_log=custom_log, write_stamp=write_stamp,
                                logged_run=logged_run, log_dir_fd=log_dir_fd)
    clean = task.rsplit(":", 1)[-1]
    quick_task = task[:len(task) - len(clean)] + "gauntletQuick"
    log_path = custom_log or log_file(module, task)
    started = time.monotonic()
    code, _, output = _call_run_gradle(quick_task, excluded, timeout, module, custom_log=custom_log, write_stamp=False,
                                       report_task=task, logged_run=logged_run, log_dir_fd=log_dir_fd)
    if code != 0:
        sp = stamp_path_for(os.path.abspath(log_path))
        if log_dir_fd is not None:
            try:
                unlink_no_follow(log_dir_fd, os.path.basename(sp))
            except OSError:
                pass
        else:
            try:
                hfd = open_hook_log_dir_fd(module, custom_log)
                try:
                    unlink_no_follow(hfd, os.path.basename(sp))
                finally:
                    os.close(hfd)
            except OSError:
                pass
        return code, log_path, output
    remaining = None if timeout is None else max(1, int(timeout - (time.monotonic() - started)))
    return _call_run_gradle(task, excluded, remaining, module, custom_log=custom_log, write_stamp=write_stamp,
                            logged_run=logged_run, log_dir_fd=log_dir_fd)


def run_all(modules, task, excluded, timeout):
    """Runs the task in every affected module; red if any module is red."""
    worst, outputs = 0, []
    for module in modules:
        code, _, output = run_gradle_fast(task, excluded, timeout, module)
        if code != 0:
            worst = max(worst, code if code > 0 else 1)   # a signal-killed run reports a negative code: red, not green
        outputs.append((f"=== {module} ===\n" if module != "." else "") + output)
    return worst, "\n".join(outputs)


def run_gradle(task, excluded, timeout, module=".", custom_log=None, write_stamp=True, report_task=None,
               logged_run=False, log_dir_fd=None):
    gradle = gradle_program(module)
    lock_wait = LOCK_WAIT_S if timeout is None else max(1, min(LOCK_WAIT_S, timeout // 2))
    cmd = [gradle, task, "--continue", "--console=plain", f"-Pgauntlet.lockWaitSeconds={lock_wait}"]
    for name in excluded:
        cmd += ["-x", name]
    cmd += os.environ.get("GAUNTLET_GRADLE_ARGS", "").split()
    shown_task = report_task or task
    log_path = custom_log or log_file(module, shown_task)
    started = clock_ns()
    tree_before = module_tree_fingerprint(module) if (write_stamp and not excluded) else None
    # a failure is a red run, not an exception: a dead hook lets the agent stop
    env = gradle_env()
    journal_name = os.path.basename(log_path) + (".quick" if report_task else "") + ".journal.jsonl"
    env[JOURNAL_VAR] = os.path.join(os.path.dirname(os.path.abspath(log_path)), journal_name)
    shim_sock = os.environ.get("GAUNTLET_DOCKER_SHIM_SOCK", "/tmp/docker-pause-shim.sock")
    if not os.environ.get("DOCKER_HOST") and shim_sock:
        try:
            if stat.S_ISSOCK(os.stat(shim_sock).st_mode):
                env["DOCKER_HOST"] = f"unix://{shim_sock}"
        except OSError:
            pass
    try:
        pre_fd = open_hook_log_dir_fd(module, custom_log) if log_dir_fd is None else log_dir_fd
        try:
            if log_dir_fd is None:
                unlink_no_follow(pre_fd, os.path.basename(stamp_path_for(log_path)))
            unlink_no_follow(pre_fd, journal_name)
        finally:
            if log_dir_fd is None:
                os.close(pre_fd)
        # a byte not in UTF-8 must not kill the hook
        proc = subprocess.run(cmd, cwd=module, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        code, output = proc.returncode, proc.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as e:
        code = 124
        partial = e.stdout or b""
        output = partial.decode("utf-8", "replace") if isinstance(partial, bytes) else partial
        output += f"\nTIMEOUT: {' '.join(cmd)} did not finish within {timeout}s"
    except FileNotFoundError:
        code, output = 127, f"Cannot run {gradle}: not found"
    except OSError as e:
        # gradlew, build/gauntlet or the module unusable
        code, output = 126, f"gauntlet: cannot run {gradle} {shown_task} in {module}: {e}"
    own_dfd = None
    dfd = log_dir_fd
    journal, why, raw = None, "", b""
    try:
        if dfd is None:
            own_dfd = open_hook_log_dir_fd(module, custom_log)
            dfd = own_dfd
        journal, why, raw = journal_of(env[JOURNAL_VAR], code, module, dfd)
        missing = not_run(task, journal, excluded) if code == 0 and journal else []
        if why:
            code, output = code or 1, output + "\n" + cannot_judge(shown_task, why)
        elif missing:
            shown_missing = ([shown_task.rsplit(":", 1)[-1], *missing[1:]]
                             if report_task and len(missing) > 1 and missing[0] == "gauntletQuick" else missing)
            code, output = 1, output + "\n" + not_run_message(shown_task, shown_missing, journal)
        write_regular_no_follow(dfd, os.path.basename(log_path), output.encode("utf-8"))
    except OSError as e:
        if logged_run:
            err = f"gauntlet: cannot write the log {log_path}: {e}. The run does not count"
            sys.stderr.write(err + "\n")
            code, output = 2, output + "\n" + err
        else:
            output += f"\ngauntlet: cannot write the hook log {log_path}: {e}. The run does not count"
            if code == 0:
                code = 1
    try:
        if write_stamp and not excluded and dfd is not None:
            abs_log = os.path.abspath(log_path)
            repo_common = real_git_common_dir() if code == 0 else None
            if code == 0 and repo_common:
                tree_after, inside = module_tree_state(module)
                try:
                    record_gate_stamp(abs_log, task, repo_common, module, code, output, tree_before, tree_after,
                                      inside and touched_since(module, started) is None,
                                      log_dir_fd=dfd, raise_on_error=True, journal=(env[JOURNAL_VAR], raw, journal))
                except OSError as e:
                    output += f"\ngauntlet: cannot write the hook stamp {stamp_path_for(log_path)}: {e}. The run does not count"
                    code = 1
            else:
                try:
                    unlink_no_follow(dfd, os.path.basename(stamp_path_for(abs_log)))
                except OSError as e:
                    output += f"\ngauntlet: cannot remove stale hook stamp {stamp_path_for(log_path)}: {e}"
                    if code == 0:
                        code = 1
    finally:
        if own_dfd is not None:
            os.close(own_dfd)
    return code, log_path, output


_REAL_RUN_GRADLE = run_gradle


def gradle_program(module):
    return "./gradlew" if os.access(os.path.join(module, "gradlew"), os.X_OK) else "gradle"


def gradle_env():
    """The environment of the Gradle the hook starts. remote.publicRepositories=true (gauntlet.properties) in a Claude
    Code cloud session (CLAUDE_CODE_REMOTE=true) adds ORG_GRADLE_PROJECT_publicRepositories=true unless it is set: a
    build that reads only that property resolves from the public repositories there, as the session's own commands do
    (session_start.sh hands it to them)."""
    env = dict(os.environ)
    if (env.get("CLAUDE_CODE_REMOTE", "").strip().lower() == "true"
            and properties().get("remote.publicRepositories", "").strip().lower() == "true"
            and "ORG_GRADLE_PROJECT_publicRepositories" not in env):
        env["ORG_GRADLE_PROJECT_publicRepositories"] = "true"
    return env


def gradle_environment(module):
    """The fingerprint of what reaches Gradle besides the tree: the variables of GRADLE_ENVIRONMENT and those the
    project declares as test inputs, the program that runs (the wrapper of the module or the gradle of PATH, by its
    real path), the java it starts with (JAVA_HOME, else PATH: real path and what `java -version` says), the java of
    GAUNTLET_GATE_JAVA_HOME the same way, and the host profiles gauntlet.gradle reads (host.properties of the user and
    of the repository). DOCKER_HOST is not part of it: the hook sets it itself for the pause shim."""
    env = gradle_env()
    program = gradle_program(module)
    if program == "gradle":
        program = shutil.which("gradle", path=env.get("PATH")) or "gradle"
    else:
        program = os.path.join(module, "gradlew")
    props = module_properties(module) if MODULES else properties()
    declared = {k.strip() for key in ENV_INPUT_KEYS for k in props.get(key, "").split(",") if k.strip()}
    shown = sorted((k, v) for k, v in env.items() if GRADLE_ENVIRONMENT.match(k) or k in declared)
    gate_home = env.get("GAUNTLET_GATE_JAVA_HOME", "").strip()
    gate_java = java_identity(dict(env, JAVA_HOME=gate_home)) if gate_home else []     # the JVM of the gate's forks
    parts = [os.path.realpath(program), shown, java_identity(env), gate_java, host_profiles(env)]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def java_identity(env):
    """The java Gradle starts with - JAVA_HOME/bin/java, else the java of PATH -: its real path and its version."""
    home = env.get("JAVA_HOME", "").strip()
    java = os.path.join(home, "bin", "java") if home else shutil.which("java", path=env.get("PATH"))
    if not java:
        return ["", ""]
    real = os.path.realpath(java)
    try:
        said = subprocess.run([real, "-version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30,
                              env={k: v for k, v in env.items() if k not in ("JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS",
                                                                             "JDK_JAVA_OPTIONS")})
        version = said.stdout.decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError):
        version = "unknown"
    return [real, version]


def host_profiles(env):
    """The content of the host.properties files gauntlet.gradle overlays (parallelism of this machine): the user's
    under XDG_CONFIG_HOME or ~/.config, and the repository's next to the hook's state."""
    config = env.get("XDG_CONFIG_HOME", "").strip() or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".config")
    paths = [os.path.join(config, "gauntlet", "host.properties")]
    common = real_git_common_dir()
    if common:
        paths.append(os.path.join(common, "gauntlet-hook", "host.properties"))
    found = []
    for path in paths:
        try:
            with open(path, "rb") as f:
                found.append(hashlib.sha256(f.read()).hexdigest())
        except OSError:
            found.append("")
    return found


def logged_green_file(state, task, module):
    tag = hashlib.sha256(module.encode()).hexdigest()[:8]
    return os.path.join(state, f"logged-green-{safe(task)}-{safe(module)}-{tag}.json")


def read_logged_green_stamp(state, task, module):
    if not state:
        return None
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        dfd = os.open(state, flags)
    except OSError:
        return None
    try:
        raw = read_regular_no_follow(dfd, os.path.basename(logged_green_file(state, task, module)))
        stamp = json.loads(raw.decode("utf-8", "replace"))
        return stamp if isinstance(stamp, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        os.close(dfd)


def covering_tasks(task):
    """The task paths whose green run is a green run of `task`: itself, and in the same Gradle project a task that
    runs all its gates (gauntlet for gauntletFast and mutationGate). The path is kept whole: `:sub:gauntletFast`
    runs one project, `gauntletFast` every project of the build - neither stands for the other."""
    clean = task.rsplit(":", 1)[-1]
    project = task[:len(task) - len(clean)]
    return [task] + [project + t for t in GATE_TASKS if t != clean and clean in gate_tasks(t)]


def covered_tasks(task):
    """The task paths a run of `task` runs all the gates of, in the same Gradle project: gauntletFast and mutationGate
    for gauntlet."""
    clean = task.rsplit(":", 1)[-1]
    project = task[:len(task) - len(clean)]
    return [project + t for t in GATE_TASKS if t != clean and t in gate_tasks(clean)]


def logged_green(state, task, modules):
    """True when every module has a stamp of a green --run-logged run of a covering task in the hook's state
    directory, made on exactly its current content (module_tree_fingerprint), with exit code 0 and the same program
    and Gradle environment as the gate's own run."""
    repo_common = real_git_common_dir()
    for module in modules:
        tree, environment = None, None
        for covering in covering_tasks(task):
            stamp = read_logged_green_stamp(state, covering, module)
            if not stamp or stamp.get("exit_code") != 0 or stamp.get("task") != covering \
                    or stamp.get("module") != module or stamp.get("repo_common") != repo_common \
                    or not stamp.get("journal_sha256"):
                continue
            tree = module_tree_fingerprint(module) if tree is None else tree
            environment = gradle_environment(module) if environment is None else environment
            if stamp.get("tree") == tree and stamp.get("environment") == environment:
                break
        else:
            return False
    return bool(modules)


def summarize(output, limit=12000):
    lines = [l for l in output.splitlines() if not NOISE.match(l)]
    picked, seen = [], set()
    for line in lines:
        if INTERESTING.match(line) and line not in seen:
            seen.add(line)
            picked.append(line)
    tail = [l for l in lines[-30:] if l not in seen]
    text = "\n".join(picked[:150]) + "\n\n--- end of the Gradle output ---\n" + "\n".join(tail)
    return text if len(text) <= limit else text[:limit] + "\n[...truncated]"


def gate_tasks(task):
    """The task and every gauntlet task under it (GATE_TASKS), each once. A task path (:app:gauntletFast) is its name."""
    names = [task.rsplit(":", 1)[-1]]
    for name in names:                      # the list grows while it is read: a breadth-first walk
        names += [n for n in GATE_TASKS.get(name, []) if n not in names]
    return names


def read_journal(raw, code, root):
    """The records of one run of Gradle in `root` (gradle/journal.gradle), or None and why they are no verdict."""
    try:
        records = [dict(json.loads(line)) for line in raw.decode("utf-8").splitlines()]
    except (ValueError, TypeError) as e:
        return None, f"a line is no record ({e})"
    if not records:
        return None, ("Gradle stopped before its first task" if code else "the kit could not write it (no directory, a "
                      "path the JVM cannot encode), Gradle ran no task (all left out: gradle.startParameter."
                      "excludedTaskNames, -x; --dry-run) or the root build has no kit")
    if [r.get("journal") for r in records] != [1] + [None] * (len(records) - 1):
        return None, "it is no journal of one run, format 1 (two runs wrote it: a child Gradle, gauntletInfo)"
    if {r.get("run") for r in records} != {records[0].get("run")}:
        return None, "another run's records are in it"
    if [r.get("end") for r in records] != [None] * (len(records) - 1) + [True]:
        return None, "the run did not end (a timeout, a dead daemon, a file the kit could not write)"
    top = os.path.realpath(str(records[0].get("root")))
    if os.path.commonpath([top, os.path.realpath(root)]) != top:
        return None, f"it is the journal of {records[0].get('root')}, not of {root}"
    bad = [r for r in records if "task" in r and r.get("outcome") not in OUTCOMES]
    return (None, f"unknown outcome of {bad[0]['task']}") if bad else (records, None)


def journal_of(path, code, root, dir_fd=None):
    """(records, why, bytes) of a journal file (no link followed in dir_fd); no file is an empty journal."""
    try:
        if dir_fd is None:
            with open(path, "rb") as f:
                raw = f.read()
        else:
            raw = read_regular_no_follow(dir_fd, os.path.basename(path))
    except FileNotFoundError:
        raw = b""
    except (OSError, TypeError) as e:
        return None, f"cannot read the journal {path}: {e}", b""
    return (*read_journal(raw, code, root), raw)


def not_run(task, journal, excluded=()):
    """The gate tasks of `task` the journal does not show run, but those the hook left out: no record, or an outcome
    that says the build switched the gate off (MUST_EXECUTE, KIT_SKIPS). 5.2.2 (14.4, 16.4): by the full path; a project
    that ran a task only the kit creates (KIT_TASKS) runs every gate task; one gives the names, several the paths. 5.3.1:
    so does the project of a task path (No 25); a skip of the kit without the path in the tree (Gradle < 8.3, No 28)
    counts for the root build only."""
    names = gate_tasks(task)
    kit_skipped = {r["kitSkip"] for r in journal if "kitSkip" in r and (r.get("tree") or r.get("rootBuild"))}
    own = ":" + task[:len(task) - len(names[0])].lstrip(":") if ":" in task else ""
    ran, guarded = ({own: set()}, {own}) if own else ({}, set())
    for r in (r for r in journal if "task" in r):
        path, outcome = r["task"], r["outcome"]
        name = path.rsplit(":", 1)[-1]
        project = path[:len(path) - len(name)] or ":"
        if name in KIT_TASKS:
            guarded.add(project)
            ran.setdefault(project, set())
        done = ran.setdefault(project, set()) if name in names else set()
        if (name in MUST_EXECUTE and outcome != "EXECUTED") or r.get("skip", outcome) != outcome:
            continue
        if path not in kit_skipped and (
            (name in KIT_RUNS_ONLY and outcome in NOT_A_RUN)
            or (name in KIT_SKIPS_NO_SOURCE and outcome in ("NO-SOURCE", "SKIPPED"))
            or (name in KIT_SKIPS and outcome == "SKIPPED")
        ):
            continue
        done.add(name)
    if len(guarded) <= 1:
        done = ran[min(guarded)] if guarded else set().union(*ran.values())
        return [n for n in names if n not in done and n not in excluded]
    return [f"{project}{n}" for project in sorted(guarded) for n in names if n not in ran[project] and n not in excluded]


def not_run_message(task, missing, journal=()):
    them = "it" if len(missing) == 1 else "them"
    old = sorted(r["kitSkip"] for r in journal if "kitSkip" in r and not r.get("tree") and not r.get("rootBuild"))
    return (f"gauntlet: Gradle finished {task} without running {', '.join(missing)} - the journal of task outcomes "
            f"shows {them} not executed: left out (gradle.startParameter.excludedTaskNames, -x), skipped by the build "
            f"(enabled = false, an onlyIf of its own, NO-SOURCE of a filter, UP-TO-DATE of a gate that always "
            f"executes) or no kit applied. Red until Gradle runs {them}."
            + (f" Gradle before 8.3 does not name the task of an included build the kit skipped ({', '.join(old)}): "
               f"run the gate on 8.3+ or in that build." if old else ""))


def cannot_judge(task, why):
    return f"gauntlet: cannot judge {task}: {why}. The journal of task outcomes is no verdict: red."


def verify_ran(task, journal_path):
    """CI: the hook's judgement of a green run by its journal (the build in the current directory). 0 = all ran."""
    journal, why, _ = journal_of(journal_path, 0, os.getcwd())
    missing = why or not_run(task, journal)
    if missing:
        print(cannot_judge(task, why) if why else not_run_message(task, missing, journal))
        return 1
    return 0


def classify_run(task, exit_code, log, journal_path):
    """CI: 'pass', 'fail' (an executed gate said no) or 'infra_error'."""
    try:
        with open(log, "rb") as f:
            output = f.read().decode("utf-8", "replace")
    except (OSError, TypeError):
        output = None
    journal = journal_of(journal_path, exit_code, os.getcwd())[0]
    if output is None or journal is None:
        print("infra_error")
        return 0
    if exit_code == 0:
        print("pass" if not not_run(task, journal) else "infra_error")
        return 0
    if INFRA_ERROR_LINE.search(output):
        print("infra_error")
        return 0
    tasks = [(r["task"].rsplit(":", 1)[-1], r["outcome"]) for r in journal if "task" in r]
    failed_names = [name for name, outcome in tasks if outcome == "FAILED"]
    if ("gauntletScope", "EXECUTED") in tasks and failed_names and all(n in JUDGEMENT_GATES for n in failed_names):
        print("fail")
    else:
        print("infra_error")
    return 0


def stamp_path_for(log_path):
    return log_path + ".stamp.json"


def is_green_gate_output(task, exit_code, output, journal):
    """5.3.1: no BUILD SUCCESSFUL in it - the quiet log level hides that line too."""
    if exit_code != 0 or not journal or not_run(task, journal) or INFRA_ERROR_LINE.search(output):
        return False
    return not any(r.get("outcome") == "FAILED" for r in journal)


def real_git_common_dir():
    top = git("rev-parse", "--show-toplevel")
    common = git("rev-parse", "--git-common-dir")
    if not top or not common:
        return None
    real_top = os.path.realpath(top)
    return os.path.realpath(common if os.path.isabs(common) else os.path.join(real_top, common))


def resolve_cli_context(module_arg=None):
    top = git("rev-parse", "--show-toplevel")
    if not top:
        return None
    orig_cwd = os.path.realpath(os.getcwd())
    real_top = os.path.realpath(top)
    os.chdir(real_top)
    configure_module()
    repo_common = real_git_common_dir()
    if not repo_common:
        return None
    if module_arg is not None and module_arg.strip():
        d = os.path.normpath(module_arg.strip()).replace(os.sep, "/").strip("/")
        mod = "." if d in ("", ".") else d
        if MODULES and mod not in MODULES:
            return None
        if not MODULES and mod != ".":
            return None
        return real_top, repo_common, mod
    if MODULES:
        if orig_cwd != real_top and orig_cwd.startswith(real_top + os.sep):
            rel = orig_cwd[len(real_top) + 1:].replace(os.sep, "/")
            owner = max((m for m in MODULES if rel == m or rel.startswith(m + "/")),
                        key=lambda m: 0 if m == "." else len(m), default=None)
            if owner:
                return real_top, repo_common, owner
        if len(MODULES) == 1:
            return real_top, repo_common, MODULES[0]
        return None
    return real_top, repo_common, "."


def module_watched(module):
    props = module_properties(module) if MODULES else properties()
    paths = [under(module, p) for p in BUILD_FILES] + ["gauntlet"]
    return existing(paths) + build_inputs(module, props)


def module_files(module):
    """The tracked and untracked (not ignored) files of one guarded build that the gate watches, sorted."""
    files = git_bytes("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *module_watched(module))
    return sorted(set(p for p in files.decode("utf-8", "replace").split("\0") if p))


def module_tree_fingerprint(module):
    """Content fingerprint of one guarded build (`module`) + `gauntlet/` + merge-base with baseRef.
    Unchanged across `git commit` of the verified tree or a detached worktree at that commit, while invalidated on any
    watched file edit, `git restore`, untracked file creation, deletion, or merge-base move."""
    return module_tree_state(module)[0]


def module_tree_state(module):
    """(fingerprint, stampable). A symlink counts by where it points AND by the content there - the gate's own
    last-green fingerprint reads through links too -, so a change behind the link changes the fingerprint; a link
    that leaves the repository makes the tree unstampable: its content is no part of the tree a stamp could bind.
    The merge base is taken with the base by its full ref name (full_base_ref), as fallback_baseline and --diff-digest
    take it: a branch or tag named origin/main stood in for the remote-tracking branch, and a move of the real base
    left the fingerprint - and a stamp - as it was."""
    props = module_properties(module) if MODULES else properties()
    base_ref = full_base_ref(props.get("baseRef", "").strip() or "origin/main", run_git)
    merge_base = git("merge-base", base_ref, "HEAD")
    top = os.path.realpath(git("rev-parse", "--show-toplevel") or ".")
    stampable = True
    h = hashlib.sha256()
    h.update(f"merge-base:{merge_base}\0".encode())
    for path in module_files(module):
        if not os.path.lexists(path):
            continue
        h.update(path.encode() + b"\0")
        try:
            if os.path.islink(path):
                stampable = hash_link(h, path, top) and stampable
            else:
                hash_file(h, path)
        except OSError:
            h.update(b"<unreadable>\0")
    return h.hexdigest(), stampable


LINKED_TREE_LIMIT = 20000       # the files below one linked directory a stamp still reads


def hash_link(h, path, top, nested=False):
    """A symlink into h: its text and, inside the repository `top`, the content it names - a file, or every file
    below a directory (git's own directory left out). False when the content is not all in h: the link leaves the
    repository (nothing outside is read - it may be a device), a link below a linked directory names a directory
    again, or the directory holds more than LINKED_TREE_LIMIT files (a link to the repository itself, to build
    output): such a tree gets no stamp, and the gate runs Gradle itself."""
    h.update(b"L:" + os.readlink(path).encode("utf-8", "replace") + b"\0")
    target = os.path.realpath(path)
    if target != top and not target.startswith(top + os.sep):
        return False
    if not os.path.isdir(target):
        hash_file(h, target)
        return True
    if nested:
        return False
    bound, seen = True, 0
    for folder, dirs, names in os.walk(target):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        linked = [d for d in dirs if os.path.islink(os.path.join(folder, d))]
        for name in sorted(names + linked):
            seen += 1
            if seen > LINKED_TREE_LIMIT:
                return False
            entry = os.path.join(folder, name)
            h.update(os.path.relpath(entry, target).encode("utf-8", "replace") + b"\0")
            if os.path.islink(entry):
                bound = hash_link(h, entry, top, nested=True) and bound
            else:
                hash_file(h, entry)
    return bound


def hash_file(h, path):
    """The content of a regular file into h; what is no regular file (a fifo, a device) is named, not read."""
    if not regular_file(path):
        h.update(b"<missing>\0" if not os.path.exists(path) else b"<special>\0")
        return
    h.update(b"F:")
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    h.update(b"\0")


def clock_ns():
    """Now, on the clock file timestamps are taken from: a file changed after this call never carries an earlier time,
    and one changed before it at most the same. On Linux that is the kernel's coarse clock (CLOCK_REALTIME_COARSE, 5 -
    Python's time module does not name it); elsewhere the time a file written just now gets."""
    if sys.platform.startswith("linux"):
        try:
            return time.clock_gettime_ns(getattr(time, "CLOCK_REALTIME_COARSE", 5))
        except (OSError, ValueError):
            pass
    try:
        with tempfile.NamedTemporaryFile() as marker:
            marker.write(b"x")
            marker.flush()
            return os.fstat(marker.fileno()).st_mtime_ns
    except OSError:
        return time.time_ns() - 50_000_000


def touched_since(module, since_ns):
    """A watched file of the build, or a directory that holds one, changed at or after since_ns (mtime or ctime), or
    None. A change made and taken back while Gradle ran leaves the same fingerprint before and after: the times tell.
    The build's own top directories are left out: Gradle makes build/ and .gradle/ there."""
    own = {module, under(module, "buildSrc")}
    seen = set()
    for path in module_files(module):
        folder = os.path.dirname(path)
        for candidate in (path, folder):
            if candidate in seen or not candidate or candidate in own:
                continue
            seen.add(candidate)
            try:
                st = os.lstat(candidate)
            except OSError:
                continue
            if max(st.st_mtime_ns, st.st_ctime_ns) >= since_ns:
                return candidate
    return None


def _check_regular_owned_fd(fd, uid):
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"not a regular file (mode {oct(st.st_mode)})")
    if st.st_nlink != 1:
        raise OSError(f"file has {st.st_nlink} hard links (expected 1)")
    euid = os.geteuid() if hasattr(os, "geteuid") else uid
    if euid != 0 and st.st_uid != uid:
        raise OSError(f"wrong file owner uid {st.st_uid} (expected {uid})")
    return st


def write_regular_no_follow(dir_fd, name, data_bytes, uid=None):
    uid = os.getuid() if uid is None else uid
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(name, flags, 0o600, dir_fd=dir_fd)
    try:
        _check_regular_owned_fd(fd, uid)
        os.ftruncate(fd, 0)
        view = memoryview(data_bytes)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
    finally:
        os.close(fd)


def read_regular_no_follow(dir_fd, name, uid=None):
    uid = os.getuid() if uid is None else uid
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(name, flags, dir_fd=dir_fd)
    try:
        _check_regular_owned_fd(fd, uid)
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def unlink_no_follow(dir_fd, name):
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass


def record_gate_stamp(log_path, task, repo_common, module, code, output, tree_before, tree_after, stampable=True,
                      *, log_dir_fd=None, raise_on_error=False, journal=(None, b"", None)):
    sp = stamp_path_for(log_path)
    log_name, stamp_name = os.path.basename(log_path), os.path.basename(sp)
    green = tree_before and tree_before == tree_after and is_green_gate_output(task, code, output, journal[2])
    own_fd = log_dir_fd is None
    dfd = log_dir_fd
    try:
        if own_fd:
            dfd = os.open(os.path.dirname(os.path.abspath(log_path)) or ".", os.O_RDONLY | os.O_DIRECTORY)
        if green and stampable:
            raw_written = output.encode("utf-8")
            raw_disk = read_regular_no_follow(dfd, log_name)
            if raw_disk != raw_written:
                unlink_no_follow(dfd, stamp_name)
                if raise_on_error:
                    raise OSError("log content on disk changed before stamping")
                return None
            payload = {
                "task": task,
                "repo_common": repo_common,
                "module": module,
                "exit_code": 0,
                "tree": tree_after,
                "log_sha256": hashlib.sha256(raw_written).hexdigest(),
                "journal": journal[0],
                "journal_sha256": hashlib.sha256(journal[1]).hexdigest(),
            }
            write_regular_no_follow(dfd, stamp_name, json.dumps(payload).encode("utf-8"))
            return payload
        if green and raise_on_error:
            try:
                st = os.lstat(stamp_name, dir_fd=dfd)
                uid = os.getuid()
                euid = os.geteuid() if hasattr(os, "geteuid") else uid
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or (euid != 0 and st.st_uid != uid):
                    raise OSError("stamp target is a link, non-regular file, or foreign file")
            except FileNotFoundError:
                pass
        unlink_no_follow(dfd, stamp_name)
        return None
    except OSError:
        if raise_on_error:
            raise
        remove(sp)
        return None
    finally:
        if own_fd and dfd is not None:
            os.close(dfd)


def runtime_base_dir(uid):
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg and os.path.isabs(xdg):
        try:
            st = os.lstat(xdg)
            if not stat.S_ISLNK(st.st_mode) and stat.S_ISDIR(st.st_mode) \
                    and st.st_uid == uid and stat.S_IMODE(st.st_mode) == 0o700:
                real_xdg = os.path.realpath(xdg)
                sub_probe = os.path.realpath(os.path.join(xdg, f"gauntlet-{uid}"))
                in_repo = any(real_xdg == r or real_xdg.startswith(r.rstrip(os.sep) + os.sep)
                              for r in protected_repo_roots())
                if not in_repo and not user_config_holding(real_xdg) and not user_config_holding(sub_probe):
                    return xdg
        except OSError:
            pass
    return "/tmp"


def default_log_path(real_top, module, task, uid=None):
    uid = os.getuid() if uid is None else uid
    mod_abs = os.path.abspath(os.path.join(real_top, module))
    mod_hash = hashlib.sha256(mod_abs.encode("utf-8")).hexdigest()[:12]
    task_hash = hashlib.sha256(str(task).encode("utf-8")).hexdigest()[:8]
    return os.path.join(runtime_base_dir(uid), f"gauntlet-{uid}", mod_hash, f"{safe(task)}-{task_hash}.log")


def check_owned_0700_dir(path, uid):
    try:
        st = os.lstat(path)
    except OSError as e:
        return f"cannot stat {path}: {e}"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return f"{path} is not a directory (symlink or non-directory)"
    if st.st_uid != uid:
        return f"{path} has wrong owner uid {st.st_uid} (expected {uid})"
    if stat.S_IMODE(st.st_mode) != 0o700:
        return f"{path} has permissions {oct(stat.S_IMODE(st.st_mode))} (expected 0o700)"
    return None


def usable_cached_hook_log(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    uid = os.getuid()
    euid = os.geteuid() if hasattr(os, "geteuid") else uid
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and (euid == 0 or st.st_uid == uid)


def open_hook_log_dir_fd(module, custom_log=None):
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if custom_log is not None:
        return os.open(os.path.dirname(os.path.abspath(custom_log)) or ".", os.O_RDONLY | os.O_DIRECTORY | nofollow)
    mod_path = module or "."
    parent_fd = os.open(mod_path, os.O_RDONLY | os.O_DIRECTORY | (0 if mod_path == "." else nofollow))
    try:
        for comp in ("build", "gauntlet"):
            mkdir_err = None
            try:
                os.mkdir(comp, 0o755, dir_fd=parent_fd)
            except FileExistsError as e:
                mkdir_err = e
            try:
                child_fd = os.open(comp, os.O_RDONLY | os.O_DIRECTORY | nofollow, dir_fd=parent_fd)
            except OSError as open_err:
                if mkdir_err is not None and open_err.errno == getattr(errno, "ENOTDIR", 20):
                    raise mkdir_err from None
                raise
            os.close(parent_fd)
            parent_fd = child_fd
        return parent_fd
    except BaseException:
        os.close(parent_fd)
        raise


def open_default_log_dir_fd(base_dir, uid, mod_hash):
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    base_flags = os.O_RDONLY | os.O_DIRECTORY | (0 if base_dir == "/tmp" else nofollow)
    try:
        parent_fd = os.open(base_dir, base_flags)
    except OSError as e:
        return None, f"cannot open base directory {base_dir}: {e}"
    try:
        if base_dir != "/tmp":
            bst = os.fstat(parent_fd)
            if not stat.S_ISDIR(bst.st_mode) or bst.st_uid != uid or stat.S_IMODE(bst.st_mode) != 0o700:
                os.close(parent_fd)
                return None, f"{base_dir} is not an owned 0o700 directory"
        cur_path = base_dir
        for comp in (f"gauntlet-{uid}", mod_hash):
            cur_path = os.path.join(cur_path, comp)
            created = False
            try:
                os.mkdir(comp, 0o700, dir_fd=parent_fd)
                created = True
            except FileExistsError:
                pass
            except OSError as e:
                os.close(parent_fd)
                return None, f"cannot create {cur_path}: {e}"
            try:
                child_fd = os.open(comp, os.O_RDONLY | os.O_DIRECTORY | nofollow, dir_fd=parent_fd)
            except OSError as e:
                os.close(parent_fd)
                return None, f"{cur_path} is not a directory (symlink or non-directory): {e}"
            os.close(parent_fd)
            parent_fd = child_fd
            if created:
                os.fchmod(parent_fd, 0o700)
            cst = os.fstat(parent_fd)
            if not stat.S_ISDIR(cst.st_mode):
                os.close(parent_fd)
                return None, f"{cur_path} is not a directory"
            if cst.st_uid != uid:
                os.close(parent_fd)
                return None, f"{cur_path} has wrong owner uid {cst.st_uid} (expected {uid})"
            if stat.S_IMODE(cst.st_mode) != 0o700:
                os.close(parent_fd)
                return None, f"{cur_path} has permissions {oct(stat.S_IMODE(cst.st_mode))} (expected 0o700)"
        return parent_fd, None
    except OSError as e:
        os.close(parent_fd)
        return None, f"cannot inspect {base_dir}: {e}"


def logged_summary_lines(output, ret):
    picked, seen, build_line = [], set(), None
    for line in output.splitlines():
        if line.startswith(("gauntlet scope: ", "GHERKIN LOOKUP ")) or " skipped by the kit - " in line:
            if line not in seen:
                seen.add(line)
                picked.append(line)
        elif line.startswith(("BUILD SUCCESSFUL", "BUILD FAILED", "TIMEOUT: ")):
            build_line = line
    if build_line:
        picked.append(build_line)
    picked.append(f"exit code: {ret}")
    return picked


def _open_run_logged_dir(log_arg, log_abs, real_top, module, task):
    if log_abs is None:
        uid = os.getuid()
        log_abs = default_log_path(real_top, module, task, uid)
        pre_refused = unusable_log(log_abs)
        if pre_refused and pre_refused != "its directory does not exist":
            sys.stderr.write(f"gauntlet: --run-logged does not write its log to {log_abs}: {pre_refused}\n")
            return None, None
        mod_dir = os.path.dirname(log_abs)
        base_dir = os.path.dirname(os.path.dirname(mod_dir))
        dfd, dir_err = open_default_log_dir_fd(base_dir, uid, os.path.basename(mod_dir))
        if dir_err:
            sys.stderr.write(f"gauntlet: unusable default log directory: {dir_err}\n")
            return None, None
        post_refused = unusable_log(log_abs)
        if post_refused:
            os.close(dfd)
            sys.stderr.write(f"gauntlet: --run-logged does not write its log to {log_abs}: {post_refused}\n")
            return None, None
        return log_abs, dfd
    refused = unusable_log(log_abs)
    if refused:
        sys.stderr.write(f"gauntlet: --run-logged does not write its log to {log_arg}: {refused}. Name a file in an "
                         f"existing directory outside the repository, or omit --log to use the default path\n")
        return None, None
    try:
        return log_abs, os.open(os.path.dirname(log_abs) or ".", os.O_RDONLY | os.O_DIRECTORY)
    except OSError as e:
        sys.stderr.write(f"gauntlet: cannot open log directory for {log_arg}: {e}\n")
        return None, None


def run_logged(task, log_arg, module_arg=None, timeout=1700):
    raw_abs = os.path.abspath(log_arg) if log_arg else None
    ctx = resolve_cli_context(module_arg)
    if ctx is None:
        sys.stderr.write("gauntlet: cannot resolve git repository or module (pass --module <dir> from repo root)\n")
        return 2
    real_top, repo_common, module = ctx
    log_abs, log_dir_fd = _open_run_logged_dir(log_arg, raw_abs, real_top, module, task)
    if log_dir_fd is None:
        return 2
    try:
        sp_abs = stamp_path_for(log_abs)
        try:
            unlink_no_follow(log_dir_fd, os.path.basename(sp_abs))
        except OSError as e:
            sys.stderr.write(f"gauntlet: cannot remove stale stamp {sp_abs}: {e}\n")
            return 2
        timeout = None if timeout == 0 else timeout          # --timeout 0: no limit
        state = state_dir()
        own = logged_green_file(state, task, module) if state else None
        with hold_live_run(state, module):
            turn, held = set_aside_stamps(state, task, module) if state else (None, {})
            try:
                sys.stdout.write(log_abs + "\n")
                sys.stdout.flush()
                started = clock_ns()
                tree_before, linked_inside = module_tree_state(module)
                environment = gradle_environment(module)
                code, _, output = run_gradle_fast(task, (), timeout, module, custom_log=log_abs, write_stamp=False,
                                                  logged_run=True, log_dir_fd=log_dir_fd)
                if code == 2 and f"gauntlet: cannot write the log {log_abs}:" in output:
                    sys.stdout.write("\n".join(logged_summary_lines(output, 2)) + "\n")
                    sys.stdout.flush()
                    return 2
                tree_after, still_inside = module_tree_state(module)
                stampable = linked_inside and still_inside and touched_since(module, started) is None
                jpath = log_abs + ".journal.jsonl"
                journal, _, raw = journal_of(jpath, code, module, log_dir_fd)
                try:
                    payload = record_gate_stamp(log_abs, task, repo_common, module, code, output, tree_before, tree_after,
                                                stampable, log_dir_fd=log_dir_fd, raise_on_error=True,
                                                journal=(jpath, raw, journal))
                except OSError as e:
                    sys.stderr.write(f"gauntlet: cannot write the stamp {sp_abs}: {e}. The run does not count\n")
                    sys.stdout.write("\n".join(logged_summary_lines(output, 2)) + "\n")
                    sys.stdout.flush()
                    return 2
                if payload and own and environment == gradle_environment(module):
                    settle_stamps(state, module, turn, held, own, dict(payload, environment=environment))
                ret = 0 if code == 0 else (code if code > 0 else 1)
                sys.stdout.write("\n".join(logged_summary_lines(output, ret)) + "\n")
                sys.stdout.flush()
                return ret
            finally:
                if state:
                    end_turn(state, module, turn)
    finally:
        os.close(log_dir_fd)


def stamp_turn_file(state, module):
    """The mark of the --run-logged run that took the stamps of this build aside last: only that run puts them back."""
    return os.path.join(state, f"logged-run-{safe(module)}-{hashlib.sha256(module.encode()).hexdigest()[:8]}.turn")


def live_run_lock_file(state, module):
    """The liveness lock file held with LOCK_SH while --run-logged runs for `module` in this worktree."""
    return os.path.join(state, f"logged-run-{safe(module)}-{hashlib.sha256(module.encode()).hexdigest()[:8]}.live")


def live_probe_lock_file(state, module):
    """The lock serialising liveness probes for `module` so concurrent probes never mistake each other for a run."""
    return os.path.join(state, f"logged-run-{safe(module)}-{hashlib.sha256(module.encode()).hexdigest()[:8]}.probe")


@contextlib.contextmanager
def hold_live_run(state, module):
    """Hold LOCK_SH on the module's liveness file while --run-logged works; never inherited by Gradle. Where the
    lock cannot be had - the file does not open (a link, a directory, a state directory that cannot be written), it
    is no regular file, it stays busy, flock fails - the run goes on without it, and stderr says why."""
    dfd, lfd, why = None, None, None
    if state and fcntl is not None:
        nofollow, nonblock = getattr(os, "O_NOFOLLOW", 0), getattr(os, "O_NONBLOCK", 0)
        try:
            dfd = os.open(state, os.O_RDONLY | os.O_DIRECTORY | nofollow)
            try:
                pfd = os.open(os.path.basename(live_probe_lock_file(state, module)),
                              os.O_RDWR | os.O_CREAT | nofollow | nonblock, 0o600, dir_fd=dfd)
                os.close(pfd)
            except OSError:
                pass
            lfd = os.open(os.path.basename(live_run_lock_file(state, module)),
                          os.O_RDWR | os.O_CREAT | nofollow | nonblock, 0o600, dir_fd=dfd)
            if not stat.S_ISREG(os.fstat(lfd).st_mode):
                raise OSError("not a regular file")
            os.set_inheritable(lfd, False)
            # tried again only while the file is busy (EAGAIN, EWOULDBLOCK: a probe holds it for a moment); EACCES
            # or any other error will not pass by waiting
            why = flock_within(lfd, fcntl.LOCK_SH)
        except OSError as e:
            why = e.strerror or str(e)
        finally:
            if dfd is not None:
                os.close(dfd)
        if why is not None:
            if lfd is not None:
                os.close(lfd)
                lfd = None
            sys.stderr.write(f"gauntlet: no lock on {live_run_lock_file(state, module)} ({why}); running "
                             f"--run-logged without liveness lock\n")
    try:
        yield
    finally:
        if lfd is not None:
            os.close(lfd)


@contextlib.contextmanager
def stamp_lock(state):
    """One --run-logged at a time takes stamps aside or puts them back (flock on a file of the state directory). Where
    the lock cannot be had - no flock, a read-only directory - the body still runs: stamps are then only removed."""
    handle = None
    try:
        if fcntl is not None:
            handle = open(os.path.join(state, "logged-run.lock"), "a")
            fcntl.flock(handle, fcntl.LOCK_EX)
    except OSError:
        if handle is not None:
            handle.close()
        handle = None
    try:
        yield handle is not None
    finally:
        if handle is not None:
            handle.close()


def set_aside_stamps(state, task, module):
    """Takes the stamps this run puts in question out of the state directory - its own, those of the covering and of
    the covered tasks - and returns (the turn mark of this run, {path: the stamp's text}). The stamps live in this
    process only: whatever ends it before a green result leaves them removed. The turn mark tells a later run of the
    same build from this one: a run that starts while this one works takes the turn, and this one then puts nothing
    back - a gauntlet that went red meanwhile is the newer word on the stamp this run would restore."""
    held = {}
    with stamp_lock(state) as locked:
        for related in covering_tasks(task) + covered_tasks(task):
            path = logged_green_file(state, related, module)
            text = read(path)
            if text:
                held[path] = text
            remove(path)
        run_session = os.environ.get("GAUNTLET_SESSION_ID", "")
        turn_doc = {"pid": os.getpid(), "task": task, "started": time.strftime("%H:%M", time.localtime()),
                    "ns": time.time_ns(), "nonce": os.urandom(4).hex()}
        if run_session.strip() and not any(c in run_session for c in "\r\n\0"):
            turn_doc["session"] = run_session
        turn = json.dumps(turn_doc) if locked else None
        try:
            if turn:
                write(stamp_turn_file(state, module), turn)
        except OSError:
            turn = None                 # the mark cannot be kept: nothing is put back
    return turn, held


def settle_stamps(state, module, turn, held, own, fresh):
    """After a green, stamped run - under the lock, and only while this run still holds the turn: its own stamp
    (`fresh`) is written, and the stamps taken aside come back when they are green ones of exactly the content (tree)
    and environment the run just proved green again. A run that another --run-logged of the same build overtook
    writes nothing, its own stamp neither: a slow green gauntlet that ends after a newer red gauntletFast would leave
    a stamp that covers gauntletFast, and the Stop hook would let the agent go without Gradle. Without the lock (no
    flock, a state directory that cannot be written) the turn cannot be told, and nothing is written either: the
    gate then runs Gradle itself."""
    with stamp_lock(state) as locked:
        if not locked or not turn or read(stamp_turn_file(state, module)) != turn:
            return
        try:
            write(own, json.dumps(fresh))
        except OSError:
            pass
        for path, text in held.items():
            if path == own:
                continue
            try:
                stamp = json.loads(text)
            except ValueError:
                continue
            if isinstance(stamp, dict) and stamp.get("exit_code") == 0 and stamp.get("tree") == fresh["tree"] \
                    and stamp.get("environment") == fresh["environment"]:
                try:
                    write(path, text)
                except OSError:
                    pass


def end_turn(state, module, turn):
    """A run that writes no stamp - red, or one no stamp can bind - gives its turn mark up, when it still holds it."""
    with stamp_lock(state) as locked:
        if locked and turn and read(stamp_turn_file(state, module)) == turn:
            remove(stamp_turn_file(state, module))


def protected_repo_roots():
    roots = []
    for line in git("worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            roots.append(line[len("worktree "):])
    top = git("rev-parse", "--show-toplevel")
    roots.append(top)
    for flag in ("--git-dir", "--git-common-dir"):
        raw = git("rev-parse", flag)
        if raw:
            roots.append(raw if os.path.isabs(raw) else os.path.join(top or ".", raw))
    return [os.path.realpath(r) for r in roots if r]


def unusable_log(log_abs):
    """Why --run-logged must not write its log (and the files next to it) there, or None. The log goes to a place of
    its own: not into a work tree of the repository or its git directory - the hook's state (<session>.start,
    last-red-*, the stamps), a kit file, the code a role must not write -, not into the user's configuration of the
    agent tools that the guard protects outside the repository (USER_CONFIG: the Gradle output over
    ~/.claude/settings.json switched the hooks off), not into a directory that does not exist (none is created), not
    over anything that is no regular file of its own (a link, a hard link, a directory, a device)."""
    real = os.path.realpath(log_abs)
    for root in protected_repo_roots():
        if real == root or real.startswith(root.rstrip(os.sep) + os.sep):
            return f"it is inside {root} (the repository or its git directory)"
    paths = (log_abs, stamp_path_for(log_abs), log_abs + ".journal.jsonl", log_abs + ".quick.journal.jsonl")
    for path in paths:
        place = user_config_holding(os.path.realpath(path))
        if place:
            return (f"{path} lies in {place}, the user's configuration outside the repository that the guard "
                    f"protects (settings of an agent tool, of Gradle or of the Gauntlet: a write there could switch "
                    f"the hooks off)")
    if not os.path.isdir(os.path.dirname(real)):
        return "its directory does not exist"
    for path in paths:
        if os.path.lexists(path) and (os.path.islink(path) or not os.path.isfile(path)):
            return f"{path} exists and is no regular file"
        if os.path.lexists(path) and os.lstat(path).st_nlink > 1:
            return f"{path} exists under another name too (a hard link)"
    return None


# The user's configuration outside the repository that guard.py keeps every agent out of - its USER_CONFIG, the same
# places in the same order (tests/test_hooks_stop_gate.py compares the two tables and what they decide): "~/..." or
# "/etc/...", or "$NAME[/subpath]" for the place an environment variable moves it to, each with the subdirectories
# that are the tool's own session data. The place itself and everything under it count, in any letter case.
USER_CONFIG = (
    ("~/.claude", ()), ("~/.codex", ()), ("$CODEX_HOME", ()), ("/etc/codex", ()), ("~/.gemini", ()), ("~/.agents", ()),
    ("~/.grok", ("sessions", "worktrees")), ("$GROK_HOME", ("sessions", "worktrees")), ("/etc/grok", ()),
    ("~/.kimi-code", ("sessions",)), ("$KIMI_CODE_HOME", ("sessions",)), ("~/.qwen", ()), ("$QWEN_HOME", ()),
    ("/etc/qwen-code", ()), ("$QWEN_CODE_SYSTEM_SETTINGS_PATH", ()), ("$QWEN_CODE_SYSTEM_DEFAULTS_PATH", ()),
    ("$QWEN_CODE_HOOK_APPROVALS_PATH", ()), ("~/.config/gauntlet", ()), ("$XDG_CONFIG_HOME/gauntlet", ()),
    ("~/.gradle/gradle.properties", ()), ("~/.gradle/init.gradle", ()), ("~/.gradle/init.gradle.kts", ()),
    ("~/.gradle/init.d", ()), ("$GRADLE_USER_HOME/gradle.properties", ()), ("$GRADLE_USER_HOME/init.gradle", ()),
    ("$GRADLE_USER_HOME/init.gradle.kts", ()), ("$GRADLE_USER_HOME/init.d", ()), ("~/.env", ()),
)


def within(path, root):
    """path relative to root when it is root or lies under it, the names compared in any letter case; else None."""
    if not root:
        return None
    stripped = root.rstrip(os.sep)
    if not stripped:
        if not path.startswith(os.sep):
            return None
        rest = path.lstrip(os.sep)
        return "." if not rest else rest
    p, r = path.lower(), stripped.lower()
    if p == r:
        return "."
    return path[len(r) + 1:] if p.startswith(r + os.sep) else None


def user_config_place(entry, home=None):
    """The real path of a place of USER_CONFIG, or None when its environment variable is not set or names what cannot
    be held as configuration: a relative path, or a directory that holds the home directory or the project. `home`
    stands for ~ instead of $HOME."""
    if not entry.startswith("$"):
        return os.path.realpath(os.path.expanduser(entry) if home is None else home + entry[1:])
    name, _, suffix = entry[1:].partition("/")
    value = os.environ.get(name, "")
    expanded = os.path.expanduser(value)
    if not value or not os.path.isabs(expanded):
        return None
    place = os.path.realpath(os.path.join(expanded, suffix) if suffix else expanded)
    for inside in (os.path.expanduser("~"), os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()):
        if within(os.path.realpath(inside), place) is not None:
            return None
    return place


def user_config_holding(real):
    """The place of USER_CONFIG that holds the real path `real`, or None: guard.py's user_config_violation - and the
    same places under the home directory of the account, where $HOME names another one: the guard reads the path with
    its own HOME, this run has the one of its command line (`HOME=/tmp/x stop_gate.py --run-logged ...`)."""
    for entry, own_data in USER_CONFIG:
        places = [user_config_place(entry)]
        if entry.startswith("~") and account_home():
            places.append(user_config_place(entry, account_home()))
        for place in places:
            inner = within(real, place) if place else None
            if inner is not None and inner.split(os.sep, 1)[0].lower() not in own_data:
                return entry
    return None


def account_home():
    """The home directory the system records for the user of this process, or None (no such record, no pwd module)."""
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir or None
    except (ImportError, KeyError, AttributeError):
        return None


def _read_candidate_log(path, uid, *, nofollow_parent=False):
    flags = os.O_RDONLY | os.O_DIRECTORY | (getattr(os, "O_NOFOLLOW", 0) if nofollow_parent else 0)
    try:
        dfd = os.open(os.path.dirname(path) or ".", flags)
    except OSError:
        return None
    try:
        return read_regular_no_follow(dfd, os.path.basename(path), uid)
    except OSError:
        return None
    finally:
        os.close(dfd)


def verify_green(task, log_arg=None, module_arg=None):
    clean_task = task.rsplit(":", 1)[-1]
    log_abs = os.path.abspath(log_arg) if log_arg else None
    ctx = resolve_cli_context(module_arg)
    if ctx is None:
        print("gauntlet: cannot resolve git repository or module for --verify-green")
        return 1
    real_top, repo_common, module = ctx
    no_match = (f"gauntlet: no green {task} run of {module} recorded in the hook state matches the current tree "
                f"(a log with a stamp next to it is not proof)")
    state = existing_state_dir()
    if state is None:
        print(no_match)
        return 1
    uid = os.getuid()
    current_tree, current_env = None, None
    for covering in covering_tasks(task):
        stamp = read_logged_green_stamp(state, covering, module)
        log_sha = stamp.get("log_sha256") if stamp else None
        if (not stamp or stamp.get("exit_code") != 0 or stamp.get("task") != covering
                or stamp.get("module") != module or stamp.get("repo_common") != repo_common
                or not isinstance(log_sha, str) or len(log_sha) != 64 or not stamp.get("journal_sha256")):
            continue
        current_tree = module_tree_fingerprint(module) if current_tree is None else current_tree
        current_env = gradle_environment(module) if current_env is None else current_env
        if stamp.get("tree") != current_tree or stamp.get("environment") != current_env:
            continue
        candidates = [(log_abs, False)] if log_abs else []
        dp = default_log_path(real_top, module, covering, uid)
        md = os.path.dirname(dp)
        if dp != log_abs and check_owned_0700_dir(os.path.dirname(md), uid) is None \
                and check_owned_0700_dir(md, uid) is None:
            candidates.append((dp, True))
        for candidate, nofollow_parent in candidates:
            raw = _read_candidate_log(candidate, uid, nofollow_parent=nofollow_parent)
            if raw is None or hashlib.sha256(raw).hexdigest() != log_sha:
                continue
            jp = candidate + ".journal.jsonl"
            jraw = _read_candidate_log(jp, uid, nofollow_parent=nofollow_parent) if stamp["journal"] == jp else None
            journal, why = read_journal(jraw or b"", 0, os.path.join(real_top, module))
            if (not why and hashlib.sha256(jraw).hexdigest() == stamp["journal_sha256"]
                    and is_green_gate_output(covering, 0, raw.decode("utf-8", "replace"), journal)):
                print(f"gauntlet: verified green {clean_task} log for {module} ({candidate})")
                return 0
    print(no_match)
    return 1


def run_git(*args):
    """git in the current directory for full_base_ref: the CompletedProcess. A git that cannot be started answers like
    one that failed - no exception ends the hook."""
    try:
        return subprocess.run(["git", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return subprocess.CompletedProcess(args, 127, b"", b"")


def configured_remotes(run_git):
    listing = run_git("remote")
    return listing.stdout.decode("utf-8", "replace").split() if listing.returncode == 0 else []


def full_base_ref(base_ref, run_git, remotes=None):
    """The base as a full ref name, so that a branch or tag named origin/main does not stand in for the remote-tracking
    branch: refs/... as written; <remote>/<branch> of a configured remote -> refs/remotes/<remote>/<branch>; a local
    branch -> refs/heads/<name>; else as written. The same rule as guard.py and report_check.py. run_git(*args) runs
    git in the repository and returns the CompletedProcess."""
    if base_ref.startswith("refs/"):
        return base_ref
    remotes = configured_remotes(run_git) if remotes is None else remotes
    if any(base_ref.startswith(r + "/") for r in remotes):
        return "refs/remotes/" + base_ref
    if run_git("show-ref", "--verify", "--quiet", "refs/heads/" + base_ref).returncode == 0:
        return "refs/heads/" + base_ref
    return base_ref


def base_remote_branch(full, base_ref, remotes):
    """(remote, branch) of the base branch from its full ref name: refs/remotes/<remote>/<branch> with the longest
    configured remote that fits (a remote may be named up/stream), refs/heads/<branch> with no remote. A base the
    repository cannot place keeps the old reading: what follows the first `/`. The same rule as guard.py."""
    if full.startswith("refs/remotes/"):
        rest = full[len("refs/remotes/"):]
        remote = max((r for r in remotes if rest.startswith(r + "/")), key=len, default=None) or rest.split("/", 1)[0]
        return remote, rest[len(remote) + 1:]
    if full.startswith("refs/heads/"):
        return None, full[len("refs/heads/"):]
    return None, base_ref.split("/", 1)[1] if "/" in base_ref else base_ref


def session_base():
    """What session_start.sh needs of baseRef, a value per line: the base as written (origin/main when unset or
    empty), its full ref name, the remote that holds it and its branch there. The remote is empty for a local branch
    and for a base no configured remote places (refs/remotes/gone/main too): there is nothing to fetch it from, and
    a name that is no remote would be fetched as a path."""
    base = properties().get("baseRef", "").strip() or "origin/main"
    remotes = configured_remotes(run_git)
    full = full_base_ref(base, run_git, remotes)
    remote, branch = base_remote_branch(full, base, remotes)
    return [base, full, remote if remote in remotes else "", branch]


def diff_digest(base_ref, list_paths=False, since_ref=None):
    """Read-only canonical changed-file count and 16-hex SHA-256 digest against base_ref (no octal path escaping)."""
    base = (base_ref or "").strip()
    if not base or base.startswith("-"):
        sys.stderr.write(f"gauntlet: invalid base ref for --diff-digest: {base_ref!r}\n")
        return 2
    since = None
    if since_ref is not None:
        since = since_ref.strip()
        if not re.fullmatch(r"[0-9a-fA-F]{7,40}", since):
            sys.stderr.write(
                f"gauntlet: --since must be a commit hex SHA (7..40 hex chars, not symbolic ref): {since_ref!r}\n"
            )
            return 2
    cwd = os.getcwd()
    base_env = dict(os.environ)
    base_env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_PAGER="cat", PAGER="cat", GIT_NO_LAZY_FETCH="1")
    git_prefix = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false"]
    def run_digest_git(cwd_dir, env_map, *git_args, capture_err=False):
        return subprocess.run(
            [*git_prefix, *git_args],
            cwd=cwd_dir,
            env=env_map,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if capture_err else subprocess.DEVNULL,
        )

    try:
        top_proc = run_digest_git(cwd, base_env, "rev-parse", "--show-toplevel")
    except OSError as e:
        sys.stderr.write(f"gauntlet: cannot run git for --diff-digest: {e}\n")
        return 2
    top = top_proc.stdout.decode("utf-8", "replace").strip() if top_proc.returncode == 0 else ""
    if not top:
        sys.stderr.write(f"gauntlet: {cwd} is not inside a git work tree\n")
        return 2
    real_top = os.path.realpath(top)
    try:
        base = full_base_ref(base, lambda *a: run_digest_git(real_top, base_env, *a))
        mb_proc = run_digest_git(real_top, base_env, "merge-base", base, "HEAD", capture_err=True)
    except OSError as e:
        sys.stderr.write(f"gauntlet: cannot run git for --diff-digest: {e}\n")
        return 2
    mb = mb_proc.stdout.decode("utf-8", "replace").strip() if mb_proc.returncode == 0 else ""
    if not mb:
        err = mb_proc.stderr.decode("utf-8", "replace").strip()
        sys.stderr.write(f"gauntlet: cannot find merge-base of {base} and HEAD" + (f": {err}" if err else "") + "\n")
        return 2
    rev_sha = None
    head_sha = None
    if since is not None:
        try:
            head_proc = run_digest_git(real_top, base_env, "rev-parse", "--verify", "HEAD^{commit}", capture_err=True)
            rev_proc = run_digest_git(real_top, base_env, "rev-parse", "--verify", f"{since}^{{commit}}", capture_err=True)
        except OSError as e:
            sys.stderr.write(f"gauntlet: cannot run git for --diff-digest: {e}\n")
            return 2
        head_sha = head_proc.stdout.decode("utf-8", "replace").strip() if head_proc.returncode == 0 else ""
        rev_sha = rev_proc.stdout.decode("utf-8", "replace").strip() if rev_proc.returncode == 0 else ""
        if not rev_sha:
            err = rev_proc.stderr.decode("utf-8", "replace").strip()
            sys.stderr.write(f"gauntlet: cannot resolve --since commit {since!r}" + (f": {err}" if err else "") + "\n")
            return 2
        try:
            anc_mb = run_digest_git(real_top, base_env, "merge-base", "--is-ancestor", mb, rev_sha)
            anc_head = run_digest_git(real_top, base_env, "merge-base", "--is-ancestor", rev_sha, "HEAD")
        except OSError as e:
            sys.stderr.write(f"gauntlet: cannot run git for --diff-digest: {e}\n")
            return 2
        if anc_mb.returncode != 0 or anc_head.returncode != 0:
            sys.stderr.write(
                f"gauntlet: --since {since} ({rev_sha[:12]}) is not on this branch between merge-base {mb[:12]} and HEAD\n"
            )
            return 2
    try:
        idx_proc = run_digest_git(real_top, base_env, "rev-parse", "--git-path", "index")
    except OSError as e:
        sys.stderr.write(f"gauntlet: cannot run git for --diff-digest: {e}\n")
        return 2
    idx_rel = idx_proc.stdout.decode("utf-8", "replace").strip() if idx_proc.returncode == 0 else ""
    idx_src = os.path.join(real_top, idx_rel) if idx_rel else ""
    tmp_dir_path = None
    diff_env = dict(base_env)
    try:
        if idx_src and os.path.isfile(idx_src):
            try:
                tmp_dir_path = tempfile.mkdtemp(prefix="gauntlet-digest-idx-")
                tmp_idx = os.path.join(tmp_dir_path, "index")
                # copy2 keeps the index's own timestamps: git re-reads the content of a file whose mtime is not older
                # than the index (a "racily clean" entry). A copy stamped now (copyfile) lost that, and an edit of the
                # same size made in the second of the last index write read as unchanged a second later
                shutil.copy2(idx_src, tmp_idx)
                diff_env["GIT_INDEX_FILE"] = tmp_idx
            except OSError:
                if tmp_dir_path:
                    shutil.rmtree(tmp_dir_path, ignore_errors=True)
                    tmp_dir_path = None
        try:
            diff_proc = run_digest_git(
                real_top, diff_env,
                "-c", "diff.external=", "-c", "diff.noprefix=false",
                "diff", "-z", "--name-only", "--no-renames", "--ignore-submodules=none", mb,
                capture_err=True,
            )
            ls_proc = run_digest_git(
                real_top, diff_env,
                "ls-files", "-z", "--others", "--exclude-standard",
                capture_err=True,
            )
            since_diff_proc = None
            if rev_sha is not None:
                since_diff_proc = run_digest_git(
                    real_top, diff_env,
                    "-c", "diff.external=", "-c", "diff.noprefix=false",
                    "diff", "-z", "--name-only", "--no-renames", "--ignore-submodules=none", rev_sha,
                    capture_err=True,
                )
        except OSError as e:
            sys.stderr.write(f"gauntlet: cannot run git for --diff-digest: {e}\n")
            return 2
    finally:
        if tmp_dir_path:
            shutil.rmtree(tmp_dir_path, ignore_errors=True)
    if diff_proc.returncode != 0 or ls_proc.returncode != 0 or (since_diff_proc is not None and since_diff_proc.returncode != 0):
        sys.stderr.write("gauntlet: git diff / ls-files failed during --diff-digest\n")
        return 2
    if rev_sha is not None and head_sha and rev_sha == head_sha and not since_diff_proc.stdout and not ls_proc.stdout:
        sys.stderr.write(
            f"gauntlet: --since {since} ({rev_sha[:12]}) points to unchanged HEAD; "
            f"pass the previous review round's commit (strictly older than the current state)\n"
        )
        return 2
    raw_paths = set()
    for chunk in (diff_proc.stdout + b"\0" + ls_proc.stdout).split(b"\0"):
        if chunk:
            raw_paths.add(chunk.decode("utf-8", "surrogateescape"))
    paths = sorted(raw_paths)
    h = hashlib.sha256()
    for p in paths:
        h.update(p.encode("utf-8", "surrogateescape") + b"\0")
    digest16 = h.hexdigest()[:16]
    if rev_sha is not None:
        since_changed_raw = set()
        for chunk in (since_diff_proc.stdout + b"\0" + ls_proc.stdout).split(b"\0"):
            if chunk:
                since_changed_raw.add(chunk.decode("utf-8", "surrogateescape"))
        changed_set = {p for p in paths if p in since_changed_raw}
        changed_n = len(changed_set)
        if changed_n == 0:
            sys.stderr.write(
                f"gauntlet: --since {since} ({rev_sha[:12]}) has 0 changed PR diff files; "
                f"delta mode is only valid in round 2+ after edits since the previous review commit\n"
            )
            return 2
        unchanged_n = len(paths) - changed_n
        header = (f"M={len(paths)} sha256={digest16} changed_since={changed_n} "
                  f"unchanged_since={unchanged_n} since={rev_sha[:12]}\n")
        sys.stdout.buffer.write(header.encode("utf-8"))
        if list_paths:
            for p in paths:
                tag = b"CHANGED\t" if p in changed_set else b"UNCHANGED\t"
                sys.stdout.buffer.write(tag + p.encode("utf-8", "surrogateescape") + b"\n")
    else:
        sys.stdout.buffer.write(f"M={len(paths)} sha256={digest16}\n".encode("utf-8"))
        if list_paths:
            for p in paths:
                sys.stdout.buffer.write(p.encode("utf-8", "surrogateescape") + b"\n")
    sys.stdout.buffer.flush()
    return 0


def tree_fingerprint(exclude=()):
    """Content of every tracked or untracked (not ignored) file under the watched paths - not HEAD."""
    h = hashlib.sha256()
    pathspec = watched() + [f":(exclude){e}" for e in exclude]
    files = git_bytes("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *pathspec)
    for path in sorted(set(p for p in files.decode("utf-8", "replace").split("\0") if p)):
        h.update(path.encode() + b"\0")
        if not regular_file(path):              # a directory, a broken link - and a device or a fifo, never read
            h.update(b"<missing>")
            continue
        try:
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 16), b""):
                    h.update(chunk)
        except OSError:
            h.update(b"<missing>")
    return h.hexdigest()


PROPERTY = re.compile(r"([^=:\s]+)\s*[=:]?\s*(.*)$")


def parse_properties(text):
    props = {}
    for line in text.splitlines():
        m = PROPERTY.match(line.strip())
        if m and line.strip()[0] not in "#!":
            props[m.group(1)] = m.group(2).strip()
    return props


def properties():
    """The settings of gauntlet.properties with the separators java.util.Properties reads (gauntlet.gradle loads
    the same file with it): `key=value`, `key: value` and `key value`; `#` and `!` start a comment line."""
    return parse_properties(read(PROPERTIES))


def module_properties(module):
    """The common settings with the module's overlay on top; module keys win, as in gauntlet.gradle."""
    props = properties()
    if module != ".":
        props.update(parse_properties(read(os.path.join("gauntlet", "config", module, "gauntlet.properties"))))
    return props


def effective_host_settings(project_dir=".", module=".", env=None):
    """Project/module settings overlaid with out-of-git local host.properties (ignored in CI)."""
    hs_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "host_sizing.py")
    spec = importlib.util.spec_from_file_location("_gauntlet_host_sizing", hs_path)
    hs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hs)
    eff = {"gherkin.shards": "1", "pit.threads": "4"}
    eff.update(hs.load_project_properties(project_dir, "" if module == "." else module))
    eff.update(hs.load_host_properties(project_dir, env=env))
    return eff


def test_inputs(props):
    """Files outside the source sets that the tests read (INPUT_KEYS), relative to the build: a change to one - or its
    removal - is a code change. An absolute path or one with '..' is no input here; gauntlet.gradle rejects it."""
    entries = [p.strip() for key in INPUT_KEYS for p in props.get(key, "").split(",") if p.strip()]
    return list(dict.fromkeys(p for p in entries if not p.startswith("/") and ".." not in p.split("/")))


def module_features_dir(module, props):
    """Configured acceptance.features directory of one build relative to the repository root (build root '.' and
    outside-repo ignored; gauntlet.gradle rejects them as configuration errors)."""
    value = props.get("acceptance.features", "").strip() or DEFAULT_FEATURES
    path = os.path.normpath(os.path.join(module, value)).replace(os.sep, "/").strip("/")
    if not path or path == "." or path == module or os.path.isabs(path) or path == ".." or path.startswith("../"):
        return None
    return path


def build_inputs(module, props):
    """What the gate of one build reads outside its watched paths, relative to the repository root: the files its tests
    read (INPUT_KEYS), the waivers file of riskCensus, and the configured acceptance.features directory (which may live
    outside src/). A change to one, its creation or its removal, is a code change. The waivers file is risk.waivers of
    the build's settings, relative to the build as risks.gradle reads it (risk-waivers.txt when unset); a path outside
    the repository is no input here."""
    inputs = [under(module, p) for p in test_inputs(props)]
    waivers = os.path.normpath(os.path.join(module, props.get(WAIVERS_KEY, "").strip() or WAIVERS_DEFAULT))
    waivers = waivers.replace(os.sep, "/")
    if not os.path.isabs(waivers) and waivers != ".." and not waivers.startswith("../"):
        inputs.append(waivers)
    fdir = module_features_dir(module, props)
    if fdir:
        inputs.append(fdir)
    return list(dict.fromkeys(inputs))


def module_dirs(value):
    """The module list as CI reads it: comma-separated, every entry stripped of blanks and slashes and read as a
    path - ./core, core/. and core/ are core, . and ./ the build at the repository root. Git names a changed
    path without ./, so an entry kept as written named no path and its build was never run."""
    dirs = []
    for entry in value.split(","):
        d = os.path.normpath(entry.strip()).replace(os.sep, "/").strip("/") if entry.strip() else ""
        if d and d not in dirs:
            dirs.append(d)
    return [] if dirs == ["."] else dirs


def under(module, rel):
    """A path inside a module as git names it ('.' = the build at the repository root: no prefix)."""
    return rel if module == "." else module + "/" + rel


def configure_module():
    """Point every path at the modules' build directories when the build is not at the repository root."""
    global MODULES, WATCHED, REPORT_DIRS, INPUTS
    MODULES = module_dirs(properties().get("module", ""))
    if MODULES:
        WATCHED = [under(m, p) for m in MODULES for p in BUILD_FILES] + ["gauntlet"]
        REPORT_DIRS = [under(m, p) for m in MODULES for p in REPORT_DIRS]
        INPUTS = list(dict.fromkeys(p for m in MODULES for p in build_inputs(m, module_properties(m))))
    else:
        INPUTS = build_inputs(".", properties())


def watched():
    """Pathspecs of what the gate checks: build paths that do not exist are left out, test inputs never are -
    deleting one must count as a change."""
    return existing(WATCHED) + INPUTS


def affected_modules(changed):
    """Which builds a change touches: a module's own directory, its gauntlet/config/<module>/ overlay, or -
    for any shared gauntlet file (common config/, tools/, gauntlet.gradle) - every module, since they all
    read it. Without modules the single build at the repository root is '.'."""
    if not MODULES:
        return ["."]
    touched, shared = set(), False
    inputs = {m: build_inputs(m, module_properties(m)) for m in MODULES}
    for p in changed:
        # a build input outside the module's directory (risk.waivers=../risk-waivers.txt or acceptance.features=../specs)
        # touches the builds that read it
        touched.update(m for m in MODULES if any(p == inp or p.startswith(inp + "/") for inp in inputs[m]))
        # Longest (most specific) prefix wins: with module=core,core/adapter a change inside core/adapter
        # belongs to the nested build, not the parent core - the first match depended on module order.
        # A root build listed beside modules ('.') owns what no module owns, except the gauntlet's own files.
        owner = max((m for m in MODULES if p.startswith(m + "/") or (m == "." and not p.startswith("gauntlet/"))),
                    key=lambda m: 0 if m == "." else len(m), default=None)
        if owner:
            touched.add(owner)
        elif p.startswith("gauntlet/config/"):
            overlay = max((m for m in MODULES if p.startswith("gauntlet/config/" + m + "/")), key=len, default=None)
            if overlay:
                touched.add(overlay)
            else:
                shared = True   # a common config file: every module reads it
        elif p.startswith("gauntlet/"):
            shared = True       # shared tooling, gradle script or hooks: every module runs it
    return list(MODULES) if shared else [m for m in MODULES if m in touched]


def features_dirs():
    # as gauntlet.gradle reads it: an empty value is the default, and "./src/.../features/" is "src/.../features"
    builds = MODULES if MODULES else ["."]
    specs = []
    for m in builds:
        fdir = module_features_dir(m, module_properties(m))
        if fdir:
            specs.append(fdir)
    return list(dict.fromkeys(specs))


def specs_pending_approval(features):
    """Feature files that are changed but not committed wait for the human's 'yes' in the chat.
    Once committed on the branch they are the approved specification (and the guard freezes them)."""
    specs = [f for f in features if os.path.isdir(f)]
    if not specs:
        return False
    status = git_bytes("status", "--porcelain", "--untracked-files=all", "--", *specs)
    return bool(status.strip())


def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def newer_than(stamp, dirs):
    """Any file under dirs modified after stamp."""
    for d in dirs:
        for root, _, files in os.walk(d):
            for name in files:
                if mtime(os.path.join(root, name)) > stamp:
                    return True
    return False


def module_report_dirs(module):
    """The Gradle report directories of ONE module ('.' = the repository root), so its red-run cache is
    judged against its own reports rather than every module's combined REPORT_DIRS."""
    base = "" if module == "." else module + "/"
    return [base + "build/test-results", base + "build/reports"]


def existing_state_dir():
    path = git("rev-parse", "--git-path", "gauntlet-hook")
    return path if path and not os.path.islink(path) and os.path.isdir(path) else None


def state_dir():
    path = git("rev-parse", "--git-path", "gauntlet-hook")
    if not path:
        return None
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return None     # e.g. .git/gauntlet-hook is a file: no state, the caller says so
    return path


def git(*args):
    return git_bytes(*args).decode("utf-8", "replace").strip()


def git_bytes(*args):
    try:
        return subprocess.run(["git", "-c", "core.quotePath=false", *args], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL).stdout
    except OSError:
        return b""


def existing(paths):
    """Pathspec for the read-only git queries. Keep a watched path that exists on disk OR is still known
    to git (index or HEAD): a tracked build.gradle the agent deleted is absent on disk but must stay in
    scope, otherwise its deletion is invisible and the module's build is skipped. A deleted directory
    stays while git tracks files under it. Fall back to '.' only when nothing is known."""
    kept = [p for p in paths if os.path.exists(p)]
    absent = [p for p in paths if not os.path.exists(p)]
    if absent:
        known = {p for p in git_bytes("ls-files", "-z", "--", *absent).decode("utf-8", "replace").split("\0") if p}
        known.update(p for p in git_bytes("ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *absent)
                     .decode("utf-8", "replace").split("\0") if p)
        kept += [p for p in absent if p in known or any(k.startswith(p + "/") for k in known)]
    return kept or ["."]


def safe(value):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value))[:80]


def read(path):
    # a byte that is not UTF-8 (a comment saved as ISO-8859-1 or CP1251) is replaced, as Gradle replaces it: a hook
    # that died on it exited 1, and Claude Code let the agent stop without the gate ever running
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def try_write(path, text):
    try:
        write(path, text)
    except OSError:
        pass


def remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


if __name__ == "__main__":
    sys.exit(main())
