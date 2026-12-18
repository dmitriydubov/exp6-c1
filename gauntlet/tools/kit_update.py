#!/usr/bin/env python3
"""Updates an installed gauntlet kit to a new revision without overwriting what the project made its own.

Two steps, run from the new bundle unpacked into a temporary directory outside the repository:

    python3 <tmp>/new/gauntlet/tools/kit_update.py --stage <tmp>/stage --old <unpacked bundle of the installed
        revision> --new <tmp>/new --project <repository>
    python3 <tmp>/new/gauntlet/tools/kit_update.py --apply <tmp>/stage --project <repository>

Instead of --old, --kit-repo <clone of gauntlet-developer> finds the installed bundle by the revision and SHA-256 that
install.sh recorded in .claude/.gauntlet-manifest.json (an install of 5.0 or later; for 4.x pass --old).

--stage writes the whole update into the stage directory and changes nothing in the project. For every file of the
new bundle:
- .claude/settings.json and .claude/agents/* are staged as gauntlet/claude/..., .github/workflows/* as gauntlet/ci/...,
  where install.sh takes them from; the root CLAUDE.md of the bundle is a template and is not staged (install.sh
  edits the project's import line). install.sh merges settings.json itself. A role or workflow of the project is
  compared with the old bundle like a file under gauntlet/: equal - the stock version; changed by the project - merged
  three ways into the staged file. Either way --apply records the project's version as known in
  .claude/.gauntlet-manifest.json, so install.sh replaces it in place instead of writing *.gauntlet.new;
- a file under gauntlet/ that equals the file of the old bundle is replaced; one the project changed is merged three
  ways (base: the old bundle, ours: the project, theirs: the new bundle). Before the merge the files a revision
  renamed are renamed in the text of the base and of the project, so a line that differs only in that name merges;
- a conflict is staged with git's conflict markers and listed: resolve the markers in the stage directory;
- project files are never written: gauntlet/config/<module>/** and an existing gauntlet/RULES.md. A section of the
  new rules template the project's rules file lacks (5.0 has no «Классы риска») or whose template lines changed from
  the installed revision is named by --stage with the lines of the new template to copy by hand.
--apply refuses while a marker is left or a project file changed since --stage, and otherwise moves the stage into the
project. Files of the old bundle that the new one no longer has are listed for the owner, not deleted.
Needs Python 3 and git (git merge-file).
"""
import argparse
import difflib
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile

# a file of the new revision -> the name the same file had in the old one (5.0: the process file of 4.x)
RENAMED = {"gauntlet/PROCESS.md": "gauntlet/CLAUDE.md"}
RULES = "gauntlet/RULES.md"
NEVER_WRITTEN = (RULES,)
# a section heading of the rules file: its number is dropped, sections are matched by name
SECTION = re.compile(r"^## +(?:\d+\. +)?(.+?)\s*$")
# files install.sh puts outside gauntlet/ and refreshes only when it knows the installed version (its manifest)
MANAGED = (".claude/agents/", ".github/workflows/")
MANIFEST = ".claude/.gauntlet-manifest.json"
PLAN = "plan.json"
FILES = "files"
MARKER = re.compile(rb"^(?:<{7}|>{7}|\|{7})(?: |$)|^={7}$", re.M)


def files(root):
    found = []
    for d, dirs, names in os.walk(root):
        dirs[:] = [n for n in dirs if n != "__pycache__"]
        for n in names:
            found.append(os.path.relpath(os.path.join(d, n), root).replace(os.sep, "/"))
    return sorted(found)


def read(root, rel):
    path = os.path.join(root, rel)
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return f.read()


