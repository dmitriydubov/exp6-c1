#!/usr/bin/env python3
"""Risk map of a change: the triggers of the risk classes of gauntlet/risks.md in the changed lines.

Read-only and deterministic; needs Python 3 and git, like symbol_map.py. It looks at src/main/java/** and
src/main/resources/** (schema, migrations, properties) of the build, never at tests.

  python3 gauntlet/tools/risk_map.py                    the lines changed since baseRef (gauntlet.properties), with the
                                                        uncommitted ones, like the gates' scope
  python3 gauntlet/tools/risk_map.py --base origin/main the lines changed since that ref
  python3 gauntlet/tools/risk_map.py --all              all the code
  python3 gauntlet/tools/risk_map.py --module core      a build of a monorepo (a directory under the repository root)

Without --module the build is the directory the map runs in: the repository root of a single build or a module of
module= in gauntlet/config/gauntlet.properties. From any other directory - the root of a monorepo, gauntlet/, src/ -
every mode exits 2 and names the command of each build.

Writes build/gauntlet/risk-map.json of the build and prints the map as a Markdown table: class, file:line, trigger.
--out, --report and --declarations write under build/ of the build only, the path as the system resolves it, links
included: any other path exits 2 and nothing is written. --declarations FILE also writes what riskProbes probes: the controller methods and request body types whose
declaration lines the diff touched ("all" with --all). The JSON carries the same scope under "probe", with the
settings of riskProbes from gauntlet/config/risks.properties and the @SpringBootApplication class the probe test
starts from. A class the owner switched off (risk.<class>.off in gauntlet/config/risks.properties) is left out of the
map and named with its reason.

--census (riskCensus) judges the map against the risk-* tests that ran and the waivers of risk-waivers.txt: a waiver
line needs a class of gauntlet/risks.md and a reason, and one that names no trigger of the map is a warning. A waiver
names its trigger by line, by method or by signature - parse(char[]), the simple names of the parameter types; a
method name waives nothing when overloads of the name carry triggers of the class. It checks
the seven classes of CENSUS_CLASSES and those risk.<class>.census=on switches in; the other classes of the map are
named with the number of their triggers, for the card and the reviewer. An SQL
trigger of risk-order carries the last sort key of its query, found in the schema among the tables of the query: a key
that is not a monotonic column (IDENTITY, AUTO_INCREMENT, SERIAL, GENERATED ... AS IDENTITY, a sequence), or whose
table the schema does not show, is closed by a waiver only, since a test that runs the query does not prove the order
of rows with equal first keys. In a diff an ORDER BY trigger is new when a line from ORDER BY to its last key changed.

  python3 gauntlet/tools/risk_map.py --baseline [--module core]

--baseline writes the owner's baseline of the old code, gauntlet/config/risk-baseline.txt (of a module:
gauntlet/config/<module>/risk-baseline.txt), from what riskCensus and riskProbes left open in a run over all the code
at the current HEAD (build/gauntlet/risk/risk-debt.txt and build/gauntlet/risk/probe/report/risk-debt.txt, or --debt
FILE): a trigger is "<class> <path> <its line, blanks collapsed>", without the line number, so that a shift of lines
keeps the match; an endpoint "<class> <METHOD> <path>"; the error handler of a controller "risk-infra-errors handler
<controller class>". At scope=all the census and the probe are red only outside the list, and each names the entries
that are closed or gone; at scope=changed the list is not read. The comments at the top of the file are kept.

  python3 gauntlet/tools/risk_map.py --baseline-prune [--module core]

--baseline-prune drops from the owner's list the entries that the same run over all the code at the current HEAD
closed - by a tagged test or a waiver - or no longer has in the map, and adds none: every other line of the file stays.
A trigger entry is judged when the census checks its class, an entry of riskProbes when the probe ran over all the
code at this HEAD; a probe the kit skipped keeps its entries, and the reason is printed.

  python3 gauntlet/tools/risk_map.py --metric --first <sha> [--head <sha>] [--base <ref>]

--metric is the share of the classes of the final map (the change from the merge base to --head) that the first push
of the branch (--first, the head of the branch then) already closed, statically: a test of src/test tagged
@Tag("<class>") or a scenario of src/acceptanceTest tagged @<class>, or a waiver line of the class that names a file
of its triggers. No test runs: riskCensus judges the final head. --rejected "<class> <path>:<line, method or
signature>" drops the waivers the reviewer rejected (matched by class and path). The settings (gauntlet.properties,
risks.properties and the module's overlays) are those committed at --head, the waivers file is the one risk.waivers
named at --first: the working copy does not change the metric. The last line goes to the PR description.
"""
import argparse
import bisect
import collections
import copy
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys

CLASSES = ("risk-storage", "risk-input-cost", "risk-order", "risk-race", "risk-atomicity", "risk-replay",
           "risk-infra-errors", "risk-time", "risk-money", "risk-state", "risk-volume", "risk-contract")
CLASS_ORDER = {name: i for i, name in enumerate(CLASSES)}
# the classes riskCensus requires a tagged test or a waiver for; the others stay in the map, in the card and in the
# reviewer's verdict, and risk.<class>.census=on in gauntlet/config/risks.properties switches one in
CENSUS_CLASSES = ("risk-storage", "risk-input-cost", "risk-order", "risk-race", "risk-atomicity", "risk-replay",
                  "risk-infra-errors")
BASELINE = "risk-baseline.txt"   # the owner's baseline of the old code, in gauntlet/config (a module's: its directory)
DEBT = "risk-debt.txt"           # what a run over all the code left open; riskCensus and riskProbes write it
HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE")
RUN_ALL = "./gradlew riskCensus riskProbes -Pgauntlet.scope=all --continue"
JAVA_ROOT = "src/main/java/"
RESOURCES_ROOT = "src/main/resources/"
RESOURCE_EXTS = (".sql", ".properties", ".yml", ".yaml")

# kind of a trigger: how riskCensus closes it
JAVA = "java"          # an executable line: a test tagged risk-* executes it (or its method, for a line without code)
METHOD = "method"      # a method as a whole (annotation, header, read-and-write): a risk-* test executes the method
DECL = "decl"          # a declaration outside methods (field, type, constant): a passing tagged test is enough
SQL = "sql"            # SQL text in a resource or a constant: a passing tagged test is enough
PROPS = "props"        # a property: a passing tagged test is enough
# whatever its kind, an SQL trigger of risk-order with a last sort key that is not monotonic is closed by a waiver only


class UsageError(Exception):
    pass


class NoBuild(UsageError):
    """The map runs without --module in a directory that is no build: the builds it could mean, "." for the
    repository root."""

    def __init__(self, builds):
        super().__init__(builds)
        self.builds = builds

    def explain(self, argv):
        if self.builds == ["."]:
            return ("the build is the repository root (module= of gauntlet/config/gauntlet.properties is empty): "
                    "run from it\n  " + self._command(argv, "."))
        return (f"module={','.join(self.builds)} in gauntlet/config/gauntlet.properties: the map of a monorepo is the "
                "map of one build - run from the repository root\n"
                + "\n".join(f"  {self._command(argv, b)} --module {shlex.quote(b)}" for b in self.builds))

    @staticmethod
    def _command(argv, build):
        """The invocation rewritten for a build run from the repository root: --out, --report and --declarations
        point under <build>/build/ (or build/ for the root build) so the suggested command passes rule 17.1."""
        options = {f"--{name}" for name in WRITTEN}
        rewritten, i = ["python3 gauntlet/tools/risk_map.py"], 0
        while i < len(argv):
            arg = argv[i]
            if arg in options and i + 1 < len(argv):
                rewritten += [arg, shlex.quote(NoBuild._under_build(argv[i + 1], build))]
                i += 2
            elif "=" in arg and arg.split("=", 1)[0] in options:
                opt, val = arg.split("=", 1)
                rewritten.append(f"{opt}={shlex.quote(NoBuild._under_build(val, build))}")
                i += 1
            else:
                rewritten.append(shlex.quote(arg))
                i += 1
        return " ".join(rewritten)

    @staticmethod
    def _under_build(path, build):
        """Rewrite a written path so it lands inside build/ of the given build from the repository root."""
        prefix = "build" if build == "." else f"{build}/build"
        norm = os.path.normpath(path.replace("\\", "/")).replace(os.sep, "/")
        if norm.startswith("build/"):
            tail = norm[len("build/"):]
        elif "/build/" in norm:
            tail = norm.split("/build/", 1)[1]
        else:
            name = os.path.basename(norm.rstrip("/"))
            tail = name if name and name not in (".", "..", "build") else "risk-map.json"
        return f"{prefix}/{tail}"


# ------------------------------------------------------------------------------------------------ git and config

def git(root, *args, check=True):
    r = subprocess.run(["git", "-C", root, "-c", "core.quotePath=false", *args], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE)
    if check and r.returncode != 0:
        raise UsageError(f"git {' '.join(args)}: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


def read_properties(path):
    """java.util.Properties of a file for the keys the kit uses; no file - no keys."""
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return parse_properties(f.read())


def parse_properties(text):
    """java.util.Properties for the keys the kit uses: comments, key=value, key:value, key value, continuations."""
    props = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].lstrip()
        i += 1
        if not line or line[0] in "#!":
            continue
        while line.endswith("\\") and not line.endswith("\\\\") and i < len(lines):
            line = line[:-1] + lines[i].lstrip()
            i += 1
        m = re.match(r"((?:\\.|[^=:\s\\])+)\s*[=:\s]\s*(.*)$", line)
        key, value = (m.group(1), m.group(2)) if m else (line, "")
        unescape = lambda s: re.sub(r"\\(.)", lambda e: {"t": "\t", "n": "\n"}.get(e.group(1), e.group(1)), s)
        props[unescape(key)] = unescape(value).strip()
    return props


def module_dirs(value):
    """The builds of module= in gauntlet.properties as CI reads them: comma-separated paths - ./core and core/ are
    core, . is the build at the repository root; an empty list is a single build at the root."""
    dirs = []
    for entry in value.split(","):
        raw = entry.strip().replace("\\", "/")
        d = os.path.normpath(raw).replace(os.sep, "/").strip("/") if raw else ""
        if d and d not in dirs:
            dirs.append(d)
    return [] if dirs == ["."] else dirs


def normalize_module(raw):
    """Normalize an explicit --module value the way module_dirs normalizes module= entries, rejecting absolute paths
    and parent-directory escapes before reading files or writing debt."""
    text = raw.strip()
    slashed = text.replace("\\", "/")
    if os.path.isabs(text) or os.path.isabs(slashed) or re.match(r"^[A-Za-z]:", text):
        raise UsageError(f"--module {raw}: a directory inside the repository")
    if not slashed:
        return ""
    norm = os.path.normpath(slashed).replace(os.sep, "/").strip("/")
    if norm == ".":
        return ""
    if norm == ".." or norm.startswith("../"):
        raise UsageError(f"--module {raw}: a directory inside the repository")
    return norm


class Project:
    """The repository, the build (module) inside it and the kit's configuration for that build."""

    def __init__(self, module=None, cwd=None, commit=None):
        cwd = os.path.abspath(cwd or os.getcwd())
        top = git(cwd, "rev-parse", "--show-toplevel", check=False)
        if top is None:
            raise UsageError("not inside a git repository")
        self.root = os.path.realpath(top.strip())
        if commit is not None:
            self.settings = parse_properties(
                git(self.root, "show", f"{commit}:gauntlet/config/gauntlet.properties", check=False) or ""
            )
            if module is None:
                module = self.build_at(os.path.relpath(os.path.realpath(cwd), self.root).replace(os.sep, "/"),
                                       check_fs=False)
            module = normalize_module(module)
            self.module = module
            self.dir = os.path.join(self.root, module) if module else self.root
            if module:
                trees = git(self.root, "ls-tree", "-d", "-z", "--name-only", commit, "--", module, check=False) or ""
                if module not in trees.split("\0"):
                    raise UsageError(f"--module {module}: no such directory at {commit[:12]}")
            self.settings = self.committed(commit, "gauntlet.properties")
            self.risks = self.committed(commit, "risks.properties")
            return
        config = os.path.join(self.root, "gauntlet", "config")
        self.settings = read_properties(os.path.join(config, "gauntlet.properties"))
        if module is None:
            module = self.build_at(os.path.relpath(os.path.realpath(cwd), self.root).replace(os.sep, "/"),
                                   check_fs=True)
        module = normalize_module(module)
        candidate = os.path.join(self.root, module) if module else self.root
        real_dir = os.path.realpath(candidate)
        if real_dir != self.root and not real_dir.startswith(self.root + os.sep):
            raise UsageError(f"--module {module}: a directory inside the repository")
        if not os.path.isdir(real_dir):
            raise UsageError(f"--module {module}: no such directory")
        self.dir = real_dir
        self.module = "" if real_dir == self.root else os.path.relpath(real_dir, self.root).replace(os.sep, "/")
        if self.module:
            self.settings.update(read_properties(os.path.join(config, self.module, "gauntlet.properties")))
        self.risks = read_properties(os.path.join(config, "risks.properties"))
        if self.module:
            self.risks.update(read_properties(os.path.join(config, self.module, "risks.properties")))

    def at(self, commit):
        """The project with its settings as committed at the commit - gauntlet.properties, risks.properties and the
        module's overlays of both: what the map of a commit is built with, whatever the working copy holds."""
        view = copy.copy(self)
        view.settings = self.committed(commit, "gauntlet.properties")
        view.risks = self.committed(commit, "risks.properties")
        return view

    def committed(self, commit, name):
        props = {}
        for path in [f"gauntlet/config/{name}"] + ([f"gauntlet/config/{self.module}/{name}"] if self.module else []):
            props.update(parse_properties(git(self.root, "show", f"{commit}:{path}", check=False) or ""))
        return props

    def build_at(self, rel, check_fs=True):
        """The build of the directory the map runs in without --module: the repository root of a single build or a
        module of the list. Any other directory names no build - in a monorepo the root would map nothing."""
        builds = module_dirs(self.settings.get("module", "")) or ["."]
        if rel in builds:
            return "" if rel == "." else rel
        if check_fs:
            for b in builds:
                if b == ".":
                    continue
                real_b = os.path.realpath(os.path.join(self.root, b))
                if (real_b == self.root or real_b.startswith(self.root + os.sep)) and os.path.isdir(real_b):
                    canon = "." if real_b == self.root else os.path.relpath(real_b, self.root).replace(os.sep, "/")
                    if rel == canon:
                        return "" if canon == "." else canon
        raise NoBuild(builds)

    def baseline_path(self):
        """The owner's baseline of the old code: gauntlet/config/risk-baseline.txt, of a module in its directory."""
        return os.path.join(self.root, "gauntlet", "config", *([self.module] if self.module else []), BASELINE)

    def baseline_name(self):
        return os.path.relpath(self.baseline_path(), self.root).replace(os.sep, "/")

    def baseline_command(self):
        """The owner's command that writes the baseline of this build, run from the repository root."""
        return "python3 gauntlet/tools/risk_map.py --baseline" + (
            f" --module {shlex.quote(self.module)}" if self.module else ""
        )

    def prune_command(self):
        """The owner's command that drops closed or gone entries of this build's baseline, run from the repository root."""
        return "python3 gauntlet/tools/risk_map.py --baseline-prune" + (
            f" --module {shlex.quote(self.module)}" if self.module else ""
        )

    def rel(self, path):
        """A path of the repository relative to the build."""
        return path[len(self.module) + 1:] if self.module else path

    def repo_path(self, rel):
        return f"{self.module}/{rel}" if self.module else rel

    def off_classes(self):
        """{class: reason} of risk.<class>.off in risks.properties: the owner switched the class off for the project."""
        found = {}
        for key in sorted(self.risks):
            m = re.fullmatch(r"risk\.(risk-[a-z-]+)\.off", key)
            if not m:
                continue
            if m.group(1) not in CLASS_ORDER:
                raise UsageError(f"risks.properties: {key}: no such class in gauntlet/risks.md")
            if not self.risks[key].strip():
                raise UsageError(f"risks.properties: {key}: the value is the reason, {key}=<reason>")
            found[m.group(1)] = self.risks[key].strip()
        return found

    def census_classes(self):
        """The classes riskCensus checks: the kit's CENSUS_CLASSES and those risk.<class>.census=on switches in."""
        found = set(CENSUS_CLASSES)
        for key in sorted(self.risks):
            m = re.fullmatch(r"risk\.(risk-[a-z-]+)\.census", key)
            if not m:
                continue
            if m.group(1) not in CLASS_ORDER:
                raise UsageError(f"risks.properties: {key}: no such class in gauntlet/risks.md")
            value = self.risks[key].strip()
            if value not in ("", "on"):
                raise UsageError(f"risks.properties: {key}={value}: on or nothing")
            if value == "on":
                found.add(m.group(1))
        return found

    def custom_triggers(self):
        found = []
        for key in sorted(self.risks):
            m = re.fullmatch(r"risk\.(risk-[a-z-]+)\.trigger", key)
            if not m:
                continue
            if m.group(1) not in CLASS_ORDER:
                raise UsageError(f"risks.properties: {key}: no such class in gauntlet/risks.md")
            try:
                found.append((m.group(1), re.compile(self.risks[key]), self.risks[key]))
            except re.error as e:
                raise UsageError(f"risks.properties: {key}: not a regular expression ({e})")
        return found


def scanned(rel):
    return (rel.startswith(JAVA_ROOT) and rel.endswith(".java")) or \
        (rel.startswith(RESOURCES_ROOT) and rel.endswith(RESOURCE_EXTS))