def sha(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def target_of(rel):
    """Where a file of the bundle lands in the project before install.sh, or None for a file the update skips."""
    if rel.startswith(".claude/"):
        return "gauntlet/claude/" + rel[len(".claude/"):]
    if rel.startswith(".github/workflows/"):
        return "gauntlet/ci/" + rel[len(".github/workflows/"):]
    if rel.startswith("gauntlet/"):
        return rel
    return None                                  # the root CLAUDE.md template


def module_overlay(rel):
    parts = rel.split("/")
    return len(parts) > 3 and parts[:2] == ["gauntlet", "config"]


def through_link(project, rel):
    """True when rel or a directory on its way lies behind a symbolic link inside the project."""
    path = project
    for part in rel.split("/"):
        path = os.path.join(path, part)
        if os.path.islink(path):
            return True
    return False


def heading(line):
    """The name of the section a heading line of the rules file opens, or None."""
    m = SECTION.match(line)
    return m.group(1) if m else None


def item_of(lines, n):
    """(first, last) line of the list item or paragraph that holds line n: its continuation lines are indented."""
    first, last = n, n
    while first > 1 and lines[first - 1].startswith(" ") and lines[first - 2].strip():
        first -= 1
    while last < len(lines) and lines[last].startswith(" ") and lines[last].strip():
        last += 1
    return first, last


def missing_sections(ours, template):
    """The sections of the rules template the project's rules file lacks, by name: [(name, first line, last line,
    [(first, last, section) of each item of another section that names it])], lines of the template."""
    have = {heading(line) for line in ours.splitlines()}
    lines = template.splitlines()
    heads = [(n, heading(line)) for n, line in enumerate(lines, 1) if heading(line)]
    found = []
    for k, (start, name) in enumerate(heads):
        if name in have:
            continue
        end = heads[k + 1][0] - 1 if k + 1 < len(heads) else len(lines)
        while end > start and not lines[end - 1].strip():
            end -= 1
        refs = []
        for n, line in enumerate(lines, 1):
            if f"«{name}»" in line and not start <= n <= end:
                first, last = item_of(lines, n)
                ref = (first, last, next((h for at, h in reversed(heads) if at < first), None))
                if ref not in refs:
                    refs.append(ref)
        found.append((name, start, end, refs))
    return found


def lines_of(first, last):
    return f"line {first}" if first == last else f"lines {first}-{last}"


def parse_sections(text):
    """Returns (lines, [(name, start, end, body_start, body_lines)]) for each ## section (1-based)."""
    lines = text.splitlines()
    heads = [(n, heading(line)) for n, line in enumerate(lines, 1) if heading(line)]
    sections = []
    for k, (start, name) in enumerate(heads):
        end = heads[k + 1][0] - 1 if k + 1 < len(heads) else len(lines)
        while end > start and not lines[end - 1].strip():
            end -= 1
        sections.append((name, start, end, start + 1, lines[start:end]))
    return lines, sections


def _norm_block(lines):
    return " ".join(" ".join(lines).split())


def changed_sections(ours, old_template, new_template, skip_refs=None):
    """Sections present in ours, old_template and new_template whose template lines changed between old and new and
    whose updated items are not yet in ours: [(name, [(first, last, snippet), ...])]."""
    _, ours_secs = parse_sections(ours)
    old_lines, old_secs = parse_sections(old_template)
    new_lines, new_secs = parse_sections(new_template)
    ours_by_name = {name: body for name, _, _, _, body in ours_secs}
    old_by_name = {name: (body_start, body) for name, _, _, body_start, body in old_secs}
    skip_refs = skip_refs or set()
    found = []
    for name, _, _, body_start, new_body in new_secs:
        if name not in ours_by_name or name not in old_by_name:
            continue
        old_body_start, old_body = old_by_name[name]
        if old_body == new_body:
            continue
        ours_norm = _norm_block(ours_by_name[name])
        sm = difflib.SequenceMatcher(None, old_body, new_body)
        items, seen = [], set()
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag in ("replace", "insert"):
                for j in range(j1, j2):
                    n = body_start + j
                    if not new_lines[n - 1].strip():
                        continue
                    first, last = item_of(new_lines, n)
                    if (first, last) in seen or (name, first, last) in skip_refs:
                        continue
                    seen.add((first, last))
                    snippet = _norm_block(new_lines[first - 1:last])
                    if snippet and snippet not in ours_norm:
                        items.append((first, last, snippet))
            elif tag == "delete":
                for i in range(i1, i2):
                    n = old_body_start + i
                    if not old_lines[n - 1].strip():
                        continue
                    first, last = item_of(old_lines, n)
                    if ("del", first, last) in seen:
                        continue
                    seen.add(("del", first, last))
                    snippet = _norm_block(old_lines[first - 1:last])
                    if snippet and snippet in ours_norm:
                        items.append((None, None, f"(removed from template) {snippet}"))
        if items:
            found.append((name, items))
    return found


def rules_notes(project, new, old=None):
    """What to copy by hand from the rules template of the new revision into the project's rules file, which the
    update never writes: one block per section the project's file lacks, plus one block per section whose template
    content changed between old and new and is not yet in the project's file."""
    ours, template = read(project, RULES), read(new, RULES)
    if ours is None or template is None:
        return []
    ours_text = ours.decode("utf-8", "replace")
    new_text = template.decode("utf-8", "replace")
    notes = []
    ref_spans = set()
    for name, first, last, refs in missing_sections(ours_text, new_text):
        notes.append(f"{RULES} has no section «{name}» of the new revision. kit_update.py does not write the "
                     f"project's rules: copy from the template of the new revision, {os.path.join(new, RULES)}, "
                     f"keeping the project's own rules:")
        notes.append(f"  the section «{name}», {lines_of(first, last)}")
        for a, b, section in refs:
            where = f" of the section «{section}»" if section else ""
            notes.append(f"  {lines_of(a, b)}{where}, which name it")
            if section:
                ref_spans.add((section, a, b))
    old_template = read(old, RULES) if old is not None else None
    if old_template is not None:
        old_text = old_template.decode("utf-8", "replace")
        for name, items in changed_sections(ours_text, old_text, new_text, skip_refs=ref_spans):
            notes.append(f"{RULES}: section «{name}» changed in the new revision's template. kit_update.py does not "
                         f"write the project's rules: review and copy from {os.path.join(new, RULES)}, "
                         f"keeping the project's own rules:")
            for first, last, snippet in items:
                if first is None:
                    notes.append(f"  {snippet}")
                else:
                    notes.append(f"  {lines_of(first, last)}: {snippet}")
    return notes


def renamed_text(data):
    """The text with the names of renamed files as the new revision spells them."""
    for new, old in RENAMED.items():
        data = data.replace(old.encode(), new.encode())
    return data


def merge(base, ours, theirs, label, work):
    """Three-way merge with git merge-file: (merged bytes, conflict?)."""
    paths = []
    for name, data in (("ours", ours), ("base", base), ("theirs", theirs)):
        path = os.path.join(work, "merge-" + name)
        with open(path, "wb") as f:
            f.write(data)
        paths.append(path)
    r = subprocess.run(["git", "merge-file", "-p", "-L", "project " + label, "-L", "installed kit", "-L", "new kit",
                        *paths], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode < 0 or r.returncode > 127:
        sys.exit(f"git merge-file failed on {label}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout, r.returncode != 0


def decide(rel, old, new, project, work):
    """What --stage does with one file of the new bundle: (target, data or None, mode, ours_rel, note, conflict)."""
    target = target_of(rel)
    theirs = read(new, rel)
    mode = stat.S_IMODE(os.stat(os.path.join(new, rel)).st_mode)
    managed = rel.startswith(MANAGED)
    ours_rel = rel if managed else target          # a role or workflow lives where install.sh put it
    if not os.path.lexists(os.path.join(project, ours_rel)) and RENAMED.get(target):
        ours_rel = RENAMED[target]
    ours = read(project, ours_rel)
    if target in NEVER_WRITTEN and ours is not None:
        return target, None, mode, ours_rel, "kept   {} (the project's)", False
    if ours is not None and not managed:
        mode = stat.S_IMODE(os.stat(os.path.join(project, ours_rel)).st_mode)
    base = read(old, rel)
    if base is None and ours_rel != target:
        base = read(old, ours_rel)
    via = f" (from {ours_rel})" if ours_rel != target else ""
    if ours is None:
        return target, theirs, mode, ours_rel, "added  {}", False
    if ours == theirs and ours_rel == target:
        return target, None, mode, ours_rel, "kept   {} (already current)", False
    if managed and ours == theirs:              # install.sh needs its source even when nothing changes
        return target, theirs, mode, ours_rel, "staged {} (" + ours_rel + " is already current)", False
    if managed and ours == base:
        return target, theirs, mode, ours_rel, "staged {} (" + ours_rel + " is the stock version of the installed kit)", False
    if rel == ".claude/settings.json" or ours == base:
        return target, theirs, mode, ours_rel, "replaced {}" + via, False
    if base is None:                            # the project has its own file where the installed kit had none
        base = b""
    base, ours = renamed_text(base), renamed_text(ours)
    if ours == base or ours == theirs:
        return target, theirs, mode, ours_rel, "replaced {}" + via + " (the project changed only renamed names)", False
    merged, conflict = merge(base, ours, theirs, ours_rel, work)
    if conflict:
        return target, merged, mode, ours_rel, "conflict {}: resolve the markers in the stage", True
    return target, merged, mode, ours_rel, "merged {}" + via, False


BUNDLE_FILE = re.compile(r"^===== BEGIN FILE (.+?) =====\n(.*?)\n===== END FILE \1 =====$", re.S | re.M)


def old_from_repo(repo, project, work):
    """Unpacks the installed bundle from the history of gauntlet-developer by the SHA-256 install.sh recorded."""
    try:
        with open(os.path.join(project, MANIFEST), encoding="utf-8") as f:
            kit = json.load(f).get("kit") or {}
    except (OSError, ValueError, AttributeError):
        kit = {}
    want = kit.get("bundle_sha256") if isinstance(kit, dict) else None
    if not isinstance(want, str):
        sys.exit(f"{MANIFEST} records no kit revision (a 4.x install, or one without GAUNTLET_BUNDLE): pass --old with "
                 "the bundle of the installed revision - the PR of that install names it. Nothing was changed.")
    log = subprocess.run(["git", "-C", repo, "log", "--all", "--format=%H", "--", "gauntlet-kit-bundle.md"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if log.returncode != 0:
        sys.exit(f"--kit-repo {repo}: git log failed: {log.stderr.decode(errors='replace').strip()}. Nothing was changed.")
    for commit in log.stdout.decode().split():
        shown = subprocess.run(["git", "-C", repo, "show", f"{commit}:gauntlet-kit-bundle.md"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if shown.returncode != 0 or hashlib.sha256(shown.stdout).hexdigest() != want:
            continue
        old = os.path.join(work, "old")
        for m in BUNDLE_FILE.finditer(shown.stdout.decode("utf-8")):
            path = os.path.join(old, m.group(1))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(m.group(2))
        print(f"  old    the bundle of {kit.get('revision', '?')} from {repo} at {commit[:12]}")
        return old
    sys.exit(f"--kit-repo {repo}: no gauntlet-kit-bundle.md in its history has the sha256 {want} of the installed kit "
             f"{kit.get('revision', '?')} (fetch the repository, or pass --old). Nothing was changed.")


def path_to_utf8(path):
    """Decodes raw filesystem path bytes as UTF-8, preserving non-UTF-8 bytes via surrogateescape."""
    return os.fsencode(path).decode("utf-8", "surrogateescape")


def utf8_to_path(text):
    """Converts a UTF-8 (surrogateescaped) string from plan.json back into a native filesystem path."""
    return os.fsdecode(text.encode("utf-8", "surrogateescape"))


def configure_stdio():
    """Configures stdout/stderr as UTF-8 with surrogateescape so Cyrillic text and raw C-locale path bytes survive."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="surrogateescape")


def stage(args):
    if args.old is None:
        holder = tempfile.mkdtemp(prefix="gauntlet-kit-old-")
        try:
            args.old = old_from_repo(os.path.abspath(args.kit_repo), os.path.abspath(args.project), holder)
            return stage(args)
        finally:
            shutil.rmtree(holder, ignore_errors=True)
    old, new, project, stage_dir = (os.path.abspath(p) for p in (args.old, args.new, args.project, args.stage))
    for name, root in (("--old", old), ("--new", new)):
        if not os.path.isfile(os.path.join(root, "gauntlet", "install.sh")):
            sys.exit(f"{name} {root}: not an unpacked bundle (no gauntlet/install.sh). Nothing was changed.")
    if not os.path.isdir(os.path.join(project, "gauntlet")):
        sys.exit(f"--project {project}: no installed kit (no gauntlet/). Nothing was changed.")
    if os.path.realpath(stage_dir).startswith(os.path.realpath(project) + os.sep):
        sys.exit(f"--stage {stage_dir}: inside the project; stage outside the repository. Nothing was changed.")
    if os.path.exists(stage_dir) and (not os.path.isdir(stage_dir) or os.listdir(stage_dir)):
        sys.exit(f"--stage {stage_dir}: exists and is not empty; give a new directory. Nothing was changed.")
    if shutil.which("git") is None:
        sys.exit("git is not on PATH (kit_update.py merges with git merge-file). Nothing was changed.")

    plan = {"project": path_to_utf8(project), "files": [], "skipped": [], "gone": []}
    report, conflicts, refused = [], [], []
    work = tempfile.mkdtemp(prefix="gauntlet-kit-update-")
    try:
        for rel in files(new):
            target = target_of(rel)
            if target is None:
                report.append(f"  skipped {rel} (the root CLAUDE.md is the project's; install.sh edits its import)")
                continue
            if through_link(project, target) or (rel.startswith(MANAGED) and through_link(project, rel)):
                refused.append(f"{target}: lies behind a symbolic link")
                continue
            if module_overlay(target):
                report.append(f"  kept   {target} (a module overlay is the project's)")
                continue
            if os.path.lexists(os.path.join(project, target)) and not os.path.isfile(os.path.join(project, target)):
                refused.append(f"{target}: not a regular file")
                continue
            target, data, mode, ours_rel, note, conflict = decide(rel, old, new, project, work)
            report.append("  " + note.format(target))
            if data is None:
                continue
            os.makedirs(os.path.dirname(os.path.join(stage_dir, FILES, target)), exist_ok=True)
            with open(os.path.join(stage_dir, FILES, target), "wb") as f:
                f.write(data)
            ours_sha = sha(read(project, ours_rel))
            plan["files"].append({"path": target, "mode": mode, "conflict": conflict, "ours": ours_rel,
                                  "ours_sha256": ours_sha})
            if rel.startswith(MANAGED) and ours_sha is not None:
                plan.setdefault("known", {})[ours_rel] = ours_sha
            if conflict:
                conflicts.append(target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if refused:
        shutil.rmtree(stage_dir, ignore_errors=True)
        print("kit_update.py --stage refused - nothing was staged or changed:", file=sys.stderr)
        for line in refused:
            print("  " + line, file=sys.stderr)
        return 1
    notes = rules_notes(project, new, old)
    renamed_from = set(RENAMED.values())
    dropped = [rel for rel in files(old) if not os.path.exists(os.path.join(new, rel))]
    plan["gone"] = [rel for rel in dropped if rel.startswith("gauntlet/") and os.path.lexists(os.path.join(project, rel))]
    os.makedirs(stage_dir, exist_ok=True)
    with open(os.path.join(stage_dir, PLAN), "w", encoding="utf-8", errors="surrogateescape") as f:
        json.dump(plan, f, indent=2, ensure_ascii=False)
        f.write("\n")
    for line in report:
        print(line)
    kit_files = set(files(new))
    if plan["gone"]:
        print("Not in the new kit, left in place (delete them in the update's commit once nothing refers to them):")
        for rel in plan["gone"]:
            print(f"  {rel}" + (" (renamed in the new kit)" if rel in renamed_from else ""))
            found = referrers(project, rel, kit_files)
            if found:
                print(f"    referred to in {', '.join(found)}")
    # 5.2.2 (contract 16.7): the references go by the files of the old kit the new one lacks, wherever they lie and
    # whether or not the project still has them
    referred = [(rel, referrers(project, rel, kit_files)) for rel in dropped if rel not in plan["gone"]]
    if any(found for _, found in referred):
        print("Not in the new kit, still referred to:")
        for rel, found in referred:
            if found:
                there = "left in place" if os.path.lexists(os.path.join(project, rel)) else "not in the project"
                print(f"  {rel} ({there})\n    referred to in {', '.join(found)}")
    for line in notes:
        print(line)
    apply_cmd = (
        f"python3 {shlex.quote(os.path.abspath(__file__))} "
        f"--apply {shlex.quote(stage_dir)} --project {shlex.quote(project)}"
    )
    if conflicts:
        print(f"Staged in {stage_dir} with {len(conflicts)} conflict(s); the project was not changed. Resolve the "
              f"markers in:", file=sys.stderr)
        for target in conflicts:
            print(f"  {os.path.join(stage_dir, FILES, target)}", file=sys.stderr)
        print(f"then run: {apply_cmd}", file=sys.stderr)
        return 1
    print(f"Staged in {stage_dir}; the project was not changed. Next: {apply_cmd}")
    return 0


def referrers(project, rel, kit_files):
    """The project's files outside gauntlet/ that name rel (git grep, untracked files too), the kit's own files left
    out: what still reads a file the new kit no longer has - a module's CLAUDE.md, the frozen files of other agent
    tools of 4.x (AGENTS.md, .codex/, .grok/). Outside a git repository: nothing to tell."""
    proc = subprocess.run(["git", "-C", project, "grep", "-l", "-z", "--untracked", "-F", "-e", rel, "--", ".",
                           ":(exclude)gauntlet/"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if proc.returncode not in (0, 1):
        return []
    names = [n.decode("utf-8", "surrogateescape") for n in proc.stdout.split(b"\0") if n]
    return sorted(n for n in names if n not in kit_files)


def apply(args):
    stage_dir, project = os.path.abspath(args.apply), os.path.abspath(args.project)
    try:
        with open(os.path.join(stage_dir, PLAN), encoding="utf-8", errors="surrogateescape") as f:
            plan = json.load(f)
    except (OSError, ValueError) as e:
        sys.exit(f"--apply {stage_dir}: no stage of kit_update.py --stage ({e}). Nothing was changed.")
    plan_project = utf8_to_path(plan["project"])
    if os.path.realpath(plan_project) != os.path.realpath(project):
        sys.exit(f"--apply {stage_dir}: staged for {plan['project']}, not for {project}. Nothing was changed.")
    problems = []
    for entry in plan["files"]:
        target = entry["path"]
        staged = read(os.path.join(stage_dir, FILES), target)
        if staged is None:
            problems.append(f"{target}: missing from the stage")
        elif entry["conflict"] and MARKER.search(staged):
            problems.append(f"{target}: conflict markers are left in {os.path.join(stage_dir, FILES, target)}")
        if sha(read(project, entry["ours"])) != entry["ours_sha256"]:
            problems.append(f"{entry['ours']}: changed in the project since --stage; stage again")
        if through_link(project, target):
            problems.append(f"{target}: lies behind a symbolic link")
    if problems:
        print("kit_update.py --apply refused - nothing was changed:", file=sys.stderr)
        for line in problems:
            print("  " + line, file=sys.stderr)
        return 1
    moved = []
    for entry in plan["files"]:
        path = os.path.join(project, entry["path"])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".gauntlet-update"
        shutil.copyfile(os.path.join(stage_dir, FILES, entry["path"]), tmp)
        os.chmod(tmp, entry["mode"])
        moved.append((tmp, path))
    for tmp, path in moved:
        os.replace(tmp, path)
    record_known(project, plan.get("known", {}))
    for entry in plan["files"]:
        print(f"  wrote  {entry['path']}")
    if plan["gone"]:
        print("Not in the new kit, left in place: " + ", ".join(plan["gone"]))
    print("Next: GAUNTLET_CODEOWNER=@<owner> bash gauntlet/install.sh (from a terminal, or with GAUNTLET_GUARD=off and "
          "GAUNTLET_STOP_HOOK=off).")
    print_public_repo_policy_notice(project)
    print_risk_baseline_notice(project)
    return 0


def parse_java_props(path):
    """Parses a Java Properties file (logical lines with trailing `\\` continuations and escapes); None on error."""
    if not os.path.isfile(path):
        return {}
    try:
        raw_text = open(path, "rb").read().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    phys = raw_text.splitlines()
    logical, i, n = [], 0, len(phys)
    while i < n:
        line = phys[i].lstrip(" \t\f")
        i += 1
        if not line or line[0] in "#!":
            continue
        while True:
            bs = 0
            for ch in reversed(line):
                if ch == "\\":
                    bs += 1
                else:
                    break
            if bs % 2 == 1:
                line = line[:-1]
                if i < n:
                    line += phys[i].lstrip(" \t\f")
                    i += 1
                else:
                    break
            else:
                break
        logical.append(line)

    def unescape(s):
        out, k, m = [], 0, len(s)
        while k < m:
            ch = s[k]
            if ch != "\\":
                out.append(ch)
                k += 1
                continue
            k += 1
            if k >= m:
                break
            esc = s[k]
            k += 1
            if esc == "t":
                out.append("\t")
            elif esc == "n":
                out.append("\n")
            elif esc == "r":
                out.append("\r")
            elif esc == "f":
                out.append("\f")
            elif esc == "u":
                hex4 = s[k:k + 4]
                if len(hex4) < 4 or not re.fullmatch(r"[0-9A-Fa-f]{4}", hex4):
                    raise ValueError("bad unicode escape")
                out.append(chr(int(hex4, 16)))
                k += 4
            else:
                out.append(esc)
        return "".join(out)

    res = {}
    try:
        for line in logical:
            k, m = 0, len(line)
            while k < m:
                if line[k] == "\\":
                    k += 2
                elif line[k] in " \t\f=:":
                    break
                else:
                    k += 1
            key = unescape(line[:k])
            while k < m and line[k] in " \t\f":
                k += 1
            if k < m and line[k] in "=:":
                k += 1
                while k < m and line[k] in " \t\f":
                    k += 1
            res[key] = unescape(line[k:]).strip()
    except ValueError:
        return None
    return res


def project_modules(project):
    """Guarded build directories from gauntlet/config/gauntlet.properties (normalized; ['.'] when module= is empty)."""
    props = os.path.join(project, "gauntlet", "config", "gauntlet.properties")
    parsed = parse_java_props(props)
    if not parsed:
        return ["."]
    raw_value = parsed.get("module", "")
    dirs = []
    for item in raw_value.split(","):
        cleaned = item.strip().strip("/")
        if not cleaned:
            continue
        norm = posixpath.normpath(cleaned)
        norm = "." if norm in ("", ".") else norm
        if norm not in dirs:
            dirs.append(norm)
    return dirs or ["."]


def baseline_entry_count(path):
    """Number of active (non-empty, non-comment) entries in a risk-baseline.txt file; 0 when missing."""
    if not os.path.isfile(path):
        return 0
    try:
        with open(path, encoding="utf-8") as f:
            return sum(1 for line in f if line.strip() and not line.lstrip().startswith("#"))
    except (OSError, UnicodeDecodeError):
        return 0


def print_risk_baseline_notice(project):
    """Prints the risk-baseline creation step for any guarded build whose risk-baseline.txt is empty or missing."""
    empty = []
    for mod in project_modules(project):
        rel = "gauntlet/config/risk-baseline.txt" if mod == "." else f"gauntlet/config/{mod}/risk-baseline.txt"
        if baseline_entry_count(os.path.join(project, rel)) == 0:
            empty.append((mod, rel))
    if not empty:
        return
    print("Risk baseline is empty - record pre-existing risk debt (owner file, commit in the update PR; step 1 may exit "
          "non-zero while recording debt):")
    for mod, rel in empty:
        gradle_cmd = ("./gradlew riskCensus riskProbes -Pgauntlet.scope=all --continue" if mod == "."
                      else f"(cd {shlex.quote(mod)} && ./gradlew riskCensus riskProbes -Pgauntlet.scope=all --continue)")
        base_cmd = ("python3 gauntlet/tools/risk_map.py --baseline" if mod == "."
                    else f"python3 gauntlet/tools/risk_map.py --baseline --module {shlex.quote(mod)}")
        print(f"  {rel}:")
        print(f"    1. {gradle_cmd}")
        print(f"    2. {base_cmd}")


def repo_visibility(project):
    """Returns 'public', 'private', or 'unknown' via `gh api repos/{owner}/{repo}` without failing on offline/no gh."""
    if shutil.which("gh") is None:
        return "unknown"
    try:
        r = subprocess.run(
            ["gh", "api", "repos/{owner}/{repo}"],
            cwd=project, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if r.returncode != 0:
        return "unknown"
    try:
        data = json.loads(r.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "unknown"
    if not isinstance(data, dict):
        return "unknown"
    vis = data.get("visibility")
    priv = data.get("private")
    if vis in ("private", "internal") or priv is True:
        return "private"
    if vis == "public" or priv is False:
        return "public"
    return "unknown"


def print_public_repo_policy_notice(project):
    """Prints the GitHub Actions policy step for gauntlet-kit.yml on public repositories (or conditionally without gh)."""
    vis = repo_visibility(project)
    if vis == "public":
        print("Public repository detected: configure a GitHub Actions policy for .github/workflows/gauntlet-kit.yml "
              "allowing pull_request_target (Settings -> Actions -> Policies, or REST POST "
              "/repos/{owner}/{repo}/actions/policies with X-GitHub-Api-Version: 2026-03-10 - see gauntlet/INSTALL.md, "
              "step 8); without it, `gauntlet kit unchanged` will not start on PRs.")
    elif vis == "unknown":
        print("If this repository is public on GitHub: configure a GitHub Actions policy for "
              ".github/workflows/gauntlet-kit.yml allowing pull_request_target (Settings -> Actions -> Policies, or "
              "REST POST /repos/{owner}/{repo}/actions/policies with X-GitHub-Api-Version: 2026-03-10 - see "
              "gauntlet/INSTALL.md, step 8); without it, `gauntlet kit unchanged` will not start on PRs. Private and "
              "internal repositories do not need this.")


def record_known(project, known):
    """Adds the project's versions of roles and workflows to install.sh's manifest as versions it may replace."""
    if not known:
        return
    path = os.path.join(project, MANIFEST)
    manifest = {}
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                manifest = json.load(f)
        except (OSError, ValueError):
            manifest = {}
    if not isinstance(manifest, dict):
        manifest = {}
    entries = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    for dst, digest in sorted(known.items()):
        listed = entries.get(dst, [])
        listed = [listed] if isinstance(listed, str) else [x for x in listed if isinstance(x, str)]
        if digest not in listed:
            listed.append(digest)
        entries[dst] = listed
        print(f"  known  {dst} (install.sh replaces it in place)")
    manifest["files"] = entries
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".gauntlet-update", "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(path + ".gauntlet-update", path)


def main():
    configure_stdio()
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--stage", help="directory to stage the update in (new or empty, outside the project)")
    ap.add_argument("--apply", help="a stage directory to move into the project")
    ap.add_argument("--old", help="unpacked bundle of the installed revision")
    ap.add_argument("--kit-repo", help="a clone of gauntlet-developer: the installed bundle by the manifest's record")
    ap.add_argument("--new", help="unpacked bundle of the new revision")
    ap.add_argument("--project", required=True, help="the repository with the installed kit")
    args = ap.parse_args()
    if bool(args.stage) == bool(args.apply):
        ap.error("give exactly one of --stage and --apply")
    if args.stage:
        if not args.new or bool(args.old) == bool(args.kit_repo):
            ap.error("--stage needs --new and one of --old and --kit-repo")
        return stage(args)
    return apply(args)


if __name__ == "__main__":
    sys.exit(main())