class Tree:
    """Where the files come from: the working tree, or a commit."""

    def __init__(self, project, commit=None):
        self.project, self.commit = project, commit

    def files(self):
        p = self.project
        roots = [p.repo_path(JAVA_ROOT.rstrip("/")), p.repo_path(RESOURCES_ROOT.rstrip("/"))]
        if self.commit:
            out = git(p.root, "ls-tree", "-r", "-z", "--name-only", self.commit, "--", *roots) or ""
        else:
            out = (git(p.root, "ls-files", "-z", "--", *roots) or "") + \
                  (git(p.root, "ls-files", "-z", "--others", "--exclude-standard", "--", *roots) or "")
        rels = {p.rel(path) for path in out.split("\0") if path}
        if not self.commit:
            rels = {r for r in rels if os.path.isfile(os.path.join(p.dir, r))}
        return sorted(r for r in rels if scanned(r))

    def read(self, rel):
        p = self.project
        if self.commit:
            out = subprocess.run(["git", "-C", p.root, "show", f"{self.commit}:{p.repo_path(rel)}"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            return out.stdout.decode("utf-8", "replace") if out.returncode == 0 else None
        try:
            with open(os.path.join(p.dir, rel), encoding="utf-8", errors="replace", newline="") as f:
                return f.read().replace("\r\n", "\n")
        except OSError:
            return None


def merge_base(project, ref, head="HEAD"):
    if git(project.root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False) is None:
        raise UsageError(f"base {ref}: no such commit (fetch it, or pass --base)")
    mb = git(project.root, "merge-base", head, ref, check=False)
    if not mb:
        raise UsageError(f"base {ref}: no merge base with {head}")
    return mb.strip()


# the C escapes of a path git quotes (one with a quote, a backslash or a control character)
GIT_ESCAPES = {"a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


def diff_path(field):
    """The path of a ---/+++ line of a diff as git writes it: after a path with a blank git puts a tab, and a path with
    a quote, a backslash or a control character it writes in quotes with C escapes (octal for bytes)."""
    field = field[:-1] if field.endswith("\t") else field
    if not (len(field) > 1 and field.startswith('"') and field.endswith('"')):
        return field
    out, raw, i = bytearray(), field[1:-1], 0
    while i < len(raw):
        if raw[i] == "\\" and re.fullmatch(r"[0-7]{3}", raw[i + 1:i + 4]):
            out.append(int(raw[i + 1:i + 4], 8))
            i += 4
        elif raw[i] == "\\" and i + 1 < len(raw):
            out += GIT_ESCAPES.get(raw[i + 1], raw[i + 1]).encode("utf-8")
            i += 2
        else:
            out += raw[i].encode("utf-8")
            i += 1
    return out.decode("utf-8", "replace")


def changed_lines(project, base, head=None):
    """{build-relative path: (added lines, [(deleted old line, its place in the new file)], old path or None)}.
    Deleted lines are listed for deletion clusters not paired with added lines: a replaced line is an added line already."""
    p = project
    roots = [p.repo_path(JAVA_ROOT.rstrip("/")), p.repo_path(RESOURCES_ROOT.rstrip("/"))]
    rng = [base, head] if head else [base]
    status = git(p.root, "diff", "-M", "-z", "--name-status", "--no-ext-diff", *rng, "--", *roots) or ""
    parts, olds, result = status.split("\0"), {}, {}
    i = 0
    while i < len(parts) - 1:
        code = parts[i]
        if code.startswith(("R", "C")):
            olds[parts[i + 2]] = parts[i + 1]
            i += 3
        else:
            i += 2
    diff = git(p.root, "diff", "-M", "-U0", "--inter-hunk-context=0", "--no-color", "--no-ext-diff",
               "--src-prefix=a/", "--dst-prefix=b/", *rng, "--", *roots) or ""
    current = None
    in_hunk = False
    old_rem = new_rem = old_line = new_line = hunk_count = 0
    del_cluster, saw_plus = [], False

    def flush_deletions():
        nonlocal del_cluster, saw_plus
        if del_cluster and not saw_plus and current is not None:
            at = max(new_line if hunk_count == 0 else new_line - 1, 1)
            result[current][1].extend((old, at) for old in del_cluster)
        del_cluster, saw_plus = [], False

    for line in diff.splitlines():
        if in_hunk:
            if line.startswith("\\"):
                continue
            if line.startswith("+") and new_rem > 0:
                result[current][0].add(new_line)
                new_line += 1
                new_rem -= 1
                saw_plus = True
            elif line.startswith("-") and old_rem > 0:
                if saw_plus:
                    del_cluster, saw_plus = [], False
                del_cluster.append(old_line)
                old_line += 1
                old_rem -= 1
            elif (line.startswith(" ") or line == "") and old_rem > 0 and new_rem > 0:
                flush_deletions()
                old_line += 1
                new_line += 1
                old_rem -= 1
                new_rem -= 1
            else:
                flush_deletions()
                in_hunk = False
            if in_hunk:
                if old_rem == 0 and new_rem == 0:
                    flush_deletions()
                    in_hunk = False
                continue
        if line.startswith("+++ "):
            path = diff_path(line[4:])
            current = path[2:] if path.startswith("b/") else None
            if current is not None:
                result.setdefault(current, (set(), [], olds.get(current)))
        elif line.startswith("@@") and current is not None:
            m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if m:
                old_line = int(m.group(1))
                old_rem = int(m.group(2)) if m.group(2) is not None else 1
                new_line = int(m.group(3))
                hunk_count = new_rem = int(m.group(4)) if m.group(4) is not None else 1
                del_cluster, saw_plus = [], False
                in_hunk = old_rem > 0 or new_rem > 0
    flush_deletions()
    if not head:
        untracked = git(p.root, "ls-files", "-z", "--others", "--exclude-standard", "--", *roots) or ""
        for path in untracked.split("\0"):
            if path:
                text = Tree(p).read(p.rel(path)) or ""
                result[path] = (set(range(1, text.count("\n") + 2)), [], None)
    return {p.rel(path): v for path, v in result.items() if (not p.module or path.startswith(p.module + "/"))
            and scanned(p.rel(path))}


# ------------------------------------------------------------------------------------------------ Java model

def line_starts(text):
    return [0] + [m.end() for m in re.finditer("\n", text)]


def mask_java(raw):
    """Comments and literals become spaces (offsets and newlines kept); the string literals are returned apart."""
    out, literals, i, n = list(raw), [], 0, len(raw)

    def blank(a, b):
        for k in range(a, b):
            if raw[k] != "\n":
                out[k] = " "
    while i < n:
        c = raw[i]
        if raw.startswith("//", i):
            j = raw.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif raw.startswith("/*", i):
            j = raw.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif raw.startswith('"""', i):
            j = i + 3
            while j < n and not raw.startswith('"""', j):
                j += 2 if raw[j] == "\\" else 1
            end = min(n, j + 3)
            literals.append((i + 3, min(j, n)))
            blank(i, end)
            i = end
        elif c in "\"'":
            j = i + 1
            while j < n and raw[j] != c and raw[j] != "\n":
                j += 2 if raw[j] == "\\" else 1
            end = min(n, j + 1)
            if c == '"':
                literals.append((i + 1, min(j, n)))
            blank(i, end)
            i = end
        else:
            i += 1
    return "".join(out), literals


TYPE_RE = re.compile(r"(?<![\w$.])(@\s*interface|class|interface|enum|record)\s+([A-Za-z_$][\w$]*)")
METHOD_RE = re.compile(r"([A-Za-z_$][\w$]*)\s*\((?:[^()]|\([^()]*\))*\)\s*(?:throws\s+[\w$.,\s<>?]+)?$")
NOT_METHODS = frozenset({"if", "for", "while", "switch", "catch", "synchronized", "try", "do", "else", "return",
                         "new", "throw", "case", "default", "yield", "assert"})


def without_parens(text):
    prev = None
    while prev != text:
        prev, text = text, re.sub(r"\([^()]*\)", "()", text)
    return text


PARAMETER_ANNOTATION = re.compile(r"@[\w$.]+(?:\s*\((?:[^()]|\([^()]*\))*\))?")
METHOD_PARAMETER = re.compile(r"\s*([\w$.]+)\s*((?:\[\s*\]\s*)*)(\.\.\.)?\s*[\w$]+\s*((?:\[\s*\]\s*)*)")


def without_type_arguments(text):
    prev = None
    while prev != text:
        prev, text = text, re.sub(r"<[^<>]*>", "", text)
    return text


def split_type(text):
    """(base_type, suffix) of a parameter type with blanks dropped: 'java.sql.Date []...' -> ('java.sql.Date', '[]...')."""
    t = "".join(text.split())
    varargs = t.endswith("...")
    t = t[:-3] if varargs else t
    dims = ""
    while t.endswith("[]"):
        t, dims = t[:-2], dims + "[]"
    return t, dims + ("..." if varargs else "")


def simple_type(text):
    """A parameter type as a signature names it: the simple name, with its array brackets and varargs."""
    base, suffix = split_type(text)
    return base.rsplit(".", 1)[-1] + suffix


def resolved_type(text, imports=None):
    """A parameter type keeping explicit qualifiers and resolving explicit single-type imports of the file."""
    base, suffix = split_type(text)
    if imports:
        head, dot, tail = base.partition(".")
        if head in imports:
            base = imports[head] + (dot + tail if dot else "")
    return base + suffix


def method_signatures(name, rest, imports=None):
    """(short, qualified) signatures of a method header whose parameter list starts rest: short uses simple parameter
    type names, qualified preserves package/outer qualifiers and resolves explicit single-type imports."""
    m = re.match(r"\s*\(((?:[^()]|\([^()]*\))*)\)", rest)
    params = without_type_arguments(PARAMETER_ANNOTATION.sub(" ", m.group(1) if m else ""))
    short_types, qual_types = [], []
    for p in params.split(","):
        pm = METHOD_PARAMETER.fullmatch(re.sub(r"\bfinal\b", " ", p))
        raw = pm.group(1) + pm.group(2) + pm.group(4) + (pm.group(3) or "") if pm else p.strip()
        if raw:
            short_types.append(simple_type(raw))
            qual_types.append(resolved_type(raw, imports))
    return f"{name}({','.join(short_types)})", f"{name}({','.join(qual_types)})"


def signature(name, rest):
    """name(T1,T2) of a method header whose parameter list starts rest: the simple names of the parameter types."""
    return method_signatures(name, rest)[0]


def parse_waiver_signature(at):
    """(short_sig, qualified_sig, [(simple, raw_type), ...]) of a signature in a waiver line."""
    name, _, rest = at.partition("(")
    name = name.strip()
    items = [t for t in without_type_arguments(rest.rstrip(")")).split(",") if t.strip()]
    params = [(simple_type(t), resolved_type(t)) for t in items]
    return f"{name}({','.join(s for s, _ in params)})", f"{name}({','.join(q for _, q in params)})", params


def waiver_signature(at):
    """The signature a waiver names, written as the map writes it: parse( char [] ) is parse(char[])."""
    return parse_waiver_signature(at)[0]


def signature_params(sig):
    """The comma-separated parameter types inside name(T1,T2)."""
    _, _, rest = sig.partition("(")
    inner = rest.rstrip(")")
    return [t for t in inner.split(",") if t]


JAVA_PRIMITIVES = frozenset({"boolean", "byte", "short", "int", "long", "char", "float", "double"})


class JavaFile:
    """Types, methods and type-level statements of one Java source, by brace structure (no type resolution)."""

    def __init__(self, raw):
        self.raw = raw
        self.masked, self.literals = mask_java(raw)
        self.starts = line_starts(raw)
        self.lines = raw.split("\n")
        self.masked_lines = self.masked.split("\n")
        pkg = re.search(r"(?m)^\s*package\s+([\w.]+)\s*;", self.masked)
        self.package = pkg.group(1) if pkg else ""
        self.imports = {}
        for im in re.finditer(r"(?m)^\s*import\s+(?!static\b)([\w.]+)\.([A-Za-z_$][\w$]*)\s*;", self.masked):
            self.imports[im.group(2)] = f"{im.group(1)}.{im.group(2)}"
        self.wildcard_imports = tuple(dict.fromkeys(
            im.group(1) for im in re.finditer(r"(?m)^\s*import\s+(?!static\b)([\w.]+)\.\*\s*;", self.masked)))
        self.types, self.methods, self.statements = [], [], []
        self._chains = None
        self._parse()

    def line(self, offset):
        return bisect.bisect_right(self.starts, offset)

    def _first_code(self, a, b):
        m = re.search(r"\S", self.masked[a:b])
        return a + m.start() if m else b

    def _classify(self, header, parent, start):
        hstart = self._first_code(start, start + len(header))
        m = TYPE_RE.search(header)
        if m and not re.search(r"\bnew\s", header[:m.start()]):
            keyword = "interface" if m.group(1).startswith("@") else m.group(1)
            return {"kind": "type", "keyword": keyword, "name": m.group(2), "hstart": hstart,
                    "header": header, "outer": parent, "annotation_type": m.group(1).startswith("@")}
        if parent is None or parent["kind"] != "type":
            return {"kind": "block"}
        flat = without_parens(header).strip()
        if "->" in flat:
            return {"kind": "method", "name": "<lambda>", "hstart": hstart, "type": parent}
        if "=" in flat:
            return {"kind": "block"}
        h = header.strip()
        mm = METHOD_RE.search(h)
        if mm and mm.group(1) not in NOT_METHODS and not re.search(r"\bnew\s+[\w$.<>?,\s]*$", h[:mm.start(1)]):
            short_sig, qual_sig = method_signatures(mm.group(1), h[mm.end(1):], self.imports)
            return {"kind": "method", "name": mm.group(1), "hstart": hstart, "type": parent, "header": header,
                    "signature": short_sig, "qualified_signature": qual_sig,
                    "package": self.package, "wildcard_packages": self.wildcard_imports}
        words = re.sub(r"@[\w$.]+(?:\s*\(\))?", " ", flat).split()
        if parent.get("keyword") == "record" and words and words[-1] == parent["name"]:
            return {"kind": "method", "name": "<init>", "hstart": hstart, "type": parent, "header": header}
        if words in ([], ["static"]):
            return {"kind": "method", "name": "<clinit>" if words else "<init>", "hstart": hstart, "type": parent,
                    "header": header}
        return {"kind": "block"}

    def _parse(self):
        stack, boundary, paren = [], 0, 0
        for i, ch in enumerate(self.masked):
            if ch == "(":
                paren += 1
            elif ch == ")":
                paren = max(0, paren - 1)
            elif ch == "{":
                parent = stack[-1] if stack else None
                if paren > 0 or (parent is not None and parent["kind"] != "type"):
                    node = {"kind": "block"}
                else:
                    node = self._classify(self.masked[boundary:i], parent, boundary)
                node["open"] = i
                stack.append(node)
                if paren == 0:
                    boundary = i + 1
            elif ch == "}":
                if stack:
                    node = stack.pop()
                    node["close"] = i
                    if node["kind"] == "type":
                        self.types.append(node)
                    elif node["kind"] == "method":
                        self.methods.append(node)
                if paren == 0:
                    boundary = i + 1
            elif ch == ";" and paren == 0:
                parent = stack[-1] if stack else None
                if parent is not None and parent["kind"] == "type":
                    self.statements.append({"start": self._first_code(boundary, i), "end": i, "type": parent})
                boundary = i + 1
        for node in self.types + self.methods:
            node["hline"] = self.line(node["hstart"])
            node["oline"] = self.line(node["open"])
            node["cline"] = self.line(node["close"])
        for node in self.types:
            chain, outer = [node["name"]], node["outer"]
            while outer is not None:
                chain.insert(0, outer["name"])
                outer = outer["outer"]
            node["binary"] = (self.package + "." if self.package else "") + "$".join(chain)
            node["simple"] = node["name"]
        for st in self.statements:
            st["line"] = self.line(st["start"])
        self.types.sort(key=lambda t: t["open"])
        self.methods.sort(key=lambda m: m["open"])

    def method_at(self, line):
        """The innermost method whose header or body holds the line."""
        found = None
        for m in self.methods:
            if m["hline"] <= line <= m["cline"]:
                if found is None or m["hline"] >= found["hline"]:
                    found = m
        return found

    def type_at(self, line):
        found = None
        for t in self.types:
            if t["hline"] <= line <= t["cline"]:
                if found is None or t["hline"] >= found["hline"]:
                    found = t
        return found

    def is_import(self, line):
        return re.match(r"\s*(?:import|package)\s", self.masked_lines[line - 1]) is not None

    def in_comment(self, offset):
        """A project's trigger may match a string literal (SQL), never a comment."""
        return self.masked[offset] != self.raw[offset] and not any(a <= offset < b for a, b in self.literals)

    def field_types(self, type_node):
        """{field name: declared simple type} of a type's own fields (and a record's components)."""
        fields = {}
        for st in self.statements:
            if st["type"] is type_node:
                text = without_parens(self.masked[st["start"]:st["end"]])
                m = re.search(r"([\w$.]+)\s*(?:<[^=;]*>)?\s+([a-z_$][\w$]*)\s*(?:=|$)", text.strip())
                if m and "(" not in text.split("=")[0]:
                    fields[m.group(2)] = m.group(1).split(".")[-1]
        if type_node.get("keyword") == "record":
            for ctype, name, _ in self.record_components(type_node):
                fields[name] = ctype.split(".")[-1]
        return fields

    def record_components(self, type_node):
        """[(type, name, line)] of a record header."""
        header_start = type_node["hstart"]
        text = self.masked[header_start:type_node["open"]]
        m = re.search(r"\brecord\s+[\w$]+\s*(?:<[^>]*>)?\s*\(", text)
        if not m:
            return []
        start = header_start + m.end()
        depth, end = 1, start
        while end < len(self.masked) and depth:
            depth += {"(": 1, ")": -1}.get(self.masked[end], 0)
            end += 1
        comps, pos, depth, angle = [], start, 0, 0
        for k in range(start, end):
            ch = self.masked[k]
            depth += {"(": 1, ")": -1}.get(ch, 0)
            angle += {"<": 1, ">": -1}.get(ch, 0)
            if (ch == "," and depth == 0 and angle == 0) or k == end - 1:
                part = re.sub(r"@[\w$.]+(?:\s*\([^)]*\))?", " ", self.masked[pos:k]).strip()
                mm = re.match(r"(.+?)\s+([\w$]+)$", part)
                if mm:
                    comps.append((mm.group(1).strip(), mm.group(2), self.line(pos + len(self.masked[pos:k]) -
                                                                              len(self.masked[pos:k].lstrip()))))
                pos = k + 1
        return comps

    def sql_texts(self):
        """[(sql text, raw offset of each character)] of string literals joined by +."""
        groups, current = [], None
        for a, b in self.literals:
            if current is not None and re.fullmatch(r"\s*\+\s*", self.masked[current[2]:a - 1]):
                current[0].append(self.raw[a:b])
                current[1].extend(range(a, b))
                current[2] = b + 1
            else:
                current = [[self.raw[a:b]], list(range(a, b)), b + 1]
                groups.append(current)
        return [("".join(parts), offsets) for parts, offsets, _ in groups]

    def concatenation(self, offset):
        """(text, where, pos_to_raw) of the + chain around the string literal at offset: its literals and the String
        constants of this file it names, joined as Java joins them; another operand (a call, a variable) is {its code}.
        where maps the raw offset of each character of the chain's literals/constants to the text; pos_to_raw maps each
        character position in the joined text back to its raw offset in this file."""
        spans, shape, _ = self._chain_model()
        start = end = offset
        while start > 0 and shape[start - 1] == '"':
            start -= 1
        while end < len(shape) and shape[end] == '"':
            end += 1
        if (start, end) not in spans:
            return "", {}, {}
        return self._joined(*self._expression(start, end), frozenset())

    def _chain_model(self):
        """The string literals ({(start, end) with the quotes: (start, end) of the text}), the masked source with every
        literal as quote marks, and {NAME: (start, end) of its initializer} of the upper-case names; built once."""
        if self._chains is None:
            spans = {}
            for a, b in self.literals:
                quotes = 3 if self.raw[max(a - 3, 0):a] == '"""' else 1
                spans[(a - quotes, b + quotes)] = (a, b)
            shape = list(self.masked)
            for a, b in spans:
                shape[a:b] = '"' * (b - a)
            constants = {}
            for m in re.finditer(r"\b([A-Z][A-Z0-9_]*)\s*=(?!=)", self.masked):
                end = self.masked.find(";", m.end())
                if end >= 0:
                    constants.setdefault(m.group(1), (m.end(), end))
            self._chains = (spans, "".join(shape), constants)
        return self._chains

    def _expression(self, start, end):
        """The expression around [start, end): up to =, a comma, a bracket, a semicolon, a brace, ?, : or -> outside
        brackets."""
        depth, k = 0, start - 1
        while k >= 0:
            c = self.masked[k]
            if c in ")]":
                depth += 1
            elif c in "([":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and (c in "=,;{}?:" or (c == ">" and self.masked[k - 1:k] == "-")):
                break
            k -= 1
        first, depth, k = k + 1, 0, end
        while k < len(self.masked):
            c = self.masked[k]
            if c in "([":
                depth += 1
            elif c in ")]":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and c in "=,;{}?:":
                break
            k += 1
        return first, k

    def _operands(self, start, end):
        """The ranges of the + operands of [start, end) - a literal with its quotes, a name, a call - without a leading
        else, return, yield or throw."""
        shape = self._chain_model()[1]
        cuts, depth = [start - 1], 0
        for k in range(start, end):
            c = shape[k]
            if c in "([":
                depth += 1
            elif c in ")]":
                depth -= 1
            elif c == "+" and depth == 0 and shape[k - 1:k] != "+" and shape[k + 1:k + 2] not in "+=":
                cuts.append(k)
        cuts.append(end)
        operands = []
        for a, b in zip(cuts, cuts[1:]):
            text = shape[a + 1:b]
            lead = re.match(r"\s*(?:(?:else|return|yield|throw)\b\s*)*", text).end()
            if text[lead:].strip():
                operands.append((a + 1 + lead, a + 1 + len(text.rstrip())))
        return operands

    def _joined(self, start, end, seen):
        spans, _, constants = self._chain_model()
        text, where, pos_to_raw, size = [], {}, {}, 0
        for a, b in self._operands(start, end):
            name = self.masked[a:b]
            if (a, b) in spans:
                first, last = spans[(a, b)]
                for k in range(first, last):
                    pos = size + k - first
                    where[k] = pos
                    pos_to_raw[pos] = k
                piece = self.raw[first:last]
            elif name in constants and name not in seen:
                piece, inner_where, inner_pos = self._joined(*constants[name], seen | {name})
                for raw_k, pos in inner_where.items():
                    where.setdefault(raw_k, size + pos)
                for pos, raw_k in inner_pos.items():
                    pos_to_raw[size + pos] = raw_k
            else:
                piece = "{" + re.sub(r"\s+", " ", name) + "}"
            text.append(piece)
            size += len(piece)
        return "".join(text), where, pos_to_raw


# ------------------------------------------------------------------------------------------------ triggers

def mask_sql(text):
    out = list(text)
    for m in re.finditer(r"--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'", text, re.S):
        for k in range(m.start(), m.end()):
            if out[k] != "\n":
                out[k] = " "
    return "".join(out)


QUALIFIER = r"(?:[A-Za-z_$][\w$]*\s*\.\s*)*"  # a package or an outer type before a simple name


def annotation(names):
    """An annotation by its simple names, imported or written with its package: @Tx and @org.example.Tx."""
    return rf"@\s*{QUALIFIER}(?:{names})\b"


def plain(text):
    """The label of a match: one line, without package qualifiers (@org.example.Tx -> @Tx)."""
    text = re.sub(r"\s+", " ", text).strip()
    return re.sub(r"(?<![\w$.])(?:[a-z_$][\w$]*\s?\.\s?)+(?=[A-Z])", "", text)


LIMITED_TYPE = (r"(?:NUMERIC|DECIMAL|NUMBER)\s*\(\s*\d+\s*(?:,\s*\d+\s*)?\)|"
                r"(?:N?VARCHAR2?|CHARACTER\s+VARYING|N?CHAR)\s*\(\s*\d+\s*\)")
SQL_RULES = (
    ("risk-storage", re.compile(LIMITED_TYPE, re.I), None),
    ("risk-order", re.compile(r"\bORDER\s+BY\b|\bLIMIT\s+1\b|\bFETCH\s+FIRST\b", re.I), None),
    ("risk-race", re.compile(r"\bSET\s+(\w+)\s*=\s*\1\s*[-+]|\bFOR\s+UPDATE\b|\bversion\s*=\s*[?:]", re.I), None),
    ("risk-replay", re.compile(r"\bUNIQUE\b|\bidempoten\w*", re.I), None),
    ("risk-infra-errors", re.compile(r"\bUNIQUE\b|\bCHECK\s*\(|\bFOREIGN\s+KEY\b|\bREFERENCES\b|\bFOR\s+UPDATE\b",
                                     re.I), None),
)
CODE_RULES = (
    ("risk-storage", re.compile(annotation("Column") + r"\s*\((?:[^()]|\([^()]*\))*\b(?:length|precision)\s*=")),
    # new BigDecimal("0.10"): the mask blanks a literal, and a blank first argument is a constant of the code
    ("risk-input-cost", re.compile(rf"\bnew\s+{QUALIFIER}BigDecimal\s*\((?!\s*[),])|\bBigInteger\b|"
                                   r"\b(?:Instant|LocalDate|LocalDateTime|OffsetDateTime|ZonedDateTime|LocalTime|"
                                   r"YearMonth|Duration|Period)\.parse\s*\(|"
                                   r"\bPattern\.compile\s*\(")),
    ("risk-order", re.compile(r"\.findFirst\s*\(\s*\)|\.sorted\s*\(|\bComparator\b|\bPageable\b|"
                              r"\bCollections\.(?:min|max)\s*\(|"
                              r"\.(?:min|max)\s*\(\s*(?:Comparator\b|[\w$.]+::|\([^()]*\)\s*->|[a-z][\w$]*\s*->)")),
    ("risk-race", re.compile(annotation("Version") + r"|\bversion\w*\s*\(\s*\)\s*[!=]=|"
                                                  r"[!=]=\s*[\w$.]*version\w*\s*\(\s*\)")),
    # a field, a parameter or a call with the key; the name of a type or a constructor (IdempotentResponse) is not one
    ("risk-replay", re.compile(r"\b(?![A-Z])\w*[Ii]dempoten\w*|" + annotation("RabbitListener|KafkaListener"))),
    ("risk-infra-errors", re.compile(annotation("ExceptionHandler|RestControllerAdvice|ControllerAdvice") + r"|"
                                     r"\b(?:RestClient|WebClient|RestTemplate|HttpClient)\b")),
    ("risk-time", re.compile(r"\b(?:Instant|LocalDate|LocalDateTime|OffsetDateTime|ZonedDateTime|LocalTime|Year|"
                             r"YearMonth)\.now\s*\(|\bClock\b|\bZoneId\b|\bDuration\b|\bPeriod\b|"
                             r"\bSystem\.currentTimeMillis\s*\(")),
    ("risk-money", re.compile(r"\bBigDecimal\b|\bRoundingMode\b|\.setScale\s*\(")),
    ("risk-state", re.compile(r"\benum\s+\w*(?:Status|State)\b|\b(?:set|with)(?:Status|State)\s*\(|"
                              r"\b(?!Http)(?!Response)[A-Z]\w*(?:Status|State)\.[A-Z][A-Z0-9_]*\b")),
)
PROPS_RULES = (
    ("risk-infra-errors", re.compile(r"^\s*spring\.datasource\.|^\s*datasource\s*:")),
)
REPO_TYPE = re.compile(r"(?:Repository|Repo|Dao|DAO|JdbcTemplate|JdbcOperations|JdbcClient|EntityManager|Store)$")
WRITE_CALL = re.compile(r"\b(?:this\.)?([a-z_$][\w$]*)\s*\.\s*(save|saveAll|saveAndFlush|insert\w*|update\w*|delete\w*|"
                        r"persist|merge|batchUpdate|upsert\w*|store\w*)\s*\(")
READ_CALL = re.compile(r"\b(?:this\.)?([a-z_$][\w$]*)\s*\.\s*(find\w*|get\w*|load\w*|read\w*|select\w*|fetch\w*|lock\w*|"
                       r"query\w*|exists\w*)\s*\(")
ANY_CALL = re.compile(r"\b(?:this\.)?([a-z_$][\w$]*)\s*\.\s*([a-z][\w$]*)\s*\(")
LIST_QUERY = re.compile(r"\.\s*(?:query|queryForList|queryForStream)\s*\(|\.\s*list\s*\(\s*\)|\.\s*findAll\s*\(\s*\)")
BOUNDED_SQL = re.compile(r"\bLIMIT\b|\bFETCH\s+(?:FIRST|NEXT)\b|\bOFFSET\b|\bCOUNT\s*\(", re.I)
MAPPING = ("GetMapping", "PostMapping", "PutMapping", "PatchMapping", "DeleteMapping", "RequestMapping")
CONTROLLER = ("RestController", "Controller")
UPDATE_HEAD = r"\bUPDATE\s+(?:ONLY\s+)?([\w.\"]+)(?:\s+(?:AS\s+)?(?!SET\b)\"?\w+\"?)?\s+SET\b"
UPDATE_HEAD_RE = re.compile(UPDATE_HEAD, re.I)
# SQL in a Java string: a keyword in upper case, or a statement in any case - a lower-case word alone (from, values,
# where) is as likely a word of a message
SQL_LIKE = re.compile(r"\b(?:SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|MERGE|FROM|WHERE|ORDER\s+BY|JOIN|VALUES|"
                      r"LIMIT|RETURNING)\b|(?i:\b(?:select\s+[\w*]|insert\s+into|delete\s+from|order\s+by|"
                      r"merge\s+into|(?:create|alter)\s+table)\b|" + UPDATE_HEAD
                      + r"\s+(?:\"?\w+\"?\s*\.\s*)?\"?\w+\"?\s*=)")
# a parameter of a query: JDBC ? or a named :name (::type is a cast); a statement without one writes no input
PARAMETER = re.compile(r"\?|(?<![:\w]):[A-Za-z_]\w*")


class Trigger(dict):
    pass


def trigger(cls, rel, line, label, kind, method=None):
    t = Trigger(**{"class": cls, "path": rel, "line": line, "trigger": label, "kind": kind})
    if method is not None:
        t["method"] = method["name"]
        if method.get("signature"):
            t["signature"] = method["signature"]
        if method.get("qualified_signature"):
            t["qualified_signature"] = method["qualified_signature"]
            qparams = signature_params(method["qualified_signature"])
            if any("." not in split_type(p)[0] and split_type(p)[0] not in JAVA_PRIMITIVES for p in qparams):
                if method.get("package"):
                    t["package"] = method["package"]
                if method.get("wildcard_packages"):
                    t["wildcard_packages"] = list(method["wildcard_packages"])
        t["range"] = [method["oline"], method["cline"]]
        t["decl"] = [method["hline"], method["cline"]]
    return t


def code_kind(jf, line):
    """The kind of a trigger in Java code at the line, with its method."""
    m = jf.method_at(line)
    if m is None:
        return DECL, None
    if line < m["oline"] or (line == m["oline"] and m["oline"] != m["cline"] and
                             not jf.masked_lines[line - 1][jf.masked_lines[line - 1].find("{") + 1:].strip()):
        return METHOD, m
    return JAVA, m


def schema_columns(texts):
    """{table: {column: type}} of the columns with a precision or a length, from CREATE TABLE and ALTER TABLE."""
    tables = {}
    for text in texts:
        sql = mask_sql(text)
        for m in re.finditer(r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"]+)\s*\(", sql, re.I):
            depth, k = 1, m.end()
            while k < len(sql) and depth:
                depth += {"(": 1, ")": -1}.get(sql[k], 0)
                k += 1
            body = sql[m.end():k - 1]
            table = m.group(1).strip('"').split(".")[-1].lower()
            for col in re.finditer(r"(?:^|,)\s*\"?(\w+)\"?\s+(" + LIMITED_TYPE + ")", body, re.I | re.M):
                tables.setdefault(table, {})[col.group(1).lower()] = re.sub(r"\s+", "", col.group(2)).upper()
        for m in re.finditer(r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?([\w.\"]+)\s+ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+"
                             r"EXISTS\s+)?\"?(\w+)\"?\s+(" + LIMITED_TYPE + ")", sql, re.I):
            table = m.group(1).strip('"').split(".")[-1].lower()
            tables.setdefault(table, {})[m.group(2).lower()] = re.sub(r"\s+", "", m.group(3)).upper()
    return tables


# ------------------------------------------------------------------------------------------------ risk-order keys

MONOTONIC = re.compile(r"\bGENERATED\s+(?:ALWAYS|BY\s+DEFAULT)(?:\s+ON\s+NULL)?\s+AS\s+IDENTITY\b|\bIDENTITY\b|"
                       r"\bAUTO_?INCREMENT\b|\b(?:SMALL|BIG)?SERIAL[248]?\b|\bNEXTVAL\b|\bNEXT\s+VALUE\s+FOR\b", re.I)
TABLE_CONSTRAINT = re.compile(r"\s*(?:CONSTRAINT|PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK|EXCLUDE)\b", re.I)
ORDER_BY = re.compile(r"\bORDER\s+BY\b", re.I)
SORT_END = re.compile(r"\b(?:LIMIT|OFFSET|FETCH|FOR|WINDOW|UNION|INTERSECT|EXCEPT|RETURNING)\b", re.I)
SQL_WORDS = frozenset("where join on left right inner outer full cross natural straight_join order group having limit "
                      "offset fetch for union intersect except using set values window returning select lateral with".split())
_NO_SQL_WORD = "(?!(?:" + "|".join(sorted(SQL_WORDS)) + r")\b)"
TABLE_REF = re.compile(
    r"\b(?:FROM|JOIN|UPDATE|INTO)\s+(?:ONLY\s+)?(?!LATERAL\b)([\w.\"]+)(?!\s*\()"
    r"(?:\s+(?:AS\s+\"?(\w+)\"?|" + _NO_SQL_WORD + r"\"?(\w+)\"?))?",
    re.I,
)
DERIVED_REF = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:LATERAL\s+)?\([^()]*\)(?:\s+WITH\s+ORDINALITY)?"
    r"(?:\s+(?:AS\s+\"?(\w+)\"?|" + _NO_SQL_WORD + r"\"?(\w+)\"?))?",
    re.I,
)
FUNC_REF = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:LATERAL\s+)?[\w.\"]+\s*\([^()]*\)(?:\s+WITH\s+ORDINALITY)?"
    r"(?:\s+(?:AS\s+\"?(\w+)\"?|" + _NO_SQL_WORD + r"\"?(\w+)\"?))?",
    re.I,
)
SUBQUERY_BEFORE = frozenset("in exists any some all from join lateral as with union intersect except select where "
                            "having on when then else case and or not distinct values returning".split())
COLUMN_REF = re.compile(r"(?:\"?(\w+)\"?\s*\.\s*)?\"?(\w+)\"?")
SET_OP = re.compile(r"\b(?:UNION|INTERSECT|EXCEPT)(?:\s+(?:ALL|DISTINCT))?\b", re.I)
PROJ_END = re.compile(r"\b(?:FROM|WHERE|GROUP|HAVING|WINDOW|ORDER|LIMIT|OFFSET|FETCH|FOR)\b", re.I)
UPDATE_END = re.compile(r"\b(?:WHERE|FROM|RETURNING)\b", re.I)
ALIAS_STOP_WORDS = SQL_WORDS | frozenset("end null true false asc desc and or not is in then else when case".split())
EXPR_PREFIX_WORDS = frozenset("distinct all not and or is in like ilike similar to between case when then else as "
                              "from over filter nulls escape at time zone".split())


def table_of(name):
    return name.replace('"', "").split(".")[-1].lower()


def list_items(text, start=0):
    """The comma-separated items from start up to the bracket that closes their list, or up to the end of text."""
    items, depth, begin = [], 0, start
    for k in range(start, len(text) + 1):
        c = text[k] if k < len(text) else ")"
        depth += {"(": 1, ")": -1}.get(c, 0)
        if depth < 0 or (c == "," and depth == 0):
            items.append(text[begin:k])
            begin = k + 1
        if depth < 0:
            break
    return items


def list_item_spans(text, start=0):
    """([(start, end), ...], close_pos) of comma-separated items from start up to the closing ')' or end."""
    spans, depth, begin, k = [], 0, start, start
    while k < len(text):
        c = text[k]
        if c == "(":
            depth += 1
        elif c == ")":
            if depth == 0:
                spans.append((begin, k))
                return spans, k
            depth -= 1
        elif c == "," and depth == 0:
            spans.append((begin, k))
            begin = k + 1
        k += 1
    spans.append((begin, len(text)))
    return spans, len(text)


def blank_parens(sql):
    """Same-length text with characters inside (...) replaced by spaces (newlines and outer parens kept)."""
    out, depth = list(sql), 0
    for i, c in enumerate(sql):
        if c == "(":
            if depth > 0:
                out[i] = " "
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
            if depth > 0:
                out[i] = " "
        elif depth > 0 and c != "\n":
            out[i] = " "
    return "".join(out)


def _is_query_parens(sql, open_pos, close_pos):
    inner = sql[open_pos + 1:close_pos]
    inner_top = blank_parens(inner)
    if re.match(r"\s*(?:SELECT|WITH|VALUES)\b", inner_top, re.I):
        return True
    if re.match(r"\s*\(", inner_top):
        before = re.search(r"([A-Za-z_]\w*)\s*$", sql[:open_pos])
        if before and before.group(1).lower() not in SUBQUERY_BEFORE:
            return False
        return bool(SET_OP.search(inner_top) or ORDER_BY.search(inner_top) or re.search(r"\bSELECT\b", inner, re.I))
    return False


def query_scope(sql, at):
    """(scope_start, slice, offset_in_slice, in_expr_parens) of the SQL query enclosing offset at, climbing out of
    non-query parentheses such as OVER (ORDER BY ...), WITHIN GROUP (...) and aggregate calls."""
    cur_left, cur_right, in_expr_parens = at, at, False
    while True:
        depth, open_pos, semi_start = 0, None, 0
        for k in range(cur_left - 1, -1, -1):
            c = sql[k]
            if c == ")":
                depth += 1
            elif c == "(":
                if depth == 0:
                    open_pos = k
                    break
                depth -= 1
            elif depth == 0 and c == ";":
                semi_start = k + 1
                break
        depth, close_pos, semi_end = 0, None, len(sql)
        for k in range(cur_right, len(sql)):
            c = sql[k]
            if c == "(":
                depth += 1
            elif c == ")":
                if depth == 0:
                    close_pos = k
                    break
                depth -= 1
            elif depth == 0 and c == ";":
                semi_end = k
                break
        if open_pos is None or close_pos is None:
            start = open_pos + 1 if open_pos is not None else semi_start
            end = close_pos if close_pos is not None else semi_end
            return start, sql[start:end], at - start, in_expr_parens
        if _is_query_parens(sql, open_pos, close_pos):
            return open_pos + 1, sql[open_pos + 1:close_pos], at - (open_pos + 1), in_expr_parens
        in_expr_parens = True
        cur_left, cur_right = open_pos, close_pos + 1


def schema_keys(texts):
    """{table: {column: monotonic}} of the columns of CREATE TABLE and ALTER TABLE: a monotonic column is IDENTITY,
    AUTO_INCREMENT, SERIAL or GENERATED ... AS IDENTITY, or takes its default from a sequence."""
    tables = {}
    for text in texts:
        sql = mask_sql(text)
        for m in re.finditer(r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"]+)\s*\(", sql, re.I):
            columns = tables.setdefault(table_of(m.group(1)), {})
            for item in list_items(sql, m.end()):
                name = re.match(r"\s*\"?(\w+)\"?", item)
                if name and not TABLE_CONSTRAINT.match(item):
                    columns[name.group(1).lower()] = bool(MONOTONIC.search(item, name.end()))
        for m in re.finditer(r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?([\w.\"]+)", sql, re.I):
            columns = tables.setdefault(table_of(m.group(1)), {})
            end = sql.find(";", m.end())
            for clause in list_items(sql[m.end():end if end >= 0 else len(sql)]):
                c = re.match(r"\s*(ADD|ALTER)\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
                             r"(?!(?:CONSTRAINT|PRIMARY|UNIQUE|FOREIGN|CHECK)\b)\"?(\w+)\"?", clause, re.I)
                if c is None:
                    continue
                dropped = re.search(r"\bDROP\s+(?:IDENTITY|DEFAULT)\b", clause, re.I)
                monotonic = bool(MONOTONIC.search(clause, c.end())) and not dropped
                if c.group(1).upper() == "ADD" or monotonic or dropped:
                    columns[c.group(2).lower()] = monotonic
    return tables


def order_by_before(sql, at):
    """The offset of the ORDER BY whose list LIMIT 1 or FETCH FIRST at the offset at ends: on its level of brackets."""
    depth = 0
    for k in range(at - 1, -1, -1):
        c = sql[k]
        if c == ")":
            depth += 1
        elif c == "(":
            if depth == 0:
                return None
            depth -= 1
        elif depth == 0 and c == ";":
            return None
        elif depth == 0 and ORDER_BY.match(sql, k):
            return k
    return None


def sort_items(sql, start):
    """The items of the ORDER BY list that starts at start, each with the offset after its last character: up to LIMIT,
    FETCH, a closing bracket or the end."""
    spans, depth, begin, k = [], 0, start, start
    while k < len(sql) and not (depth == 0 and (sql[k] in ");" or SORT_END.match(sql, k))):
        depth += {"(": 1, ")": -1}.get(sql[k], 0)
        if sql[k] == "," and depth == 0:
            spans.append((begin, k))
            begin = k + 1
        k += 1
    spans.append((begin, k))
    return [(sql[a:b].strip(), a + len(sql[a:b].rstrip())) for a, b in spans if sql[a:b].strip()]


def bare_key(item):
    item = re.sub(r"\s+NULLS\s+(?:FIRST|LAST)\s*$", "", item, flags=re.I)
    item = re.sub(r"\s+(?:ASC|DESC)\s*$", "", item, flags=re.I)
    item = re.sub(r"\s+COLLATE\s+\"?[\w.-]+\"?\s*$", "", item, flags=re.I)
    return re.sub(r"\s+", " ", item).strip()


def statement_tables(sql, cte_names=()):
    """({name or alias: physical table or None}, has_derived) of FROM, JOIN, UPDATE and INTO of a statement.
    An explicit table alias hides the physical table name in SQL; derived tables, table functions and CTEs map to None."""
    tables, has_derived = {}, False
    for m in TABLE_REF.finditer(sql):
        raw = m.group(1)
        table = table_of(raw)
        alias = m.group(2) or m.group(3)
        key = alias.lower() if alias and alias.lower() not in SQL_WORDS else table
        if "." not in raw and table in cte_names:
            tables[key] = None
            has_derived = True
        else:
            tables[key] = table
    for rule in (DERIVED_REF, FUNC_REF):
        for m in rule.finditer(sql):
            has_derived = True
            alias = m.group(1) or m.group(2)
            if alias and alias.lower() not in SQL_WORDS:
                tables[alias.lower()] = None
    return tables, has_derived


def projection_alias(item):
    """(expr, alias_lower or None) of one SELECT projection item."""
    text = item.strip()
    top = blank_parens(text)
    m = re.search(r"\s+AS\s+\"?([A-Za-z_]\w*)\"?\s*$", top, re.I)
    if m:
        return text[:m.start()].strip(), m.group(1).lower()
    m = re.search(r"\s+\"?([A-Za-z_]\w*)\"?\s*$", top)
    if not m:
        return text, None
    alias = m.group(1).lower()
    if alias in ALIAS_STOP_WORDS:
        return text, None
    prefix = top[:m.start()].rstrip()
    if not prefix or prefix[-1] in "+-*/%|&^<>=!~,.:":
        return text, None
    last_word = re.search(r"([A-Za-z_]\w*)$", prefix)
    if last_word and last_word.group(1).lower() in EXPR_PREFIX_WORDS:
        return text, None
    return text[:m.start()].strip(), alias


def extract_ctes(top):
    """(cte_names, body_start) from a leading WITH [RECURSIVE] ... clause at top level."""
    m = re.match(r"\s*WITH(?:\s+RECURSIVE)?\b", top, re.I)
    if not m:
        return frozenset(), 0
    names, pos = set(), m.end()
    while True:
        cm = re.match(
            r"\s*\"?([A-Za-z_]\w*)\"?(?:\s*\([^()]*\))?\s+AS\s+(?:(?:NOT\s+)?MATERIALIZED\s+)?\([^()]*\)",
            top[pos:],
            re.I,
        )
        if not cm:
            break
        names.add(cm.group(1).lower())
        pos += cm.end()
        comma = re.match(r"\s*,", top[pos:])
        if not comma:
            break
        pos += comma.end()
    return frozenset(names), pos


def _unwrap_parens(sql, start, end):
    while True:
        s = sql[start:end]
        a = start + len(s) - len(s.lstrip())
        b = end - (len(s) - len(s.rstrip()))
        if a < b and sql[a] == "(" and sql[b - 1] == ")":
            depth, closes_at_end = 0, True
            for k in range(a, b - 1):
                if sql[k] == "(":
                    depth += 1
                elif sql[k] == ")":
                    depth -= 1
                    if depth == 0:
                        closes_at_end = False
                        break
            if closes_at_end and depth == 1:
                start, end = a + 1, b - 1
                continue
        return start, end


def select_branches(scope_sql):
    """[{start, end, items, tables, has_derived}] of top-level SELECT branches of scope_sql (before any trailing
    top-level ORDER BY), unwrapping parenthesized set-op branches and keeping projection item spans."""
    top = blank_parens(scope_sql)
    cte_names, body_start = extract_ctes(top)
    ob = ORDER_BY.search(top, body_start)
    body_end = ob.start() if ob else len(scope_sql)
    cuts = ([body_start]
            + [body_start + pos for m in SET_OP.finditer(top[body_start:body_end]) for pos in (m.start(), m.end())]
            + [body_end])
    branches = []
    for i in range(0, len(cuts), 2):
        b_start, b_end = cuts[i], cuts[i + 1]
        u_start, u_end = _unwrap_parens(scope_sql, b_start, b_end)
        u_sql = scope_sql[u_start:u_end]
        u_top = blank_parens(u_sql)
        b_ctes, sub_start = extract_ctes(u_top)
        sm = re.search(r"\bSELECT\b", u_top[sub_start:], re.I)
        if sm is None:
            continue
        pos = sub_start + sm.end()
        dm = re.match(r"\s+(?:ALL\b|DISTINCT\b(?:\s+ON\s*\([^)]*\))?)", u_top[pos:], re.I)
        if dm:
            pos += dm.end()
        pm = PROJ_END.search(u_top, pos)
        proj_end = pm.start() if pm else len(u_sql)
        raw_spans, _ = list_item_spans(u_sql[pos:proj_end])
        items = []
        for a, b in raw_spans:
            raw_item = u_sql[pos + a:pos + b]
            if not raw_item.strip():
                continue
            lead = len(raw_item) - len(raw_item.lstrip())
            item_start = u_start + pos + a + lead
            item_end = u_start + pos + a + len(raw_item.rstrip())
            expr, alias = projection_alias(raw_item)
            is_star = re.fullmatch(r"(?:\"?\w+\"?\s*\.\s*)?\*", expr) is not None
            output = alias
            if output is None and not is_star:
                cm = COLUMN_REF.fullmatch(expr)
                if cm and not cm.group(2).isdigit():
                    output = cm.group(2).lower()
            items.append({"expr": expr, "alias": alias, "output": output, "star": is_star,
                          "span": (item_start, item_end)})
        tables, has_derived = statement_tables(u_top, cte_names | b_ctes)
        branches.append({"start": b_start, "end": b_end, "items": items, "tables": tables, "has_derived": has_derived})
    return branches, cte_names


def normalize_spans(pairs):
    """Deduplicates and merges overlapping [start, end] line intervals while keeping disjoint spans separate."""
    cleaned = sorted((a, b) for a, b in pairs if a <= b)
    merged = []
    for a, b in cleaned:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def lines_to_spans(lines):
    """Groups sorted line numbers into contiguous [start, end] intervals without bridging gaps."""
    spans = []
    for n in sorted(set(lines)):
        if spans and n == spans[-1][1] + 1:
            spans[-1][1] = n
        else:
            spans.append([n, n])
    return spans


def check_column_ref(key, ref, tables, has_derived, schema):
    column = ref.group(2).lower()
    if ref.group(1):
        target = tables.get(ref.group(1).lower())
        if target is None:
            return {"last_key": key, "monotonic": False,
                    "note": f"последний ключ сортировки {key}: источник столбца не установлен"}
        named = [target]
    else:
        if has_derived or any(t is None for t in tables.values()):
            return {"last_key": key, "monotonic": False,
                    "note": f"последний ключ сортировки {key}: источник столбца не установлен"}
        named = sorted(set(tables.values()))
    if not named or any(t not in schema for t in named):
        return {"last_key": key, "monotonic": False,
                "note": f"последний ключ сортировки {key}: источник столбца не установлен"}
    having = [t for t in named if column in schema[t]]
    if not having:
        return {"last_key": key, "monotonic": False, "note": f"последний ключ сортировки {key}: столбца нет в схеме"}
    other = [f"{t}.{column}" for t in having if not schema[t][column]]
    if other:
        return {"last_key": key, "monotonic": False,
                "note": f"последний ключ сортировки {key} ({', '.join(other)}) не монотонный"}
    return {"last_key": key, "monotonic": True}


def _check_projection_item(key, item, branch, schema):
    b_expr = item["expr"]
    b_ref = COLUMN_REF.fullmatch(b_expr)
    if b_ref is None or b_ref.group(2).isdigit():
        return {"last_key": key, "monotonic": False,
                "note": f"последний ключ сортировки {key} (алиас {b_expr}) не столбец схемы"}
    return check_column_ref(key, b_ref, branch["tables"], branch["has_derived"], schema)


def order_key(sql, at, label, schema):
    """({last_key, monotonic[, note]}, end, dep_spans) of the risk-order trigger at offset at of a statement's masked
    SQL: the last key of its ORDER BY, whether it is a monotonic column of a table of the statement, the offset after
    the last key (None without ORDER BY), and any SELECT projection item offset spans the key depends on."""
    begin = at if ORDER_BY.match(sql, at) else order_by_before(sql, at)
    if begin is None:
        return {"last_key": None, "monotonic": False, "note": f"{label} без ORDER BY"}, None, []
    items = sort_items(sql, ORDER_BY.match(sql, begin).end())
    key, end = (bare_key(items[-1][0]), items[-1][1]) if items else ("?", ORDER_BY.match(sql, begin).end())
    ref = COLUMN_REF.fullmatch(key)
    if ref is None:
        return {"last_key": key, "monotonic": False, "note": f"последний ключ сортировки {key} не столбец схемы"}, end, []
    scope_start, scope_sql, rel_begin, in_expr_parens = query_scope(sql, begin)
    branches, cte_names = select_branches(scope_sql)
    if in_expr_parens:
        branch = next((b for b in branches if b["start"] <= rel_begin <= b["end"]), None)
        if branch is not None:
            return check_column_ref(key, ref, branch["tables"], branch["has_derived"], schema), end, []
        tables, has_derived = statement_tables(blank_parens(scope_sql), cte_names)
        return check_column_ref(key, ref, tables, has_derived, schema), end, []
    column = ref.group(2).lower()
    if len(branches) > 1:
        if ref.group(1) is not None:
            return {"last_key": key, "monotonic": False,
                    "note": f"последний ключ сортировки {key}: источник столбца не установлен"}, end, []
        first_items = branches[0]["items"]
        matched = [idx for idx, it in enumerate(first_items) if it["output"] == column]
        if len(matched) > 1:
            dep_spans = [(scope_start + first_items[idx]["span"][0], scope_start + first_items[idx]["span"][1])
                         for idx in matched]
            return {"last_key": key, "monotonic": False,
                    "note": f"последний ключ сортировки {key}: неоднозначный алиас SELECT"}, end, dep_spans
        if len(matched) != 1:
            return {"last_key": key, "monotonic": False,
                    "note": f"последний ключ сортировки {key}: источник столбца не установлен"}, end, []
        idx = matched[0]
        for b in branches:
            if idx >= len(b["items"]) or any(it["star"] for it in b["items"][:idx + 1]):
                return {"last_key": key, "monotonic": False,
                        "note": f"последний ключ сортировки {key}: источник столбца не установлен"}, end, []
        dep_spans = [(scope_start + b["items"][idx]["span"][0], scope_start + b["items"][idx]["span"][1])
                     for b in branches]
        for b in branches:
            verdict = _check_projection_item(key, b["items"][idx], b, schema)
            if not verdict["monotonic"]:
                return verdict, end, dep_spans
        return {"last_key": key, "monotonic": True}, end, dep_spans
    if len(branches) == 1:
        b = branches[0]
        if ref.group(1) is None:
            explicit = [it for it in b["items"] if it["alias"] == column]
            if len(explicit) > 1:
                dep_spans = [(scope_start + it["span"][0], scope_start + it["span"][1]) for it in explicit]
                return {"last_key": key, "monotonic": False,
                        "note": f"последний ключ сортировки {key}: неоднозначный алиас SELECT"}, end, dep_spans
            if len(explicit) == 1:
                it = explicit[0]
                dep_spans = [(scope_start + it["span"][0], scope_start + it["span"][1])]
                return _check_projection_item(key, it, b, schema), end, dep_spans
            has_star = any(it["star"] for it in b["items"])
            implicit = [it for it in b["items"] if it["alias"] is None and it["output"] == column]
            if not has_star and len(implicit) > 1:
                dep_spans = [(scope_start + it["span"][0], scope_start + it["span"][1]) for it in implicit]
                return {"last_key": key, "monotonic": False,
                        "note": f"последний ключ сортировки {key}: неоднозначный алиас SELECT"}, end, dep_spans
            if not has_star and len(implicit) == 1:
                it = implicit[0]
                dep_spans = [(scope_start + it["span"][0], scope_start + it["span"][1])]
                return _check_projection_item(key, it, b, schema), end, dep_spans
        return check_column_ref(key, ref, b["tables"], b["has_derived"], schema), end, []
    tables, has_derived = statement_tables(blank_parens(scope_sql[:rel_begin]), cte_names)
    return check_column_ref(key, ref, tables, has_derived, schema), end, []


def written_columns(sql):
    """[(start_offset, continuous_end_or_None, disjoint_spans, table, column)] of INSERT INTO t (cols) [VALUES (...)]
    and UPDATE t SET col = ..."""
    found = []
    for m in re.finditer(r"\bINSERT\s+INTO\s+([\w.\"]+)\s*\(", sql, re.I):
        table = table_of(m.group(1))
        col_spans, close_pos = list_item_spans(sql, m.end())
        cols = []
        for a, b in col_spans:
            cm = re.match(r"\s*\"?(\w+)\"?\s*$", sql[a:b])
            cols.append((a + cm.start(1), a + cm.end(1), cm.group(1).lower()) if cm else None)
        item_spans = [[(c[0], c[1])] if c else [] for c in cols]
        vm = re.match(r"\s*(?:OVERRIDING\s+(?:SYSTEM|USER)\s+VALUE\s+)?VALUES\s*\(", sql[close_pos + 1:], re.I)
        if vm and cols and all(cols):
            pos = close_pos + 1 + vm.end()
            while True:
                v_spans, v_close = list_item_spans(sql, pos)
                if len(v_spans) == len(cols):
                    for idx, (va, vb) in enumerate(v_spans):
                        seg = sql[va:vb]
                        if seg.strip():
                            vs = va + len(seg) - len(seg.lstrip())
                            ve = va + len(seg.rstrip())
                            item_spans[idx].append((vs, ve))
                nxt = re.match(r"\s*,\s*\(", sql[v_close + 1:])
                if not nxt:
                    break
                pos = v_close + 1 + nxt.end()
        for idx, item in enumerate(cols):
            if item:
                found.append((item[0], None, item_spans[idx], table, item[2]))
    for m in UPDATE_HEAD_RE.finditer(sql):
        table = table_of(m.group(1))
        k, depth, begin, spans = m.end(), 0, m.end(), []
        while k < len(sql):
            c = sql[k]
            if c == "(":
                depth += 1
            elif c == ")":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and (c == ";" or UPDATE_END.match(sql, k)):
                break
            elif depth == 0 and c == ",":
                spans.append((begin, k))
                begin = k + 1
            k += 1
        spans.append((begin, k))
        for a, b in spans:
            cm = re.match(r"\s*(?:\"?\w+\"?\s*\.\s*)?\"?(\w+)\"?\s*=", sql[a:b])
            if cm:
                col_start = a + cm.start(1)
                assign_end = a + len(sql[a:b].rstrip())
                found.append((col_start, max(assign_end, a + cm.end(1)), [], table, cm.group(1).lower()))
    return found


def composed(java_files, names):
    """An annotation of names or of an annotation type the build declares that carries one of them - directly or
    through another such type: @PartnerApi with @RestController on it marks a controller, @JsonPost with
    @RequestMapping on it a mapping."""
    declared = [(t["simple"], t["header"]) for jf in java_files for t in jf.types if t["annotation_type"]]
    names = set(names)
    while True:
        rule = re.compile(annotation("|".join(sorted(names))))
        carriers = {name for name, header in declared if name not in names and rule.search(header)}
        if not carriers:
            return rule
        names |= carriers


def request_body_types(java_files):
    """Simple names of the types controllers take as @RequestBody."""
    names = set()
    for jf in java_files:
        for m in re.finditer(annotation("RequestBody") + r"(?:\s*\(\s*\))?\s+(?:@[\w$.]+(?:\s*\((?:[^()]|\([^()]*\))*\))?\s+)*"
                             r"(?:final\s+)?([\w$.]+)", jf.masked):
            names.add(m.group(1).split(".")[-1])
    return names


def scan_java(rel, jf, ctx):
    found = []
    for cls, rule in CODE_RULES:
        for m in rule.finditer(jf.masked):
            line = jf.line(m.start())
            if jf.is_import(line):
                continue
            kind, method = code_kind(jf, line)
            found.append(trigger(cls, rel, line, plain(m.group(0)), kind, method))
    for text, offsets in jf.sql_texts():
        if not SQL_LIKE.search(text):
            continue
        masked = mask_sql(text)
        hits = [(cls, m.start(), None, [], re.sub(r"\s+", " ", m.group(0)).strip()) for cls, rule, _ in SQL_RULES
                for m in rule.finditer(masked)]
        for off, end_off, item_spans, table, col in written_columns(masked):
            if col in ctx["columns"].get(table, {}):
                hits.append(("risk-storage", off, end_off, item_spans, f"{table}.{col} {ctx['columns'][table][col]}"))
        chain = None
        for cls, off, end_off, item_spans, label in hits:
            line = jf.line(offsets[min(off, len(offsets) - 1)])
            kind, method = code_kind(jf, line)
            t = trigger(cls, rel, line, label, SQL if kind == DECL else kind, method)
            if end_off is not None:
                end_line = jf.line(offsets[min(max(end_off - 1, off), len(offsets) - 1)])
                if end_line > line:
                    t["lines"] = [line, end_line]
            if item_spans:
                span_pairs = [(jf.line(offsets[min(sa, len(offsets) - 1)]),
                               jf.line(offsets[min(max(sb - 1, sa), len(offsets) - 1)])) for sa, sb in item_spans]
                spans = normalize_spans(span_pairs)
                if spans and any(a != line or b != line for a, b in spans):
                    t["spans"] = spans
            if cls == "risk-order":
                chain = chain or jf.concatenation(offsets[0])
                at = chain[1].get(offsets[min(off, len(offsets) - 1)])
                sql, at = (chain[0], at) if at is not None else (text, off)
                masked_sql = mask_sql(sql)
                key, end, dep_spans = order_key(masked_sql, at, label, ctx["keys"])
                t.update(key)
                raw_map = chain[2] if sql is chain[0] else dict(enumerate(offsets))
                # the lines from ORDER BY to the last key: where the last key's text is in this file's own literals
                raw = raw_map.get(end - 1) if end is not None and ORDER_BY.match(masked_sql, at) else None
                if raw is not None and jf.line(raw) > line:
                    t["lines"] = [line, jf.line(raw)]
                if dep_spans:
                    dep_pairs = []
                    for da, db in dep_spans:
                        dep_pairs.extend(lines_to_spans(jf.line(raw_map[p]) for p in range(da, db) if p in raw_map))
                    spans = normalize_spans(dep_pairs)
                    if spans and any(a != line or b != line for a, b in spans):
                        t["spans"] = spans
            found.append(t)
    for cls, rule, source in ctx["custom"]:
        for m in rule.finditer(jf.raw):
            line = jf.line(m.start())
            if jf.is_import(line) or jf.in_comment(m.start()):
                continue
            kind, method = code_kind(jf, line)
            found.append(trigger(cls, rel, line, f"risks.properties: {source}", kind, method))
    for m in re.finditer(annotation("JsonProperty"), jf.masked):
        if not jf.is_import(jf.line(m.start())):
            found.append(trigger("risk-contract", rel, jf.line(m.start()), "@JsonProperty", DECL))
    found += method_triggers(rel, jf)
    found += request_field_triggers(rel, jf, ctx)
    found += volume_triggers(rel, jf)
    return found


def method_triggers(rel, jf):
    """risk-atomicity and risk-race: what a method body does with the repositories of its type."""
    found = []
    for m in jf.methods:
        if m["name"] == "<lambda>":
            continue
        repos = {name for name, t in jf.field_types(m["type"]).items() if REPO_TYPE.search(t)}
        body = jf.masked[m["open"]:m["close"]]
        writes = [w for w in WRITE_CALL.finditer(body) if w.group(1) in repos]
        header = jf.masked[m["hstart"]:m["open"]]
        name_line = jf.line(m["hstart"] + header.rfind(m["name"])) if m["name"] in header else m["hline"]
        if len(writes) >= 2:
            found.append(trigger("risk-atomicity", rel, name_line, f"{m['name']}: {len(writes)} записи", METHOD, m))
        tx = re.search(annotation("Transactional"), header)
        if tx and writes:
            found.append(trigger("risk-atomicity", rel, jf.line(m["hstart"] + tx.start()),
                                 "@Transactional с записью", METHOD, m))
        read_by = {r.group(1) for r in READ_CALL.finditer(body) if r.group(1) in repos}
        both = sorted({w.group(1) for w in writes} & read_by)
        if both:
            found.append(trigger("risk-race", rel, name_line, f"{m['name']}: чтение и запись {both[0]}", METHOD, m))
    return found


def request_field_triggers(rel, jf, ctx):
    found = []
    for t in jf.types:
        if t["simple"] not in ctx["request_types"] and not t["simple"].endswith("Request"):
            continue
        fields = jf.record_components(t) if t["keyword"] == "record" else []
        for st in jf.statements:
            if st["type"] is t:
                text = without_parens(jf.masked[st["start"]:st["end"]]).strip()
                mm = re.match(r"(?:(?:private|public|protected|final)\s+)*(.+?)\s+([\w$]+)$", text)
                if mm:
                    fields.append((mm.group(1), mm.group(2), st["line"]))
        for ftype, name, line in fields:
            if re.search(r"\b(?:BigDecimal|BigInteger|List|Set|Collection|Map)\b|\[\]", ftype):
                found.append(trigger("risk-input-cost", rel, line, f"поле запроса {t['simple']}.{name}: {ftype}", DECL))
    return found


def volume_triggers(rel, jf):
    found = []
    for t in jf.types:
        if t["keyword"] != "interface":
            continue
        for st in jf.statements:
            if st["type"] is t:
                text = jf.masked[st["start"]:st["end"]]
                m = re.search(r"\b(?:List|Collection|Set|Stream|Iterable)\s*<.*>\s+([\w$]+)\s*\((.*)\)\s*$", text, re.S)
                if m and not re.search(r"\b(?:Pageable|Limit|ScrollPosition)\b", m.group(2)):
                    found.append(trigger("risk-volume", rel, st["line"], f"{m.group(1)}: список без предела", DECL))
    constants = {m.group(1): m.group(2) for m in re.finditer(r"\b([A-Z][A-Z0-9_]*)\s*=\s*([^;]+);", jf.raw)}
    for m in jf.methods:
        repos = {name for name, t in jf.field_types(m["type"]).items() if REPO_TYPE.search(t)}
        body_start = m["open"]
        body = jf.masked[body_start:m["close"]]
        for q in LIST_QUERY.finditer(body):
            stmt_end = body.find(";", q.end())
            stmt_start = max(body.rfind(";", 0, q.start()), body.rfind("{", 0, q.start())) + 1
            raw_stmt = jf.raw[body_start + stmt_start:body_start + (stmt_end if stmt_end >= 0 else len(body))]
            sql = raw_stmt + " " + " ".join(constants.get(name, "") for name in re.findall(r"\b[A-Z][A-Z0-9_]+\b",
                                                                                          raw_stmt))
            if BOUNDED_SQL.search(sql) or re.search(r"\.\s*(?:findFirst|optional|single)\s*\(", raw_stmt):
                continue
            line = jf.line(body_start + q.start())
            found.append(trigger("risk-volume", rel, line, "выборка списка без предела", JAVA, m))
        for loop in re.finditer(r"\b(?:for|while)\s*\(|\.forEach\s*\(", body):
            end = loop_end(body, loop.end())
            for call in ANY_CALL.finditer(body, loop.end(), end):
                if call.group(1) in repos:
                    line = jf.line(body_start + call.start())
                    found.append(trigger("risk-volume", rel, line, f"{call.group(1)}.{call.group(2)} в цикле", JAVA, m))
    return found


def loop_end(body, pos):
    """The end of the loop whose header was opened at pos: its block, or its statement."""
    depth, k = 1, pos
    while k < len(body) and depth:
        depth += {"(": 1, ")": -1}.get(body[k], 0)
        k += 1
    rest = re.match(r"\s*\{", body[k:])
    if rest:
        k += rest.end()
        depth = 1
        while k < len(body) and depth:
            depth += {"{": 1, "}": -1}.get(body[k], 0)
            k += 1
        return k
    end = body.find(";", k)
    return len(body) if end < 0 else end


def resource_writes(rel, sql, starts, ctx):
    """risk-storage of an SQL resource: a statement with parameters (?, :name) that writes a column with a precision or
    a length - a query of the application. A migration or seed data writes literals, no input."""
    found, begin = [], 0
    for end in [k for k, c in enumerate(sql) if c == ";"] + [len(sql)]:
        statement = sql[begin:end]
        if PARAMETER.search(statement):
            for off, end_off, item_spans, table, col in written_columns(statement):
                if col in ctx["columns"].get(table, {}):
                    start_line = bisect.bisect_right(starts, begin + off)
                    t = trigger("risk-storage", rel, start_line, f"{table}.{col} {ctx['columns'][table][col]}", SQL)
                    if end_off is not None:
                        end_line = bisect.bisect_right(starts, begin + max(end_off - 1, off))
                        if end_line > start_line:
                            t["lines"] = [start_line, end_line]
                    if item_spans:
                        span_pairs = [(bisect.bisect_right(starts, begin + sa),
                                       bisect.bisect_right(starts, begin + max(sb - 1, sa))) for sa, sb in item_spans]
                        spans = normalize_spans(span_pairs)
                        if spans and any(a != start_line or b != start_line for a, b in spans):
                            t["spans"] = spans
                    found.append(t)
        begin = end + 1
    return found


def scan_resource(rel, text, ctx):
    found = []
    if rel.endswith(".sql"):
        sql = mask_sql(text)
        starts = line_starts(text)
        for cls, rule, _ in SQL_RULES:
            for m in rule.finditer(sql):
                label = re.sub(r"\s+", " ", m.group(0)).strip()
                t = trigger(cls, rel, bisect.bisect_right(starts, m.start()), label, SQL)
                if cls == "risk-order":
                    begin, end = sql.rfind(";", 0, m.start()) + 1, sql.find(";", m.start())
                    key, last, dep_spans = order_key(sql[begin:end if end >= 0 else len(sql)], m.start() - begin,
                                                     label, ctx["keys"])
                    t.update(key)
                    last_line = bisect.bisect_right(starts, begin + last - 1) if last and ORDER_BY.match(sql, m.start()) \
                        else t["line"]
                    if last_line > t["line"]:
                        t["lines"] = [t["line"], last_line]
                    if dep_spans:
                        span_pairs = [(bisect.bisect_right(starts, begin + da),
                                       bisect.bisect_right(starts, begin + max(db - 1, da))) for da, db in dep_spans]
                        spans = normalize_spans(span_pairs)
                        if spans and any(a != t["line"] or b != t["line"] for a, b in spans):
                            t["spans"] = spans
                found.append(t)
        found += resource_writes(rel, sql, starts, ctx)
        for cls, rule, source in ctx["custom"]:
            for m in rule.finditer(text):
                found.append(trigger(cls, rel, bisect.bisect_right(starts, m.start()),
                                     f"risks.properties: {source}", SQL))
        return found
    for n, line in enumerate(text.split("\n"), 1):
        if re.match(r"\s*[#!]", line):
            continue
        for cls, rule in PROPS_RULES:
            m = rule.search(line)
            if m:
                found.append(trigger(cls, rel, n, line.split("=")[0].split(":")[0].strip(), PROPS))
        for cls, rule, source in ctx["custom"]:
            if rule.search(line):
                found.append(trigger(cls, rel, n, f"risks.properties: {source}", PROPS))
    return found


# ------------------------------------------------------------------------------------------------ the contract

def match_methods(base_list, head_list):
    """Pairs base and head non-lambda methods of one type: exact qualified signature, then unambiguous short signature,
    then unique in-place signature change under the same method name."""
    base_to_head, head_to_base = {}, {}
    rem_base = list(base_list)
    rem_head = list(head_list)
    h_by_q = {}
    for m in rem_head:
        h_by_q.setdefault(m.get("qualified_signature") or m.get("signature") or m["name"], []).append(m)
    next_base = []
    for bm in rem_base:
        q = bm.get("qualified_signature") or bm.get("signature") or bm["name"]
        bucket = h_by_q.get(q)
        if bucket:
            hm = bucket.pop(0)
            base_to_head[id(bm)] = hm
            head_to_base[id(hm)] = bm
        else:
            next_base.append(bm)
    rem_base = next_base
    rem_head = [m for m in rem_head if id(m) not in head_to_base]
    b_by_s, h_by_s = {}, {}
    for m in rem_base:
        b_by_s.setdefault(m.get("signature") or m["name"], []).append(m)
    for m in rem_head:
        h_by_s.setdefault(m.get("signature") or m["name"], []).append(m)
    for sig, bs in b_by_s.items():
        hs = h_by_s.get(sig, [])
        if len(bs) == 1 and len(hs) == 1:
            base_to_head[id(bs[0])] = hs[0]
            head_to_base[id(hs[0])] = bs[0]
    rem_base = [m for m in rem_base if id(m) not in base_to_head]
    rem_head = [m for m in rem_head if id(m) not in head_to_base]
    b_by_n, h_by_n = {}, {}
    for m in rem_base:
        b_by_n.setdefault(m["name"], []).append(m)
    for m in rem_head:
        h_by_n.setdefault(m["name"], []).append(m)
    for name, bs in b_by_n.items():
        hs = h_by_n.get(name, [])
        if len(bs) == 1 and len(hs) == 1:
            base_to_head[id(bs[0])] = hs[0]
            head_to_base[id(hs[0])] = bs[0]
    return base_to_head, head_to_base


def contract_triggers(project, tree, base, changes, java_files, ctx):
    """risk-contract: a change to what was already in the base - a controller method, a request or response type of
    the web package, a column of an existing table - and each mapped route whose controller or mapping disappeared
    between the base and the current tree (including untracked files). @JsonProperty is found in scan_java."""
    found = []
    base_tree = Tree(project, base)
    changed_or_old = set(changes) | {project.rel(old) for _, _, old in changes.values() if old}
    base_java = {}
    for rel in base_tree.files():
        if not rel.endswith(".java"):
            continue
        if rel in java_files and rel not in changed_or_old:
            base_java[rel] = java_files[rel]
        else:
            before = base_tree.read(rel)
            if before is not None:
                base_java[rel] = JavaFile(before)
    base_ctx = {"controller": composed(base_java.values(), CONTROLLER),
                "mapping": composed(base_java.values(), MAPPING)}
    web_packages = ({jf.package for jf in java_files.values()
                     if any(not t["annotation_type"] and ctx["controller"].search(t["header"]) for t in jf.types)}
                    | {jf.package for jf in base_java.values()
                       if any(not t["annotation_type"] and base_ctx["controller"].search(t["header"]) for t in jf.types)})
    head_controllers, head_routes = set(), {}
    for jf in java_files.values():
        for t in jf.types:
            if not t["annotation_type"] and ctx["controller"].search(t["header"]):
                head_controllers.add(t["binary"])
                mapped = [m for m in jf.methods if m["type"] is t and ctx["mapping"].search(m.get("header", ""))]
                head_routes.setdefault(t["binary"], []).extend(mapped)
    removed_controller_types, removed_routes = set(), set()
    for base_rel, bf in sorted(base_java.items()):
        for t in bf.types:
            if t["annotation_type"] or not base_ctx["controller"].search(t["header"]):
                continue
            base_mapped = [m for m in bf.methods if m["type"] is t and base_ctx["mapping"].search(m.get("header", ""))]
            if not base_mapped:
                continue
            if t["binary"] not in head_controllers:
                removed_controller_types.add((base_rel, t["binary"]))
                for m in base_mapped:
                    found.append(trigger("risk-contract", base_rel, m["hline"],
                                         f"маршрут удалён: {t['simple']}#{m['name']}", DECL))
            else:
                b2h, _ = match_methods(base_mapped, head_routes.get(t["binary"], ()))
                for m in base_mapped:
                    if id(m) not in b2h:
                        removed_routes.add((base_rel, t["binary"], (m["hline"], m["cline"])))
                        found.append(trigger("risk-contract", base_rel, m["hline"],
                                             f"маршрут удалён: {t['simple']}#{m['name']}", DECL))
    for rel, (added, deleted, old) in sorted(changes.items()):
        jf = java_files.get(rel)
        if jf is None:
            continue
        if jf.package not in web_packages:
            continue
        base_rel = project.rel(old) if old else rel
        bf = base_java.get(base_rel)
        if bf is None:
            continue
        old_types = {t["binary"] for t in bf.types}
        new_types = {t["binary"]: t for t in jf.types}
        bf_by_type, jf_by_type = {}, {}
        for bm in bf.methods:
            if bm["name"] != "<lambda>":
                bf_by_type.setdefault(bm["type"]["binary"], []).append(bm)
        for jm in jf.methods:
            if jm["name"] != "<lambda>":
                jf_by_type.setdefault(jm["type"]["binary"], []).append(jm)
        base_to_head, head_to_base = {}, {}
        for binary, b_list in bf_by_type.items():
            h_list = jf_by_type.get(binary)
            if h_list:
                b2h, h2b = match_methods(b_list, h_list)
                base_to_head.update(b2h)
                head_to_base.update(h2b)
        places = [(line, jf.method_at(line), jf.type_at(line)) for line in sorted(added)
                  if line <= len(jf.masked_lines) and jf.masked_lines[line - 1].strip()]
        for old_line, at_line in deleted:
            if old_line <= len(bf.masked_lines) and bf.masked_lines[old_line - 1].strip():
                om, ot = bf.method_at(old_line), bf.type_at(old_line)
                if ot is not None and (base_rel, ot["binary"]) in removed_controller_types:
                    continue
                if om is not None and (base_rel, om["type"]["binary"], (om["hline"], om["cline"])) in removed_routes:
                    continue
                places.append((at_line, base_to_head.get(id(om)) if om is not None else None,
                               new_types.get(ot["binary"]) if ot is not None else None))
        seen = set()
        for line, m, t in sorted(places, key=lambda p: p[0]):
            if m is not None and m["name"] != "<lambda>":
                if id(m) not in head_to_base:
                    continue
                key = ("m", m["type"]["binary"], (m["hline"], m["cline"]))
                label = f"метод {m['type']['simple']}#{m['name']} был в базе"
                kind, at = METHOD, m
            else:
                if t is None or t["binary"] not in old_types:
                    continue
                key = ("t", t["binary"])
                label = f"{t['keyword']} {t['simple']} был в базе"
                kind, at = DECL, None
            if key not in seen:
                seen.add(key)
                found.append(trigger("risk-contract", rel, line, label, kind, at))
    old_sql = [base_tree.read(r) or "" for r in base_tree.files() if r.endswith(".sql")]
    old_tables = set(schema_columns(old_sql)) | {m.group(1).strip('"').split(".")[-1].lower() for text in old_sql
                                                  for m in re.finditer(r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
                                                                       r"([\w.\"]+)", mask_sql(text), re.I)}
    for rel, (added, deleted, _) in sorted(changes.items()):
        if not rel.endswith(".sql"):
            continue
        text = tree.read(rel) or ""
        sql = mask_sql(text)
        starts = line_starts(text)
        spans = []
        for m in re.finditer(r"\b(?:CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?|ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?)"
                             r"([\w.\"]+)", sql, re.I):
            end = sql.find(";", m.end())
            spans.append((bisect.bisect_right(starts, m.start()),
                          bisect.bisect_right(starts, end if end >= 0 else len(sql)),
                          m.group(1).strip('"').split(".")[-1].lower()))
        seen = set()
        for line in sorted(added | {at for _, at in deleted}):
            for first, last, table in spans:
                if first <= line <= last and table in old_tables and table not in seen:
                    seen.add(table)
                    found.append(trigger("risk-contract", rel, line, f"таблица {table} была в базе", SQL))
    return found


# ------------------------------------------------------------------------------------------------ the map

def build_map(project, base=None, head=None, everything=False):
    """The triggers (sorted, deduplicated) and the probe scope of the build: everything, or the change since base."""
    tree = Tree(project, head)
    files = tree.files()
    texts = {rel: tree.read(rel) for rel in files}
    texts = {rel: text for rel, text in texts.items() if text is not None}
    java_files = {rel: JavaFile(text) for rel, text in texts.items() if rel.endswith(".java")}
    schema = [t for r, t in texts.items() if r.endswith(".sql")]
    ctx = {"columns": schema_columns(schema), "keys": schema_keys(schema), "custom": project.custom_triggers(),
           "request_types": request_body_types(java_files.values()),
           "controller": composed(java_files.values(), CONTROLLER), "mapping": composed(java_files.values(), MAPPING)}
    changes = None if everything else changed_lines(project, base, head)
    triggers = []
    for rel in files:
        if rel not in texts or (changes is not None and rel not in changes):
            continue
        found = scan_java(rel, java_files[rel], ctx) if rel in java_files else scan_resource(rel, texts[rel], ctx)
        mark_overloads(found)
        if changes is not None:
            touched = changes[rel][0] | {at for _, at in changes[rel][1]}
            found = [t for t in found if t["line"] in changes[rel][0] or
                     (t["kind"] == METHOD and any(t["decl"][0] <= n <= t["decl"][1] for n in touched)) or
                     ("lines" in t and any(t["lines"][0] <= n <= t["lines"][1] for n in touched)) or
                     ("spans" in t and any(a <= n <= b for a, b in t["spans"] for n in touched))]
        triggers += found
    if changes is not None:
        triggers += contract_triggers(project, tree, base, changes, java_files, ctx)
    mark_overloads(triggers)
    for t in triggers:
        t["text"] = line_text(texts.get(t["path"]), t["line"])
    unique = {}
    for t in triggers:
        key = (t["class"], t["path"], t["line"], t["trigger"])
        if key not in unique or (t.get("monotonic") is False and unique[key].get("monotonic")):
            unique[key] = t
    ordered = sorted(unique.values(), key=lambda t: (CLASS_ORDER[t["class"]], t["path"], t["line"], t["trigger"]))
    off = project.off_classes()
    switched_off = [{"class": cls, "reason": off[cls], "triggers": sum(1 for t in ordered if t["class"] == cls)}
                    for cls in sorted(off, key=CLASS_ORDER.get)]
    ordered = [t for t in ordered if t["class"] not in off]
    scope = probe_scope(java_files, ctx, changes)
    return ordered, scope, probe_settings(project, java_files, ctx["columns"], scope, ctx), switched_off


def mark_overloads(found):
    """Marks the triggers of each file whose method name, short signature or qualified signature other methods of the
    same file share, each with a trigger of the same class: an ambiguous waiver closes none of them."""
    by_method, by_short, by_qual, short_quals = {}, {}, {}, {}
    for t in found:
        if not t.get("signature") or "decl" not in t:
            continue
        decl = tuple(t["decl"])
        cls, path = t["class"], t["path"]
        by_method.setdefault((cls, path, t["method"]), set()).add(decl)
        by_short.setdefault((cls, path, t["signature"]), set()).add(decl)
        qsig = t.get("qualified_signature") or t["signature"]
        by_qual.setdefault((cls, path, qsig), set()).add(decl)
        short_quals.setdefault((cls, path, t["signature"]), set()).add(qsig)
    ambiguous_idx = {}
    for key, qsigs in short_quals.items():
        if len(by_short[key]) <= 1:
            continue
        param_lists = [signature_params(q) for q in qsigs]
        if param_lists:
            cols = len(param_lists[0])
            diff = [i for i in range(cols) if len({pl[i] for pl in param_lists if i < len(pl)}) > 1]
            if diff:
                ambiguous_idx[key] = diff
    for t in found:
        if not t.get("signature") or "decl" not in t:
            continue
        cls, path = t["class"], t["path"]
        if len(by_method.get((cls, path, t["method"]), ())) > 1:
            t["overloaded"] = True
        short_key = (cls, path, t["signature"])
        if len(by_short.get(short_key, ())) > 1:
            t["ambiguous_short"] = True
            if short_key in ambiguous_idx:
                t["ambiguous_params"] = sorted(set(t.get("ambiguous_params", [])) | set(ambiguous_idx[short_key]))
        qsig = t.get("qualified_signature") or t["signature"]
        if len(by_qual.get((cls, path, qsig), ())) > 1:
            t["ambiguous_qualified"] = True
    return found


def line_text(text, line):
    """The line of a file with its blanks collapsed: what the baseline names a trigger by."""
    lines = (text or "").split("\n")
    return " ".join(lines[line - 1].split()) if 0 < line <= len(lines) else ""


def probe_scope(java_files, ctx, changes):
    """What riskProbes probes: controller methods and request body types whose declaration lines the diff touched."""
    if changes is None:
        return ["all"]
    scope = set()
    for rel, jf in java_files.items():
        if rel not in changes:
            continue
        touched = changes[rel][0] | {at for _, at in changes[rel][1]}
        hit = lambda a, b: any(a <= n <= b for n in touched)
        for t in jf.types:
            if t["simple"] in ctx["request_types"] and hit(t["hline"], t["cline"]):
                scope.add(f"type {t['binary']}")
            if t["annotation_type"] or not ctx["controller"].search(t["header"]):
                continue
            header_touched = hit(t["hline"], t["oline"])
            for m in jf.methods:
                if m["type"] is t and ctx["mapping"].search(m.get("header", "")) and (header_touched or
                                                                                     hit(m["hline"], m["cline"])):
                    scope.add(f"method {t['binary']}#{m['name']}")
    return sorted(scope)


APPLICATION = re.compile(annotation("SpringBootApplication"))
DEFAULT_BUDGET_MS = 2000
# the long number of the probe: more integer digits than MySQL's DECIMAL takes (65) and than any NUMERIC column of the
# project, within Jackson's default limit of a number's length (StreamReadConstraints.DEFAULT_MAX_NUM_LEN, 1000)
LONG_NUMBER_DIGITS = (66, 996)


def long_number_digits(columns, java_files):
    """Integer digits of the probe's long number: one more than the widest NUMERIC or DECIMAL column of the SQL files
    and of @Column(precision = ...), at least 66."""
    widest = [int(m.group(1)) for table in columns.values() for kind in table.values()
              for m in [re.match(r"(?:NUMERIC|DECIMAL|NUMBER)\((\d+)", kind)] if m]
    widest += [int(m.group(1)) for jf in java_files.values() for m in re.finditer(r"\bprecision\s*=\s*(\d+)", jf.masked)]
    low, high = LONG_NUMBER_DIGITS
    return min(max([low] + [w + 1 for w in widest]), high)


ROUTER_FUNCTION = re.compile(r"\bRouterFunctions?\b")
# annotations of a class that make it no controller: Spring's other stereotypes and configuration, Lombok, Java's own
NOT_CONTROLLER = frozenset({
    "Component", "Service", "Repository", "Configuration", "ConfigurationProperties", "SpringBootApplication",
    "Profile", "Primary", "Lazy", "Scope", "Order", "DependsOn", "Validated", "Transactional", "Import",
    "Slf4j", "Log", "Log4j2", "CommonsLog", "Getter", "Setter", "Data", "Value", "Builder", "SuperBuilder",
    "NoArgsConstructor", "AllArgsConstructor", "RequiredArgsConstructor", "ToString", "EqualsAndHashCode",
    "Deprecated", "SuppressWarnings", "FunctionalInterface",
})
CLASS_ANNOTATION = re.compile(r"@\s*((?:[\w$]+\s*\.\s*)*[\w$]+)")
SUPERTYPES = re.compile(r"\b(?:extends|implements)\s+([^{]+?)(?=\s+(?:extends|implements|permits)\b|\s*$)")


def has_handlers(java_files, ctx):
    """Whether src/main/java of the build has a Spring MVC handler for riskProbes to probe (5.2.2, contract 14.5): a
    method with a mapping in a class - not an interface - that is a controller, or a functional route (RouterFunction).
    The mapping may sit on the class, on a class it extends or on an interface it implements; the class is a controller
    by a known stereotype (composed in this build too) or by an annotation this build does not declare and that is no
    known other stereotype - a composed one of another module or a dependency: unknown, so the probe runs. An empty
    controller has no handler, nor has an interface of a client (@FeignClient) without a class of its own. A build
    without any - a library or a worker module - started the application over all the code and failed before the
    probe."""
    main = [jf for rel, jf in java_files.items() if rel.startswith(JAVA_ROOT)]
    if any(ROUTER_FUNCTION.search(jf.masked) for jf in main):
        return True
    types = {}                                  # 5.2.2 (contract 15.5): a simple name may stand for several types
    for jf in main:
        for t in jf.types:
            types.setdefault(t["simple"], []).append((jf, t))
    declared = {t["binary"].replace("$", ".") for jf in java_files.values() for t in jf.types if t["annotation_type"]}

    def full_names(jf, name):
        """The qualified names a name in jf may stand for, in Java's order (5.2.2, contract 16.5): its first part a type
        of jf, an import, else of jf's package or of a package of a wildcard import - then the rest, a nested type
        (Api.Ping); a qualified name stays as it is."""
        first, _, rest = name.partition(".")
        tail = f".{rest}" if rest else ""
        local = [t["binary"].replace("$", ".") for t in jf.types if t["simple"] == first]
        if local or first in jf.imports:
            return [f + tail for f in local] or [jf.imports[first] + tail]
        return [f"{p}.{name}" if p else name for p in (jf.package, *jf.wildcard_imports)] + ([name] if rest else [])

    def resolve(jf, name):
        """The types of src/main/java a name in jf means: the first of full_names that is one - none of another
        package that no import names (15.5, 16.5)."""
        found = types.get(name.split(".")[-1], [])
        for full in full_names(jf, name):
            hit = [c for c in found if c[1]["binary"].replace("$", ".") == full]
            if hit:
                return hit
        return []

    def mapped(jf, t, seen):
        if t["binary"] in seen:
            return False
        seen.add(t["binary"])
        if any(m["type"] is t and ctx["mapping"].search(m.get("header", "")) for m in jf.methods) or any(
                st["type"] is t and ctx["mapping"].search(jf.masked[st["start"]:st["end"]]) for st in jf.statements):
            return True                         # a method with a body, or an abstract one (an interface's)
        heads = TYPE_RE.split(t["header"], maxsplit=1)
        supers = SUPERTYPES.findall(heads[-1].strip()) if len(heads) > 1 else []
        return any(mapped(sjf, st, seen) for group in supers for s in re.sub(r"<[^<>]*>", "", group).split(",")
                   for sjf, st in resolve(jf, re.sub(r"<.*", "", s).strip()))

    for jf in main:
        for t in jf.types:
            if t["annotation_type"] or t["keyword"] not in ("class", "record"):
                continue
            prefix = TYPE_RE.split(t["header"], maxsplit=1)[0]
            # an annotation declared in this build by its full name (16.5): a same-named one elsewhere stays unknown
            unknown = [q for q in (re.sub(r"\s", "", a) for a in CLASS_ANNOTATION.findall(prefix))
                       if q.split(".")[-1] not in NOT_CONTROLLER and declared.isdisjoint(full_names(jf, q))]
            if (ctx["controller"].search(t["header"]) or unknown) and mapped(jf, t, set()):
                return True
    return False


def probe_settings(project, java_files, columns, scope, ctx=None):
    """What riskProbes needs (gauntlet/risks.md, "Пробы"): the owner's switches and exclusions of
    gauntlet/config/risks.properties, checked here once for every risk gate, the application to start and whether the
    build has a handler to probe."""
    risks = project.risks
    switch, reason = risks.get("risk.probes", "").strip(), risks.get("risk.probes.reason", "").strip()
    if switch not in ("", "on", "off"):
        raise UsageError(f"risks.properties: risk.probes={switch}: off (with risk.probes.reason) or nothing")
    if switch == "off" and not reason:
        raise UsageError("risks.properties: risk.probes=off needs risk.probes.reason=<reason>")
    budget = risks.get("risk.probe.budgetMs", str(DEFAULT_BUDGET_MS)).strip()
    if not budget.isdigit() or int(budget) <= 0:
        raise UsageError(f"risks.properties: risk.probe.budgetMs={budget}: a positive number of milliseconds")
    excluded = []
    for key in sorted(risks):
        name = re.fullmatch(r"risk\.probe\.exclude\.(.+)", key)
        if not name:
            continue
        m = re.fullmatch(r"([A-Za-z]+)\s+(\S+)\s*#\s*(\S.*)", risks[key].strip())
        if not m:
            raise UsageError(f"risks.properties: {key}: <METHOD> <path pattern> # <reason>")
        excluded.append({"name": name.group(1), "method": m.group(1).upper(), "path": m.group(2),
                         "reason": m.group(3).strip()})
    applications = sorted(t["binary"] for jf in java_files.values() for t in jf.types if APPLICATION.search(t["header"]))
    application = applications[0] if applications else None
    package = risks.get("risk.probe.package", "").strip()
    if not package and application:
        package = application.rsplit(".", 1)[0] if "." in application else ""
    return {"off": reason if switch == "off" else None, "budgetMs": int(budget), "exclude": excluded,
            "application": application, "applications": applications, "package": package,
            "base": risks.get("risk.probe.base", "").strip() or None, "scope": scope,
            "handlers": True if ctx is None else has_handlers(java_files, ctx),
            "digits": long_number_digits(columns, java_files)}


def described(t):
    return t["trigger"] + (f" — {t['note']}" if t.get("monotonic") is False else "")


def markdown(triggers):
    rows = ["| Класс | Место | Триггер |", "|---|---|---|"]
    rows += [f"| `{t['class']}` | `{t['path']}:{t['line']}` | {described(t).replace('|', '/')} |" for t in triggers]
    return "\n".join(rows)


def write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


# ------------------------------------------------------------------------------------------------ the census

PASSED = "SUCCESSFUL"
# where a waiver points in its file: a path (which may hold spaces, never : or #) and a line, a method, or a signature
WAIVER_PATH = r"[^:#\s](?:[^:#]*[^:#\s])?"
WAIVER_AT = r"[^\s#(]+(?:\([^()#]*\))?"
WAIVER_LINE = re.compile(r"^(\S+)\s+(" + WAIVER_PATH + r"):(" + WAIVER_AT + r")\s*(?:#\s*(.*?))?\s*$")
OVERLOADED = "перегруженный метод: укажите строку или сигнатуру"
AMBIGUOUS_SIGNATURE = "одноимённые методы с одинаковой сигнатурой: укажите строку"
UNCONFIRMED_QUALIFIER = "квалификатор типа в исходнике не установлен: укажите строку"


def read_records(dirs):
    """The tests riskTest and riskAcceptanceTest ran (gauntlet/risk/GauntletRiskListener.java): one dict per test."""
    tests = []
    for d in dirs:
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            if not name.endswith(".tsv"):
                continue
            with open(os.path.join(d, name), encoding="utf-8", errors="replace") as f:
                for line in f.read().splitlines():
                    parts = line.split("\t")
                    if len(parts) >= 4:
                        tests.append({"status": parts[0], "tags": set(t for t in parts[1].split(",") if t),
                                      "source": parts[2], "name": parts[3]})
    return tests


def read_coverage(path):
    """{class: {source file under its package (com/example/Foo.java): {line: covered instructions}}} of the JaCoCo XML
    reports riskCoverage writes per risk class (<path>/<class>.xml): the lines the passing tests tagged with that class
    executed. A class without a report executed nothing."""
    if not path or not os.path.exists(path):
        return {}
    if not os.path.isdir(path):
        raise UsageError(f"--coverage {path}: a directory of the JaCoCo reports per risk class (riskCoverage, "
                         f"<class>.xml), not one report - a report of all the risk-* tests cannot tell whose line it is")
    return {cls: read_report(os.path.join(path, f"{cls}.xml")) for cls in CLASSES
            if os.path.isfile(os.path.join(path, f"{cls}.xml"))}


def read_notes(dirs):
    """What the listener noted next to the records (coverage/notes-*.txt): the windows of tests run in parallel whose
    lines lost a class ("shared N"), why the JaCoCo agent was missing ("no-agent <why>"), and each parallel switch in
    effect in a test JVM ("parallel <key>", 5.2.2, contract 16.1) - [(the directory's name, the key)]."""
    shared, missing, parallel = 0, [], []
    for d in dirs:
        folder = os.path.join(d, "coverage")
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not (name.startswith("notes-") and name.endswith(".txt")):
                continue
            with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as f:
                for line in f.read().splitlines():
                    kind, _, value = line.partition(" ")
                    if kind == "shared" and value.strip().isdigit():
                        shared += int(value.strip())
                    elif kind == "no-agent" and value.strip() not in missing:
                        missing.append(value.strip())
                    elif kind == "parallel" and (os.path.basename(os.path.normpath(d)), value.strip()) not in parallel:
                        parallel.append((os.path.basename(os.path.normpath(d)), value.strip()))
    return shared, missing, parallel


def read_report(path):
    """{source file under its package (com/example/Foo.java): {line: covered instructions}} of a JaCoCo XML report."""
    import xml.etree.ElementTree as ElementTree
    lines = {}
    for _, package in ElementTree.iterparse(path):
        if package.tag != "package":
            continue
        for source in package.iter("sourcefile"):
            key = f"{package.get('name')}/{source.get('name')}".lstrip("/")
            lines[key] = {int(ln.get("nr")): int(ln.get("ci") or 0) for ln in source.iter("line")}
        package.clear()
    return lines


def read_waivers(path, project):
    """The waiver lines of risk-waivers.txt: [{class, path, at, reason, line, file}]; a # line is a comment. A line
    without a reason or with a class gauntlet/risks.md does not have is a usage error: the gate is red."""
    if not path or not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as f:
        return parse_waivers(f.read(), waivers_name(path, project), project)


def parse_waivers(text, shown, project, strict=True):
    """The waivers of the text of a waivers file; without strict a line that is not a valid waiver is skipped."""
    waivers = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = WAIVER_LINE.match(line.strip())
        problem = None
        if not m:
            problem = f"{shown}:{n}: not a waiver - <class> <path>:<line, method or signature> # <reason>"
        elif not (m.group(4) or "").strip():
            problem = (f"{shown}:{n}: a waiver needs its reason - <class> <path>:<line, method or signature> "
                       f"# <reason>")
        elif m.group(1) not in CLASS_ORDER:
            problem = f"{shown}:{n}: {m.group(1)}: no such class in gauntlet/risks.md"
        if problem:
            if strict:
                raise UsageError(problem)
            continue
        if "(" in m.group(3):
            at, qual_at, sig_params = parse_waiver_signature(m.group(3))
        else:
            at, qual_at, sig_params = m.group(3), None, ()
        waivers.append({"class": m.group(1), "path": build_relative(m.group(2), project), "at": at,
                        "qualified_at": qual_at, "sig_params": sig_params,
                        "reason": m.group(4).strip(), "line": n, "file": shown})
    return waivers


def build_relative(path, project):
    """A path of a waiver or baseline entry relative to the build: ./ dropped, and the build directory of a monorepo
    dropped only when it is a repository prefix (keeping src/main/... intact for module=src or module=src/main)."""
    where = path[2:] if path.startswith("./") else path
    if project.module and where.startswith(project.module + "/"):
        rest = where[len(project.module) + 1:]
        if not where.startswith((JAVA_ROOT, RESOURCES_ROOT)) or rest.startswith((JAVA_ROOT, RESOURCES_ROOT)):
            where = rest
    return where


def waivers_name(path, project):
    """The waivers file as the messages name it: relative to the build when it is inside."""
    rel = os.path.relpath(os.path.abspath(path), project.dir)
    return path if rel.startswith("..") else rel.replace(os.sep, "/")


def signature_match_state(w, t):
    """(matched, reason) for a signature waiver w against trigger t: reason is None, 'overload', 'line', or 'qualifier'
    when the waiver names the trigger's method ambiguously or with a qualifier source cannot confirm."""
    if w["at"] != t.get("signature"):
        return False, None
    w_params = w.get("sig_params", ())
    t_params = signature_params(t.get("qualified_signature") or t.get("signature", ""))
    if len(w_params) != len(t_params):
        return False, None
    ambiguous_pos = set(t.get("ambiguous_params", ()))
    unqualified_at_ambiguous = False
    unconfirmed_qualifier = False
    for idx, ((_, w_raw), t_raw) in enumerate(zip(w_params, t_params)):
        w_base, _ = split_type(w_raw)
        t_base, _ = split_type(t_raw)
        if "." in w_base:
            if "." in t_base:
                if w_raw != t_raw:
                    return False, None
            else:
                w_pkg = w_base.rsplit(".", 1)[0]
                possible = set(t.get("wildcard_packages", ())) | {"java.lang"}
                if t.get("package"):
                    possible.add(t["package"])
                if t_base not in JAVA_PRIMITIVES and w_pkg in possible:
                    unconfirmed_qualifier = True
                else:
                    return False, None
        elif idx in ambiguous_pos:
            unqualified_at_ambiguous = True
    if t.get("ambiguous_qualified"):
        return False, "line"
    if unconfirmed_qualifier:
        return False, "qualifier"
    if unqualified_at_ambiguous:
        return False, "overload"
    return True, None


def signature_matches(w, t):
    """(matches_strictly, matches_ambiguously) for a signature waiver w against trigger t."""
    matched, reason = signature_match_state(w, t)
    return matched, reason is not None


def covers(w, t):
    """Whether the waiver names the trigger: its class, its path, and its line, the signature of its method, or the
    name of its method when no other method of the name carries a trigger of the class."""
    if w["class"] != t["class"] or w["path"] != t["path"]:
        return False
    if w["at"].isdigit():
        return w["at"] == str(t["line"])
    if "(" in w["at"]:
        return signature_match_state(w, t)[0]
    return w["at"] == t.get("method") and not t.get("overloaded")


def names_an_overload(w, t):
    """Whether the waiver names the trigger's method ambiguously or with an unconfirmed qualifier."""
    if w["class"] != t["class"] or w["path"] != t["path"]:
        return False
    if "(" in w["at"]:
        return signature_match_state(w, t)[1] is not None
    return not w["at"].isdigit() and w["at"] == t.get("method") and bool(t.get("overloaded"))


def signature_hint(t):
    """The unambiguous target the census suggests for an overloaded trigger: line number or signature."""
    if t.get("ambiguous_qualified"):
        return str(t["line"])
    if t.get("ambiguous_short"):
        qsig = t.get("qualified_signature") or t["signature"]
        params = signature_params(qsig)
        if any("." not in split_type(params[i])[0] for i in t.get("ambiguous_params", ()) if i < len(params)):
            return str(t["line"])
        return qsig
    return t["signature"]


def qualifier_hint(t):
    """The target the census suggests when a waiver qualifier cannot be confirmed from source."""
    if t.get("ambiguous_short") or t.get("ambiguous_qualified"):
        return str(t["line"])
    return f"{t['line']} или {t['signature']}"


def overload_note(t, waivers):
    """The hint of an open trigger whose method a waiver names ambiguously or with an unconfirmed qualifier."""
    w = next((w for w in waivers if names_an_overload(w, t)), None)
    if w is None:
        return ""
    shown_at = w["qualified_at"] if "(" in w["at"] and w.get("qualified_at") else w["at"]
    if "(" in w["at"] and signature_match_state(w, t)[1] == "qualifier":
        return f"; отказ {shown_at} ({w['file']}:{w['line']}) не действует - {UNCONFIRMED_QUALIFIER} {qualifier_hint(t)}"
    hint = signature_hint(t)
    if hint.isdigit():
        return f"; отказ {shown_at} ({w['file']}:{w['line']}) не действует - {AMBIGUOUS_SIGNATURE} {hint}"
    if "(" in w["at"]:
        return f"; отказ по сигнатуре {shown_at} ({w['file']}:{w['line']}) не действует - {OVERLOADED} {hint}"
    return f"; отказ по имени {w['at']} ({w['file']}:{w['line']}) не действует - {OVERLOADED} {hint}"


def waived(t, waivers):
    return next((w for w in waivers if covers(w, t)), None)


def closures():
    """{class: the closure of gauntlet/risks.md} - the hint of an open trigger."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "risks.md")
    found = {}
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return found
    for cls, body in re.findall(r"(?ms)^## (risk-[a-z-]+) — [^\n]*\n(.*?)(?=^## |\Z)", text):
        m = re.search(r"(?ms)^- Закрытие: (.*?)(?=^- |\Z)", body)
        if m:
            found[cls] = re.sub(r"\s+", " ", m.group(1)).strip()
    return found


def executed(t, coverage):
    """Whether the passing tests of the trigger's class (coverage: the lines of their report) executed a Java trigger:
    its line, or - for a line without code of its own (a part of a statement, an annotation, a header) and for a method
    trigger - any line of its method's body."""
    lines = coverage.get(t["path"][len(JAVA_ROOT):], {})
    if t["kind"] == JAVA and t["line"] in lines:
        return lines[t["line"]] > 0
    first, last = t.get("range", (t["line"], t["line"]))
    return any(lines.get(n, 0) > 0 for n in range(first, last + 1))


SHARED_NOTE = ("тесты шли параллельно в одной JVM: строка, выполненная при тестах разных классов сразу, не засчитана "
               "ни одному")


def judge(triggers, tests, coverage, waivers, shared=0):
    """Each trigger with its verdict: closed by tests, by a waiver, or open with the reason. coverage is the lines each
    class's passing tests executed (read_coverage): a line counts only for the class of the test that executed it."""
    passed = {}
    for test in tests:
        if test["status"] == PASSED:
            for tag in sorted(test["tags"]):
                passed.setdefault(tag, []).append(test["source"])
    rows = []
    for t in triggers:
        w = waived(t, waivers)
        by = sorted(set(passed.get(t["class"], [])))
        if w is not None:
            rows.append((t, "waiver", w["reason"]))
            continue
        if t.get("monotonic") is False:
            reason = f"{t['note']} - тест не закрывает: выполнение строки не доказывает порядок"
        elif not by:
            reason = f"нет прошедшего теста с меткой {t['class']}"
        elif t["kind"] in (JAVA, METHOD) and not executed(t, coverage.get(t["class"], {})):
            reason = (f"{'строку' if t['kind'] == JAVA else 'метод'} не выполнил ни один прошедший тест с меткой "
                      f"{t['class']}" + (f"; {SHARED_NOTE}" if shared else ""))
        else:
            rows.append((t, "tests", ", ".join(f"`{s}`" for s in by[:3]) + (f" и ещё {len(by) - 3}" if len(by) > 3 else "")))
            continue
        rows.append((t, "open", reason + overload_note(t, waivers)))
    return rows


def census_table(rows):
    out = ["| Класс | Триггер | Тесты или отказ | Статус |", "|---|---|---|---|"]
    status = {"tests": "закрыт", "waiver": "отказ", "open": "не закрыт", "baseline": "долг (базовый список)"}
    for t, verdict, detail in rows:
        place = f"`{t['path']}:{t['line']}` {t['trigger'].replace('|', '/')}"
        closed_by = {"open": "—", "baseline": f"`{detail}`"}.get(verdict, detail.replace("|", "/"))
        mark = status[verdict] + (f": {detail}" if verdict == "open" else "")
        out.append(f"| `{t['class']}` | {place} | {('отказ: ' if verdict == 'waiver' else '') + closed_by} | {mark} |")
    return "\n".join(out)


def print_off(tool, off):
    for o in off:
        print(f"{tool}: {o['class']} is off for the project (risk.{o['class']}.off in gauntlet/config/risks.properties) - "
              f"{o['reason']}; {o['triggers']} trigger(s) not checked")


def print_waivers(waivers, triggers):
    """Each waiver the census used, then each one that waives no trigger of the map (a warning, not a failure)."""
    for w in waivers:
        matched = [t for t in triggers if covers(w, t)]
        if matched:
            shown_at = w["qualified_at"] if "(" in w["at"] and w.get("qualified_at") and any(
                t.get("ambiguous_short") for t in matched) else w["at"]
            print(f"riskCensus: waiver {w['class']} {w['path']}:{shown_at} # {w['reason']} ({w['file']}:{w['line']})")
    for w in waivers:
        if any(covers(w, t) for t in triggers):
            continue
        overloads, unconfirmed = [], []
        for t in sorted(triggers, key=lambda t: t["line"]):
            if names_an_overload(w, t):
                if "(" in w["at"] and signature_match_state(w, t)[1] == "qualifier":
                    h = qualifier_hint(t)
                    if h not in unconfirmed:
                        unconfirmed.append(h)
                else:
                    h = signature_hint(t)
                    if h not in overloads:
                        overloads.append(h)
        shown_at = w["qualified_at"] if "(" in w["at"] and w.get("qualified_at") and w["qualified_at"] != w["at"] \
            else w["at"]
        if unconfirmed and not overloads:
            hint = f"{UNCONFIRMED_QUALIFIER} - {', '.join(unconfirmed)}"
        elif overloads and all(h.isdigit() for h in overloads):
            hint = f"{AMBIGUOUS_SIGNATURE} - {', '.join(overloads)}"
        elif overloads:
            hint = f"{OVERLOADED} - {', '.join(overloads)}"
        else:
            hint = "remove the line or name the trigger's line, method or signature"
        print(f"riskCensus: warning - {w['file']}:{w['line']} waives no trigger of the map ({w['class']} "
              f"{w['path']}:{shown_at}): {hint}")


def print_unchecked(triggers, census):
    """{class: triggers} of the classes of the map the census does not check, each printed with its number."""
    counts = {}
    for t in triggers:
        if t["class"] not in census:
            counts[t["class"]] = counts.get(t["class"], 0) + 1
    for cls in sorted(counts, key=CLASS_ORDER.get):
        print(f"riskCensus: {cls} not checked - {counts[cls]} trigger(s) of the map go to the card and the reviewer "
              f"(gauntlet/risks.md); risk.{cls}.census=on in gauntlet/config/risks.properties checks them")
    return counts


def outside_the_census(counts):
    """The line of the census report that names the classes of the map the census does not check."""
    if not counts:
        return ""
    items = ", ".join(f"`{cls}` — {counts[cls]}" for cls in sorted(counts, key=CLASS_ORDER.get))
    return f"\nВне переписи (раздел «Риски» карточки и вердикт ревьюера): {items}.\n"


def run_census(args, project, triggers, where, off=(), census=CENSUS_CLASSES, baseline=None):
    """The census of the map; baseline - the owner's list of the old code's debt, read at scope=all only."""
    waivers = read_waivers(args.waivers, project)
    print_off("riskCensus", off)
    unchecked = print_unchecked(triggers, census)
    checked = [t for t in triggers if t["class"] in census]
    shared, missing, parallel = read_notes(args.results or [])
    for why in missing:
        print(f"riskCensus: warning - the risk-* tests ran without the JaCoCo agent ({why}): no line counts as executed")
    rows = judge(checked, read_records(args.results or []), read_coverage(args.coverage), waivers,
                 shared) if checked else []
    shown = project.baseline_name()
    rows, stale = apply_baseline(rows, baseline or [], shown)
    if args.all and parallel:
        # a line closed by the work of another test is no debt of the old code's: no list from this run
        if os.path.exists(debt_path(args, project)):
            os.remove(debt_path(args, project))
    elif args.all:
        checked_classes = sorted(set(census) - {o["class"] for o in off}, key=CLASS_ORDER.get)
        write_debt(debt_path(args, project), project, rows, checked_classes, args.run)
    debt = sum(1 for _, verdict, _ in rows if verdict == "baseline")
    note = "" if baseline is None else (f"\nБазовый список `{shown}`: записей — {len(baseline)}, открытых триггеров карты "
                                        f"в нём — {debt}, закрыто или нет в коде — {len(stale)}.\n")
    if not checked:
        print_waivers(waivers, triggers)
        if baseline is not None:
            print_baseline(shown, project.prune_command(), baseline, rows, stale)
        print(f"riskCensus: nothing to check ({where})")
        empty = f"Триггеров классов переписи нет ({where}).\n" if unchecked else f"Карта рисков пуста ({where}).\n"
        write_report(args.report, empty + outside_the_census(unchecked) + note)
        return refuse_parallel(parallel)
    table = census_table(rows)
    print(table)
    write_report(args.report, table + "\n" + outside_the_census(unchecked) + note)
    print_waivers(waivers, triggers)
    if baseline is not None:
        print_baseline(shown, project.prune_command(), baseline, rows, stale)
    triggers = checked
    open_rows = [(t, detail) for t, verdict, detail in rows if verdict == "open"]
    classes = sorted({t["class"] for t in triggers}, key=CLASS_ORDER.get)
    by_waiver = sum(1 for _, verdict, _ in rows if verdict == "waiver")
    if not open_rows and parallel:
        return refuse_parallel(parallel)
    if not open_rows:
        closed = f"{len(triggers)} triggers" if baseline is None else f"{len(triggers) - debt} of {len(triggers)} triggers"
        print(f"riskCensus: OK - {closed} in {len(classes)} classes closed, {by_waiver} by a waiver" +
              (f", {debt} in the baseline {shown}" if baseline is not None else "") + f" ({where})")
        return 0
    hints = closures()
    outside = "" if baseline is None else f", outside the baseline {shown}"
    print(f"riskCensus: FAILED - {len(open_rows)} of {len(triggers)} triggers are not closed{outside} ({where}). Close "
          f"each with a passing test tagged @Tag(\"<class>\") (a Gherkin scenario: @<class>) that executes the trigger, "
          f"or with a waiver line <class> <path>:<line, method or signature> # <reason> in "
          f"{args.waivers or 'risk-waivers.txt'}:")
    for t, detail in open_rows:
        hint = hints.get(t["class"])
        print(f"  {t['class']} {t['path']}:{t['line']} {t['trigger']} - {detail}" +
              (f"; закрытие (gauntlet/risks.md): {hint}" if hint else ""))
    if args.all:
        if not baseline:
            print(f"riskCensus: the debt of the old code goes into the owner's baseline {shown}: "
                  f"{project.baseline_command()} after {RUN_ALL} (gauntlet/risks.md)")
        else:
            print(f"riskCensus: triggers outside {shown} are new debt: close each with a tagged test or a waiver with a "
                  f"reason; adding a trigger to the baseline is the owner's decision (gauntlet/risks.md)")
    refuse_parallel(parallel)
    return 1


def refuse_parallel(parallel):
    """5.2.2, contract 16.1: the census of tests that ran in parallel in a test JVM fails - the listener noted the switch
    in effect there (read_notes). 1 with it, 0 without."""
    for task, key in parallel:
        print(f"riskCensus: FAILED - the risk-* tests of {task} ran in parallel ({key}=true in the test JVM): the work of "
              f"one test closes another's line. The kit's -D sets it to false; _JAVA_OPTIONS or a doFirst of the project "
              f"put it back: leave riskTest and riskAcceptanceTest out of it.")
    return 1 if parallel else 0


def write_report(path, text):
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


# ------------------------------------------------------------------------------------------------ the baseline

BASELINE_SHAPES = ("three fields separated by a tab: <class> <path> <line text>, <class> <METHOD> <path pattern> or "
                   "risk-infra-errors handler <controller class>")
BASELINE_HEADER = """\
# The baseline of the old code (gauntlet/risks.md): what riskCensus and riskProbes leave open in a run over all the
# code. At scope=all both gates are red only outside it; at scope=changed it is not read: a changed line is a new
# trigger. The owner writes it: python3 gauntlet/tools/risk_map.py --baseline after
# ./gradlew riskCensus riskProbes -Pgauntlet.scope=all --continue. An entry is three fields separated by a tab:
#   <class> <path> <the trigger's line, blanks collapsed>   a trigger of riskCensus, without its line number
#   <class> <METHOD> <path pattern>                          an endpoint of riskProbes
#   risk-infra-errors handler <controller class>             the error handler probe of a controller
# A closed trigger leaves the list: the gates name the entries that are closed or gone, --baseline-prune drops them
# and --baseline writes the list anew.
"""
# 5.2.2: run= is the id of the Gradle run that wrote it (risks.gradle): the debt of riskCensus and the report of
# riskProbes are one run's only with the same id
DEBT_HEADER = re.compile(r"# (riskCensus|riskProbes) scope=(\S+) head=(\S+)(?: run=(\S+))? module=(.*)")
# the second line of the debt riskCensus leaves: the classes checked in that run over all the code
DEBT_CLASSES = re.compile(r"# classes=(.*)")
# comment lines of riskProbes debt naming excluded routes / handlers or a skipped HandlerProbe
DEBT_EXCLUDED = re.compile(r"# excluded=(.+)")
DEBT_HANDLER_SKIPPED = re.compile(r"# handlerProbe=skipped(?:\s*-.*)?")
# the second line of the debt riskProbes leaves when the kit skips the probe over all the code (risks.gradle)
DEBT_SKIPPED = re.compile(r"# riskProbes skipped - (.+)")


def baseline_entry(line, shown, project, build_rel=False):
    """An entry of the baseline or of a debt file, three fields separated by a tab - a path may hold a blank:
    ("trigger", (class, path, line text)) of riskCensus, or ("probe", "<class> <METHOD> <pattern>") and ("probe",
    "<class> handler <controller class>") of riskProbes, the key the probe matches its findings by."""
    parts = [part.strip() for part in line.split("\t")]
    if len(parts) != 3 or not all(parts):
        raise UsageError(f"{shown}: not an entry - {BASELINE_SHAPES}")
    cls, where, rest = parts
    if cls not in CLASS_ORDER:
        raise UsageError(f"{shown}: {cls}: no such class in gauntlet/risks.md")
    if where in HTTP_METHODS or where == "handler":
        if len(rest.split()) != 1:
            raise UsageError(f"{shown}: not an entry - {BASELINE_SHAPES}")
        return "probe", f"{cls} {where} {rest}"
    path = where if build_rel else build_relative(where, project)
    if not scanned(path):
        raise UsageError(f"{shown}: {where}: not a file risk_map.py scans (src/main/java/**/*.java, "
                         f"src/main/resources/**) - {BASELINE_SHAPES}")
    return "trigger", (cls, path, " ".join(rest.split()))


def entry_text(kind, key):
    """An entry as the output shows it, its fields separated by a blank."""
    return " ".join(key) if kind == "trigger" else key


def entry_line(kind, key):
    """An entry as a line of the baseline or of a debt file: its fields separated by a tab."""
    return "\t".join(key if kind == "trigger" else key.split(" ", 2))


def read_entries(path, shown, project, build_rel=False):
    """The entries of a baseline file in its order: [{kind, key, line}]; a # line and a blank one are comments."""
    entries = []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f.read().splitlines(), 1):
            if line.strip() and not line.lstrip().startswith("#"):
                kind, key = baseline_entry(line, f"{shown}:{n}", project, build_rel=build_rel)
                entries.append({"kind": kind, "key": key, "line": n})
    return entries


def read_baseline(project):
    """The owner's baseline of the build, or None without the file."""
    path = project.baseline_path()
    return read_entries(path, project.baseline_name(), project) if os.path.isfile(path) else None


def apply_baseline(rows, entries, shown):
    """The open rows of the census whose trigger the baseline names (class, path and line text; an entry names one
    trigger) become debt of the old code; the trigger entries left name a trigger that is closed or gone."""
    left = {}
    for e in entries:
        if e["kind"] == "trigger":
            left.setdefault(e["key"], []).append(e)
    judged = []
    for t, verdict, detail in rows:
        names = left.get((t["class"], t["path"], t["text"])) if verdict == "open" else None
        if names:
            judged.append((t, "baseline", f"{shown}:{names.pop(0)['line']}"))
        else:
            judged.append((t, verdict, detail))
    return judged, sorted((e for found in left.values() for e in found), key=lambda e: e["line"])


def print_baseline(shown, command, entries, rows, stale):
    """The size of the baseline and each trigger entry that names no open trigger of the map; command - the owner's
    command that drops closed or gone entries."""
    probes = sum(1 for e in entries if e["kind"] == "probe")
    debt = sum(1 for _, verdict, _ in rows if verdict == "baseline")
    print(f"riskCensus: baseline {shown} - {len(entries)} entries ({len(entries) - probes} triggers, {probes} of "
          f"riskProbes): {debt} open triggers of the map in it, {len(stale)} closed or gone")
    for e in stale:
        print(f"riskCensus: warning - {shown}:{e['line']} names no open trigger of the map ({entry_text(e['kind'], e['key'])})"
              f": closed or gone - the owner drops closed entries with {command}")


def head_of(project):
    sha = git(project.root, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
    return sha.strip() if sha else "none"


def debt_path(args, project):
    """Where riskCensus over all the code leaves its open triggers: next to its report, else build/gauntlet/risk."""
    if args.report:
        return os.path.join(os.path.dirname(os.path.abspath(args.report)), DEBT)
    return os.path.join(project.dir, "build", "gauntlet", "risk", DEBT)


def write_debt(path, project, rows, classes=None, run=None):
    """The open triggers of a run over all the code, the baseline's included, for --baseline and --baseline-prune;
    run - the id of the Gradle run (--run)."""
    lines = [f"# riskCensus scope=all head={head_of(project)}{f' run={run}' if run else ''} module={project.module}"]
    if classes is not None:
        lines.append(f"# classes={','.join(sorted(classes, key=CLASS_ORDER.get))}")
    lines += [entry_line("trigger", (t["class"], t["path"], t["text"])) for t, verdict, _ in rows
              if verdict in ("open", "baseline")]
    write_report(path, "".join(line + "\n" for line in lines))


def read_debt(path, project, head):
    """The entries of a debt file of a run over all the code at this HEAD of this build."""
    shown = os.path.relpath(os.path.abspath(path), project.root).replace(os.sep, "/")
    with open(path, encoding="utf-8") as f:
        first = (f.readline() or "").rstrip("\r\n")
    m = DEBT_HEADER.fullmatch(first)
    if not m or m.group(2) != "all" or m.group(5) != project.module:
        raise UsageError(f"{shown}: not the debt of a run over all the code of this build - {RUN_ALL} first")
    if m.group(3) != head:
        raise UsageError(f"{shown}: written at {m.group(3)[:12]}, HEAD is {head[:12]} - {RUN_ALL} first")
    return read_entries(path, shown, project, build_rel=True)


def debt_gate(path):
    """The gate that wrote a debt file, riskCensus or riskProbes: its first line, which read_debt checked."""
    with open(path, encoding="utf-8") as f:
        return DEBT_HEADER.fullmatch((f.readline() or "").rstrip("\r\n")).group(1)


def debt_run(path):
    """The id of the Gradle run that wrote a debt file (None: the file names none)."""
    with open(path, encoding="utf-8") as f:
        return DEBT_HEADER.fullmatch((f.readline() or "").rstrip("\r\n")).group(4)


def debt_classes(path, shown):
    """The set of classes checked by the riskCensus run that left this debt, or None if the header has none."""
    with open(path, encoding="utf-8") as f:
        f.readline()
        second = (f.readline() or "").rstrip("\r\n")
    m = DEBT_CLASSES.fullmatch(second)
    if not m:
        return None
    names = [c.strip() for c in m.group(1).split(",") if c.strip()]
    unknown = [c for c in names if c not in CLASS_ORDER]
    if unknown:
        raise UsageError(f"{shown}: unknown class in # classes=: {', '.join(unknown)}")
    return set(names)


def debt_skipped(path):
    """Why the kit skipped riskProbes in the run over all the code that left this debt, or None: its second line."""
    with open(path, encoding="utf-8") as f:
        f.readline()
        m = DEBT_SKIPPED.fullmatch((f.readline() or "").strip())
    return m.group(1) if m else None


def probe_unchecked(path):
    """(excluded_units, handler_skipped) read from comment metadata of a riskProbes debt file."""
    units, handler_skipped = set(), False
    with open(path, encoding="utf-8") as f:
        for line in f.read().splitlines()[1:]:
            stripped = line.rstrip("\r\n")
            if not stripped.startswith("#"):
                continue
            m = DEBT_EXCLUDED.fullmatch(stripped)
            if m:
                units.add(m.group(1).strip())
            elif DEBT_HANDLER_SKIPPED.fullmatch(stripped):
                handler_skipped = True
    return units, handler_skipped


def current_probe_exclusions(project):
    """The route units ('METHOD /path') currently excluded in project.risks (risk.probe.exclude.*)."""
    units = set()
    for key in sorted(project.risks):
        if not re.fullmatch(r"risk\.probe\.exclude\.(.+)", key):
            continue
        m = re.fullmatch(r"([A-Za-z]+)\s+(\S+)\s*#\s*(\S.*)", project.risks[key].strip())
        if m:
            units.add(f"{m.group(1).upper()} {m.group(2)}")
    return units


def leading_comments(path, project):
    """The comment lines at the top of the owner's file, kept when --baseline writes it anew; a new file gets the
    header, whose command names the module of a monorepo build."""
    header = BASELINE_HEADER.replace("python3 gauntlet/tools/risk_map.py --baseline", project.baseline_command(), 1)
    if not os.path.isfile(path):
        return header
    kept = []
    with open(path, encoding="utf-8") as f:
        for line in f.read().splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                break
            kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    return "".join(line + "\n" for line in kept) if kept else header


def owner_debt(args, project, head, effect):
    """The entries of the debt files of a run over all the code at this HEAD - build/gauntlet/risk/risk-debt.txt of
    riskCensus, which must be there, and build/gauntlet/risk/probe/report/risk-debt.txt of riskProbes, or --debt FILE -
    with the gates whose findings they hold, the classes checked by riskCensus, and excluded/unchecked riskProbes units."""
    risk = os.path.join(project.dir, "build", "gauntlet", "risk")
    files = args.debt or [os.path.join(risk, DEBT), os.path.join(risk, "probe", "report", DEBT)]
    entries, gates, saved_classes, missing_classes = [], set(), None, None
    excluded_units, handler_skipped = set(), False
    for i, path in enumerate(files):
        if os.path.isfile(path):
            shown = os.path.relpath(os.path.abspath(path), project.root).replace(os.sep, "/")
            entries += read_debt(path, project, head)
            skipped = debt_skipped(path)
            if skipped:
                print(f"risk_map: riskProbes skipped over all the code at this HEAD - {skipped}: {effect}")
            else:
                gate = debt_gate(path)
                gates.add(gate)
                if gate == "riskCensus":
                    cls = debt_classes(path, shown)
                    if cls is None:
                        missing_classes = missing_classes or shown
                    else:
                        saved_classes = cls if saved_classes is None else (saved_classes | cls)
                elif gate == "riskProbes":
                    units, h_skip = probe_unchecked(path)
                    excluded_units |= units
                    handler_skipped = handler_skipped or h_skip
        elif args.debt or i == 0:
            raise UsageError(f"{path}: no such file - {RUN_ALL} first")
        else:
            print(f"risk_map: warning - no {os.path.relpath(path, project.dir)}: riskProbes did not run over all the "
                  f"code at this HEAD (left out of the run or failed before the probe) - {effect}")
    return entries, gates, (None if missing_classes else saved_classes), missing_classes, excluded_units, handler_skipped


PROBE_BASE_HINT = ("read the output of riskProbes: \"riskProbes: the probe test failed before the probe\" - set "
                   "risk.probe.base in gauntlet/config/risks.properties to the Spring Boot base test class or test "
                   "annotation of the project's tests, or (the owner's decision) risk.probes=off with "
                   "risk.probes.reason=<why>; then " + RUN_ALL + " again (gauntlet/INSTALL.md)")


def same_run_probes(args, project, head):
    """5.2.2: --baseline takes riskProbes of the same Gradle run as riskCensus: its report over all the code, or the
    kit's skip of the probe. Without one - the probe test failed before the probe, or riskProbes was left out - the
    list would lose the debt of the endpoints without a word. The headers of every debt file chosen decide, given with
    --debt or not (contract 14.6): one run (run=), one HEAD and one module for the census and the probe; the census
    always, and a run= that is not empty (16.6) - a debt file of risk_map.py without --run is no Gradle run."""
    risk = os.path.join(project.dir, "build", "gauntlet", "risk")
    files = args.debt or [os.path.join(risk, DEBT), os.path.join(risk, "probe", "report", DEBT)]
    headers = []
    for path in files:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                match = DEBT_HEADER.fullmatch((f.readline() or "").rstrip("\r\n"))
            if match:
                headers.append((os.path.relpath(os.path.abspath(path), project.root).replace(os.sep, "/"), match))
    probes = [shown for shown, m in headers if m.group(1) == "riskProbes"]
    if not probes:
        shown = "--debt" if args.debt else os.path.relpath(files[1], project.root).replace(os.sep, "/")
        raise UsageError(f"{shown}: no report of riskProbes over all the code - {PROBE_BASE_HINT}")
    if not any(m.group(1) == "riskCensus" for _, m in headers):
        # 5.2.2 (contract 15.6, 16.6): the probe alone is no list, whatever file holds it
        if not args.debt and not os.path.isfile(files[0]):
            raise UsageError(f"{files[0]}: no such file - {RUN_ALL} first")
        shown = "--debt" if args.debt else os.path.relpath(files[0], project.root).replace(os.sep, "/")
        raise UsageError(f"{shown}: no debt of riskCensus over all the code - {RUN_ALL} first")
    if any(m.group(3) != head for _, m in headers):
        return                                  # read_debt names the file written at another HEAD
    if any(not m.group(4) for _, m in headers):
        raise UsageError(f"{next(shown for shown, m in headers if not m.group(4))}: no Gradle run (run=) in its header - "
                         f"the list takes riskCensus and riskProbes of one Gradle run: {RUN_ALL}")
    if len({(m.group(4), m.group(5)) for _, m in headers}) > 1:
        raise UsageError(f"{probes[0]}: of another Gradle run than the debt of riskCensus (a report or a skip left by an "
                         f"earlier run) - {RUN_ALL} first")


def run_baseline(args, project):
    """--baseline: the owner's list from the debt files of a run over all the code at the current HEAD."""
    head = head_of(project)
    same_run_probes(args, project, head)
    entries, _, _, _, _, _ = owner_debt(args, project, head, "the list gets no entry of riskProbes")
    lines = sorted((entry_line(e["kind"], e["key"]) for e in entries),
                   key=lambda s: (CLASS_ORDER[s.split("\t")[0]], s))
    target = project.baseline_path()
    text = leading_comments(target, project) + "".join(line + "\n" for line in lines)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target + ".tmp", "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(target + ".tmp", target)
    probes = sum(1 for e in entries if e["kind"] == "probe")
    print(f"risk_map: baseline {project.baseline_name()} - {len(lines)} entries: {len(lines) - probes} triggers of "
          f"riskCensus, {probes} of riskProbes (head {head[:12]})")
    return 0


def run_baseline_prune(args, project):
    """--baseline-prune: the owner's list without the entries that a run over all the code at the current HEAD closed
    - by a tagged test or a waiver - or no longer has in the map. It adds no entry and keeps every other line of the
    file. A trigger entry is judged when the saved census run checked its class, an entry of riskProbes when the probe
    ran over all the code at this HEAD and did not exclude or skip it: the others stay."""
    target, shown = project.baseline_path(), project.baseline_name()
    if not os.path.isfile(target):
        raise UsageError(f"{shown}: no such file - the owner writes it with {project.baseline_command()}")
    head = head_of(project)
    debt, gates, saved_classes, missing_classes, excluded_units, handler_skipped = owner_debt(
        args, project, head, "the entries of riskProbes stay"
    )
    if "riskCensus" not in gates:
        raise UsageError(f"--debt: no debt of riskCensus over all the code at this HEAD - {RUN_ALL} first")
    if saved_classes is None:
        raise UsageError(f"{missing_classes}: missing checked classes (# classes=...) - {RUN_ALL} first")
    census = saved_classes & (project.census_classes() - set(project.off_classes()))
    excluded_units = excluded_units | current_probe_exclusions(project)
    still_open = collections.Counter((e["kind"], e["key"]) for e in debt)
    entries = read_entries(target, shown, project)
    dropped, unchecked, kept_probes = [], set(), set()
    for e in entries:
        key = (e["kind"], e["key"])
        if e["kind"] == "trigger" and e["key"][0] not in census:
            unchecked.add(e["key"][0])
        elif e["kind"] == "probe" and "riskProbes" not in gates:
            continue
        elif e["kind"] == "probe" and (
            e["key"].split(" ", 1)[1] in excluded_units
            or (handler_skipped and e["key"].split(" ", 1)[1].startswith("handler "))
        ):
            kept_probes.add(e["key"].split(" ", 1)[1])
        elif still_open[key]:
            still_open[key] -= 1
        else:
            dropped.append(e)
    for e in dropped:
        print(f"risk_map: drops {shown}:{e['line']} ({entry_text(e['kind'], e['key'])}) - closed or gone")
    if unchecked:
        print(f"risk_map: the entries of {', '.join(sorted(unchecked, key=CLASS_ORDER.get))} stay - the census does "
              f"not check the class")
    if kept_probes:
        print(f"risk_map: the entries of {', '.join(sorted(kept_probes))} stay - excluded or not probed in riskProbes")
    if dropped:
        lines = {e["line"] for e in dropped}
        with open(target, encoding="utf-8", newline="") as f:
            kept = [line for n, line in enumerate(f.read().splitlines(keepends=True), 1) if n not in lines]
        with open(target + ".tmp", "w", encoding="utf-8", newline="") as f:
            f.write("".join(kept))
        os.replace(target + ".tmp", target)
    print(f"risk_map: baseline {shown} - {len(dropped)} entries dropped, {len(entries) - len(dropped)} kept "
          f"(head {head[:12]})")
    return 0


# ------------------------------------------------------------------------------------------------ the metric

JUNIT_TAG = re.compile(r'@Tag\s*\(\s*(?:value\s*=\s*)?"(risk-[a-z-]+)"\s*\)')
GHERKIN_TAG = re.compile(r"(?<!\S)@(risk-[a-z-]+)(?!\S)")
TESTS_ROOT = "src/test/"
FEATURES_ROOT = "src/acceptanceTest/"
METRIC_LABEL = "Закрыто до ревью, по меткам и отказам"


def commit_of_root(root, rev, option):
    sha = git(root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False)
    if not sha:
        raise UsageError(f"{option} {rev}: no such commit")
    return sha.strip()


def commit_of(project, rev, option):
    return commit_of_root(project.root, rev, option)


def is_ancestor(project, older, newer):
    return subprocess.run(["git", "-C", project.root, "merge-base", "--is-ancestor", older, newer],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def tags_at(project, commit):
    """{class: [test files]} at the commit: @Tag("risk-…") outside comments in the Java of src/test and the @risk-…
    tag lines of the features of src/acceptanceTest - what riskTest and riskAcceptanceTest select."""
    roots = [project.repo_path(TESTS_ROOT.rstrip("/")), project.repo_path(FEATURES_ROOT.rstrip("/"))]
    out = git(project.root, "ls-tree", "-r", "-z", "--name-only", commit, "--", *roots) or ""
    tree, found = Tree(project, commit), {}
    for rel in sorted(project.rel(path) for path in out.split("\0") if path):
        text = tree.read(rel) or ""
        if rel.startswith(TESTS_ROOT) and rel.endswith(".java"):
            code, _ = mask_java(text)
            tags = {m.group(1) for m in JUNIT_TAG.finditer(text) if code[m.start()] == "@"}
        elif rel.startswith(FEATURES_ROOT) and rel.endswith(".feature"):
            tags = {tag for line in text.splitlines() if line.lstrip().startswith("@")
                    for tag in GHERKIN_TAG.findall(line)}
        else:
            continue
        for tag in sorted(tags & set(CLASS_ORDER)):
            found.setdefault(tag, []).append(rel)
    return found


REJECTED_LINE = re.compile(r"^(\S+)\s+(" + WAIVER_PATH + r"):(" + WAIVER_AT + r")$")


def rejected_waivers(values, project):
    """--rejected "<class> <path>:<line, method or signature>": [(class, path)] of the waivers the reviewer
    rejected."""
    rejected = []
    for value in values or []:
        m = REJECTED_LINE.match(value.strip())
        if not m or m.group(1) not in CLASS_ORDER:
            raise UsageError(f"--rejected {value!r}: <class> <path>:<line, method or signature>, a class of "
                             f"gauntlet/risks.md")
        rejected.append((m.group(1), build_relative(m.group(2), project)))
    return rejected


def lexical_repo_path(path, root):
    """Map path to a POSIX path relative to git root without following symlinks inside root (ancestors above root
    may be symlinks, e.g. /tmp -> /private/tmp). Returns None if path lies outside root."""
    abspath = os.path.abspath(path)
    drive, rest = os.path.splitdrive(abspath)
    parts = [p for p in rest.replace("\\", "/").split("/") if p]
    prefix = drive + os.sep
    if os.path.realpath(prefix) == root:
        rel_parts = parts
    else:
        rel_parts = None
        cur = prefix
        for idx, part in enumerate(parts):
            cur = os.path.join(cur, part)
            if os.path.realpath(cur) == root:
                rel_parts = parts[idx + 1:]
                break
    if not rel_parts:
        return None
    norm = posixpath.normpath("/".join(rel_parts))
    if norm in (".", "..") or norm.startswith("../") or norm.startswith("/"):
        return None
    return norm


def read_git_file_following_links(root, commit, repo_rel, max_links=40):
    """Read a regular file from a git commit, following tracked symlinks (mode 120000) strictly inside the repository."""
    path = posixpath.normpath(repo_rel)
    if not path or path in (".", "..") or path.startswith("../") or path.startswith("/"):
        return None
    links = 0
    while True:
        segments = path.split("/")
        restarted = False
        for i in range(len(segments)):
            prefix = "/".join(segments[:i + 1])
            out = git(root, "ls-tree", "-z", commit, "--", prefix, check=False)
            if not out:
                return None
            entry = None
            for record in out.split("\0"):
                if not record or "\t" not in record:
                    continue
                meta, name = record.split("\t", 1)
                if name == prefix:
                    entry = meta.split()
                    break
            if not entry or len(entry) != 3:
                return None
            mode, obj_type, oid = entry
            if mode == "120000":
                links += 1
                if links > max_links:
                    return None
                target = git(root, "cat-file", "blob", oid, check=False)
                if not target:
                    return None
                target_slashed = target.replace("\\", "/")
                if os.path.isabs(target) or os.path.isabs(target_slashed) or re.match(r"^[A-Za-z]:", target):
                    return None
                parent = "/".join(segments[:i])
                rest = segments[i + 1:]
                joined = posixpath.join(parent, target_slashed, *rest) if parent else posixpath.join(target_slashed,
                                                                                                     *rest)
                path = posixpath.normpath(joined)
                if not path or path in (".", "..") or path.startswith("../") or path.startswith("/"):
                    return None
                restarted = True
                break
            if i < len(segments) - 1:
                if obj_type != "tree":
                    return None
            else:
                if obj_type != "blob":
                    return None
                raw = git(root, "cat-file", "blob", oid, check=False)
                return None if raw is None else raw.replace("\r\n", "\n")
        if not restarted:
            return None


def resolve_metric_waivers(args, project, waivers_setting):
    """(repo_rel or None, shown) of the waivers file to read from --first: resolved lexically inside the repository."""
    if args.waivers:
        rel = lexical_repo_path(args.waivers, project.root)
        if not rel:
            return None, args.waivers
        shown = project.rel(rel) if (not project.module or rel.startswith(project.module + "/")) else rel
        return rel, shown
    setting = (waivers_setting or "risk-waivers.txt").strip()
    slashed = setting.replace("\\", "/")
    if not slashed or os.path.isabs(setting) or os.path.isabs(slashed) or re.match(r"^[A-Za-z]:", setting):
        return None, setting or "risk-waivers.txt"
    norm = posixpath.normpath(posixpath.join(project.module or ".", slashed))
    if norm in (".", "..") or norm.startswith("../") or norm.startswith("/"):
        return None, setting
    shown = project.rel(norm) if (not project.module or norm.startswith(project.module + "/")) else norm
    return norm, shown


def run_metric(args):
    cwd = os.path.abspath(os.getcwd())
    top = git(cwd, "rev-parse", "--show-toplevel", check=False)
    if top is None:
        raise UsageError("not inside a git repository")
    root = os.path.realpath(top.strip())
    head = commit_of_root(root, args.head or "HEAD", "--head")
    project = writes_under_build(args, Project(args.module, cwd=cwd, commit=head))
    if not args.first:
        raise UsageError("--metric needs --first <the head of the branch at its first push>")
    rejected = rejected_waivers(args.rejected, project)
    first = commit_of(project, args.first, "--first")
    waivers_setting = project.at(first).settings.get("risk.waivers")
    ref = args.base or project.settings.get("baseRef") or "origin/main"
    base = merge_base(project, ref, head)
    if not is_ancestor(project, first, head):
        raise UsageError(f"--first {args.first}: not an ancestor of --head {args.head or 'HEAD'}")
    if not is_ancestor(project, base, first):
        raise UsageError(f"--first {args.first}: the merge base {base[:12]} with {ref} is not its ancestor")
    triggers, _, _, off = build_map(project, base=base, head=head)
    print_off("risk_map", off)
    print(f"risk_map: metric - the map of {base[:12]}..{head[:12]} against the first push {first[:12]}")
    classes = sorted({t["class"] for t in triggers}, key=CLASS_ORDER.get)
    if not classes:
        print(f"{METRIC_LABEL}: карта рисков пуста.")
        return 0
    tags = tags_at(project, first)
    repo_rel, shown = resolve_metric_waivers(args, project, waivers_setting)
    text = read_git_file_following_links(project.root, first, repo_rel) if repo_rel else None
    at_first = parse_waivers(text or "", shown, project, strict=False)
    closed = 0
    for cls in classes:
        paths = {t["path"] for t in triggers if t["class"] == cls}
        waivers = [w for w in at_first if w["class"] == cls and w["path"] in paths]
        kept = [w for w in waivers if (w["class"], w["path"]) not in rejected]
        if tags.get(cls):
            closed += 1
            print(f"  {cls} closed - tagged tests: {', '.join(tags[cls][:3])}" +
                  (f" and {len(tags[cls]) - 3} more" if len(tags[cls]) > 3 else ""))
        elif kept:
            closed += 1
            w = kept[0]
            print(f"  {cls} closed - a waiver: {cls} {w['path']}:{w['at']} # {w['reason']} ({shown}:{w['line']})")
        elif waivers:
            print(f"  {cls} open - the reviewer rejected its waiver ({cls} {waivers[0]['path']}:{waivers[0]['at']})")
        else:
            print(f"  {cls} open - no test tagged {cls} and no waiver of its triggers at the first push")
    share = (closed * 100 + len(classes) // 2) // len(classes)
    print(f"{METRIC_LABEL}: {closed} из {len(classes)} классов карты ({share} %).")
    return 0


def run_map(args, project):
    census = project.census_classes()
    baseline = read_baseline(project) if args.all else None
    base = None
    if not args.all:
        ref = args.base or project.settings.get("baseRef") or "origin/main"
        base = merge_base(project, ref)
    triggers, scope, probe, off = build_map(project, base=base, everything=args.all)
    where = "all the code" if args.all else f"changed since {base[:12]}"
    probe["baseline"] = [{"entry": e["key"], "line": e["line"]} for e in baseline or [] if e["kind"] == "probe"]
    probe["baselineFile"] = project.baseline_name() if baseline is not None else None
    probe["baselineCommand"] = project.prune_command() if baseline is not None else None
    out = args.out or os.path.join(project.dir, "build", "gauntlet", "risk-map.json")
    write_json(out, {"base": base, "scope": "all" if args.all else "changed", "where": where, "module": project.module,
                     "head": head_of(project), "triggers": triggers, "probe": probe, "off": off})
    if args.declarations:
        os.makedirs(os.path.dirname(os.path.abspath(args.declarations)), exist_ok=True)
        with open(args.declarations, "w", encoding="utf-8", newline="\n") as f:
            f.write("".join(line + "\n" for line in scope))
    if args.census:
        return run_census(args, project, triggers, where, off, census, baseline)
    print_off("risk_map", off)
    if not triggers:
        print(f"risk_map: nothing to check ({where})")
        return 0
    print(markdown(triggers))
    classes = sorted({t["class"] for t in triggers}, key=CLASS_ORDER.get)
    print(f"risk_map: {len(triggers)} triggers in {len(classes)} classes ({where}): {', '.join(classes)}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 allow_abbrev=False)
    ap.add_argument("--base", help="the ref the change is measured from (default: baseRef of gauntlet.properties)")
    ap.add_argument("--all", action="store_true", help="all the code instead of the change")
    ap.add_argument("--module", help="the build directory under the repository root (default: the current one)")
    ap.add_argument("--out", help="where the JSON map goes (default: build/gauntlet/risk-map.json of the build)")
    ap.add_argument("--declarations", help="where the probe scope goes (riskProbes)")
    ap.add_argument("--census", action="store_true", help="riskCensus: judge the map against the risk-* tests run")
    ap.add_argument("--results", action="append", help="--census: a directory of the risk-* test records (repeatable)")
    ap.add_argument("--coverage", help="--census: the directory of the JaCoCo XML reports per risk class (riskCoverage)")
    ap.add_argument("--waivers", help="--census: the waivers file (risk.waivers of gauntlet.properties)")
    ap.add_argument("--report", help="--census: where the census table goes (Markdown, for the PR description)")
    ap.add_argument("--metric", action="store_true", help="the share of the classes of the final map closed at the "
                    "first push, by tags and waivers")
    ap.add_argument("--first", help="--metric: the head of the branch at its first push")
    ap.add_argument("--head", help="--metric: the final head (default: HEAD)")
    ap.add_argument("--rejected", action="append", help="--metric: a waiver the reviewer rejected, "
                    "\"<class> <path>:<line, method or signature>\" (repeatable)")
    ap.add_argument("--baseline", action="store_true", help="the owner writes gauntlet/config/risk-baseline.txt from "
                    "the debt of a run over all the code at HEAD")
    ap.add_argument("--baseline-prune", action="store_true", help="the owner drops the entries of the baseline that "
                    "the run over all the code at HEAD closed or no longer has; it adds none")
    ap.add_argument("--debt", action="append", help="--baseline, --baseline-prune: a debt file of riskCensus or "
                    "riskProbes (repeatable; default: both of build/gauntlet/risk)")
    ap.add_argument("--run", help="--census: the id of the Gradle run, written into the debt of a run over all the code "
                    "(risks.gradle)")
    args = ap.parse_args(argv)
    try:
        return run(args)
    except NoBuild as e:
        print(f"risk_map: {e.explain(sys.argv[1:] if argv is None else argv)}", file=sys.stderr)
        return 2
    except UsageError as e:
        print(f"risk_map: {e}", file=sys.stderr)
        return 2


def run(args):
    """The mode the options name."""
    if args.all and args.base:
        raise UsageError("--all and --base exclude each other")
    if args.baseline and (args.all or args.base or args.census or args.metric):
        raise UsageError("--baseline writes the list from the debt files of a run over all the code: without --all, "
                         "--base, --census and --metric")
    if args.baseline_prune and (args.baseline or args.all or args.base or args.census or args.metric):
        raise UsageError("--baseline-prune judges the list by the debt files of a run over all the code: without "
                         "--baseline, --all, --base, --census and --metric")
    if args.debt and not (args.baseline or args.baseline_prune):
        raise UsageError("--debt goes with --baseline or --baseline-prune")
    if args.run and not args.census:
        raise UsageError("--run goes with --census")
    if args.baseline:
        return run_baseline(args, writes_under_build(args, Project(args.module)))
    if args.baseline_prune:
        return run_baseline_prune(args, writes_under_build(args, Project(args.module)))
    if args.metric and (args.all or args.census):
        raise UsageError("--metric judges the change of a branch: without --all and --census")
    if not args.metric and (args.first or args.head or args.rejected):
        raise UsageError("--first, --head and --rejected go with --metric")
    if args.metric:
        return run_metric(args)
    return run_map(args, writes_under_build(args, Project(args.module)))


WRITTEN = ("out", "report", "declarations")


def writes_under_build(args, project):
    """The project, once --out, --report and --declarations lie under build/ of the build: the path as the system
    resolves it, links included, so that no option of the script rewrites a file of the kit, of the owner or of an
    agent (gauntlet/config/, .claude/). build/ is meant literally - the risk gates refuse a build whose Gradle
    buildDirectory is another one."""
    build = os.path.join(os.path.realpath(project.dir), "build")
    shown = os.path.relpath(build, project.root).replace(os.sep, "/")
    for option in WRITTEN:
        path = getattr(args, option)
        if not path:
            continue
        real = os.path.realpath(path)
        if not real.startswith(build + os.sep):
            link = "" if real == os.path.abspath(path) else f", which leads to {real}"
            raise UsageError(f"--{option} {path}{link}: outside {shown}/ of the build - the script writes under build/ "
                             f"only (gauntlet/risks.md, \"Ограничения\")")
    return project


if __name__ == "__main__":
    sys.exit(main())
