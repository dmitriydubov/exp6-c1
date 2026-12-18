#!/usr/bin/env bash
# Wires the gauntlet into the project it lives in. Run from the project root:  bash gauntlet/install.sh
#
#   gauntlet/claude/settings.json  -> .claude/settings.json           (hooks and permissions; merged if one exists)
#   gauntlet/claude/agents/*.md    -> .claude/agents/                 (roles; Claude Code only looks there)
#   gauntlet/ci/gauntlet.yml       -> .github/workflows/gauntlet.yml  (CI gate for pull requests)
#   gauntlet/ci/gauntlet-kit.yml   -> .github/workflows/gauntlet-kit.yml  (fails a pull request that changes the kit)
#   gauntlet/templates/CODEOWNERS  -> .github/CODEOWNERS             (owner of the kit paths; GAUNTLET_CODEOWNER=@name;
#                                     next to an existing CODEOWNERS as *.gauntlet.new)
#   CLAUDE.md                      += @gauntlet/RULES.md              (rules of daily work, loaded every session;
#                                     a 4.x line @gauntlet/CLAUDE.md is replaced in place)
#
# Existing files: settings.json is merged in place (the gauntlet's own hooks are refreshed to this version,
# new ones appended, a second copy of one dropped, user hooks left untouched, permissions united,
# disableAllHooks pinned to false); an existing role file or workflow is left as it is; a changed managed version
# is written as *.gauntlet.new for manual merge. Nothing is written outside these paths: a symbolic link at
# .claude, .claude/settings.json or .claude/agents is refused. The sources under gauntlet/claude and gauntlet/ci
# are removed afterwards so nothing exists twice. Run this LAST in the install session: from the moment .claude/settings.json
# holds the hooks they are live in the refactor mode (GAUNTLET_MODE=refactor) and gauntlet/ becomes read-only for agents.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
# A monorepo lists its guarded builds in gauntlet/config/gauntlet.properties (module=core,adapter); otherwise the
# build is at the root (see gauntlet/INSTALL.md, step 0). The list is read as the hooks and the CI workflow read
# it: `=`, `:` or blanks end the key (java.util.Properties), entries are separated by commas only - a directory
# name may hold a space - and lose their surrounding blanks and slashes. One entry per line.
modules=$(sed -En 's#^[[:space:]]*module([[:space:]]*[=:][[:space:]]*|[[:space:]]+)##p' gauntlet/config/gauntlet.properties 2>/dev/null |
  tail -1 | tr -d '\r' | tr ',' '\n' | sed 's#^[[:space:]]*##; s#[[:space:]]*$##; s#^/*##; s#/*$##; /^$/d')
[ -f build.gradle.kts ] || [ -f build.gradle ] || [ -n "$modules" ] ||
  { echo "not a Gradle project root (and no module= in gauntlet/config/gauntlet.properties): $ROOT" >&2; exit 1; }
[ -d gauntlet/claude ] || { echo "gauntlet/claude/ is missing - already installed?" >&2; exit 1; }
for required in gauntlet/claude/settings.json gauntlet/claude/agents/specifier.md gauntlet/claude/agents/hardener.md \
                gauntlet/claude/agents/reviewer.md gauntlet/claude/agents/checker.md gauntlet/ci/gauntlet.yml \
                gauntlet/ci/gauntlet-kit.yml gauntlet/tools/report_check.py gauntlet/tools/prose_check.py \
                gauntlet/tools/symbol_map.py gauntlet/tools/docs_registry.py gauntlet/tools/risk_map.py gauntlet/tools/ci_status.py gauntlet/risks.md \
                gauntlet/hooks/mode.sh gauntlet/hooks/session_start.sh gauntlet/RULES.md gauntlet/REFACTOR.md \
                gauntlet/prompts/task-card.md gauntlet/prompts/review.md gauntlet/templates/task-card.md \
                gauntlet/templates/pr-body.md gauntlet/templates/CODEOWNERS \
                gauntlet/adapters/antigravity/refactor.md; do
  [ -f "$required" ] || { echo "$required is missing - incomplete kit unpack? Nothing was changed." >&2; exit 1; }
done
command -v python3 >/dev/null || { echo "python3 is required (hooks and the settings merge)" >&2; exit 1; }
# The owner written into CODEOWNERS: a user (@name, also an Enterprise Managed User @name_shortcode) or a team
# (@org/team), as GitHub reads them. A malformed value would be an invalid line GitHub skips - no owner at all - so it
# is refused before anything is changed. The whole value must match: a line break or any other text is refused.
codeowner=${GAUNTLET_CODEOWNER-}
# a login: letters, digits and single hyphens, no hyphen at either end, at most 39 characters; an Enterprise Managed
# Users login ends in _ and a shortcode of 3-8 letters or digits; a team is @org/team
owner_re='^@([A-Za-z0-9]+(-[A-Za-z0-9]+)*)((_[A-Za-z0-9]{3,8})|(/[A-Za-z0-9._-]+))?$'
if [ -n "$codeowner" ] && ! { [[ $codeowner =~ $owner_re ]] && [ "${#BASH_REMATCH[1]}" -le 39 ] \
    && { [ -z "${BASH_REMATCH[4]}" ] || [ $(( ${#BASH_REMATCH[1]} + ${#BASH_REMATCH[4]} )) -le 39 ]; }; }; then
  echo "GAUNTLET_CODEOWNER=$codeowner is not a GitHub @user or @org/team. Nothing was changed." >&2; exit 1
fi
# The revision of the kit and the SHA-256 of its bundle go into .claude/.gauntlet-manifest.json, so kit_update.py of a
# later revision finds the installed bundle by them. GAUNTLET_BUNDLE=<gauntlet-kit-bundle.md> names the bundle (the
# update, INSTALL.md step 0); the commands of the root README.md leave the same record in gauntlet/claude/bundle.json.
if ! GAUNTLET_BUNDLE_INFO=$(python3 - <<'PY'
import hashlib, json, os, re, sys
REVISION = re.compile(r"^# .*\(ревизия (\S+) от (\S+)\)$")
bundle = os.environ.get("GAUNTLET_BUNDLE", "")
if bundle:
    try:
        with open(bundle, "rb") as f:
            data = f.read()
        m = REVISION.match(data.split(b"\n", 1)[0].decode("utf-8"))
    except (OSError, UnicodeDecodeError):
        m = None
    if not m or b"\n===== BEGIN FILE " not in data:
        sys.exit(f"GAUNTLET_BUNDLE={bundle} is not a gauntlet bundle (no revision line or no files)")
    print(json.dumps({"revision": m.group(1), "date": m.group(2), "bundle_sha256": hashlib.sha256(data).hexdigest()}))
elif os.path.isfile("gauntlet/claude/bundle.json"):
    try:
        with open("gauntlet/claude/bundle.json", encoding="utf-8") as f:
            info = json.load(f)
        ok = isinstance(info, dict) and all(isinstance(info.get(k), str) for k in ("revision", "bundle_sha256"))
    except (OSError, ValueError):
        ok = False
    if not ok:
        sys.exit("gauntlet/claude/bundle.json does not hold the revision and bundle_sha256 of the kit")
    print(json.dumps(info))
PY
); then
  echo "Nothing was changed." >&2; exit 1
fi
export GAUNTLET_BUNDLE_INFO
# A listed build that is not there is refused, not warned about: the hooks would watch a directory where nothing
# changes and let every stop pass without Gradle, while CI fails the same commit.
missing=
while IFS= read -r dir; do
  if [ ! -d "$dir" ]; then
    missing="$missing '$dir'"
    continue
  fi
  grep -q "gauntlet/gauntlet.gradle" "$dir/build.gradle.kts" "$dir/build.gradle" 2>/dev/null ||
    echo "  !! $dir/build.gradle(.kts) does not apply gauntlet/gauntlet.gradle yet - see gauntlet/INSTALL.md step 4"
done <<EOF
${modules:-.}
EOF
if [ -n "$missing" ]; then
  echo "module= in gauntlet/config/gauntlet.properties names no directory of this repository:$missing." >&2
  echo "List the Gradle builds the gauntlet guards, relative to the repository root, or leave module= empty for the" >&2
  echo "one build at the root (gauntlet/INSTALL.md, step 0); then run the installer again. Nothing was changed." >&2
  exit 1
fi

# --- preflight: refuse before touching anything if the existing settings cannot be merged
# The guard judges a file by its real path: behind a link, the hooks and roles would live in a file it does not
# protect (and the link may point out of the project). So a link is replaced by hand, never written through.
link_targets=(.claude .claude/settings.json .claude/.gauntlet-manifest.json .claude/agents
              .github .github/workflows .github/workflows/gauntlet.yml .github/workflows/gauntlet-kit.yml CLAUDE.md)
for role in gauntlet/claude/agents/*.md; do
  [ -f "$role" ] && link_targets+=(".claude/agents/$(basename "$role")")
done
for path in "${link_targets[@]}"; do
  if [ -L "$path" ]; then
    echo "$path is a symbolic link (to $(readlink "$path")): the guard would not protect what it points to, and the" >&2
    echo "installer writes only inside the project. Replace the link with the real file or directory, then run the" >&2
    echo "installer again. Nothing was changed." >&2
    exit 1
  fi
done
if [ -e .claude/settings.json ]; then
  python3 - <<'PY' || exit 1
import json, sys

def kind(value):
    return {dict: "an object", list: "an array", str: "a string", bool: "a boolean"}.get(
        type(value), "null" if value is None else "a number")

def problem(settings):
    # Everything the merge below relies on, checked before it changes anything: a merge that failed half-way left
    # .claude/agents behind. Claude Code reads the same shape: an object, hooks an object of arrays of groups.
    if not isinstance(settings, dict):
        return f"it holds {kind(settings)}, not an object"
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        return f'"hooks" is {kind(hooks)}, not an object'
    for event, groups in hooks.items():
        where = f'"hooks"."{event}"'
        if not isinstance(groups, list):
            return f"{where} is {kind(groups)}, not an array"
        for i, group in enumerate(groups):
            if not isinstance(group, dict):
                return f"{where}[{i}] is {kind(group)}, not an object"
            entries = group.get("hooks", [])
            if not isinstance(entries, list):
                return f'{where}[{i}]."hooks" is {kind(entries)}, not an array'
            for j, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    return f'{where}[{i}]."hooks"[{j}] is {kind(entry)}, not an object'
                if not isinstance(entry.get("command", ""), str):
                    return f'{where}[{i}]."hooks"[{j}]."command" is {kind(entry["command"])}, not a string'
                if "args" in entry and (not isinstance(entry["args"], list)
                                        or not all(isinstance(arg, str) for arg in entry["args"])):
                    return f'{where}[{i}]."hooks"[{j}]."args" is not an array of strings'
    permissions = settings.get("permissions", {})
    if not isinstance(permissions, dict):
        return f'"permissions" is {kind(permissions)}, not an object'
    for key in ("allow", "deny"):
        rules = permissions.get(key, [])
        if not isinstance(rules, list) or not all(isinstance(rule, str) for rule in rules):
            return f'"permissions"."{key}" is not an array of strings'
    return None

try:
    with open(".claude/settings.json", encoding="utf-8") as f:
        reason = problem(json.load(f))
except ValueError as e:                 # not JSON, or not UTF-8
    reason = f"it is not valid JSON ({e})"
except OSError as e:                    # a directory, unreadable
    reason = f"it cannot be read ({e.strerror})"
if reason:
    print(f".claude/settings.json cannot be merged: {reason}. Fix it first, then run the installer again; nothing "
          f"was changed.", file=sys.stderr)
    sys.exit(1)
PY
fi

echo "Installing the gauntlet into $ROOT"
mkdir -p .claude/agents
# stop_gate runs its task in every affected module sequentially, each up to the inner --timeout in the
# command, so the outer hook timeout must outlive modules * inner + margin. Count the guarded builds.
mod_count=$(printf '%s\n' "$modules" | grep -c . || true)
case "$mod_count" in ''|*[!0-9]*) mod_count=1 ;; esac
[ "$mod_count" -ge 1 ] || mod_count=1
existed=0; [ -f .claude/settings.json ] && existed=1
GAUNTLET_MOD_COUNT="$mod_count" GAUNTLET_EXISTED="$existed" python3 - <<'PY'
import json, os, re, shlex

INTERPRETERS = {"python", "python3", "bash", "sh", "zsh", "dash", "ksh"}
MODE_SCRIPT = "gauntlet/hooks/mode.sh"          # the mode check every kit hook but SessionStart runs first
SAFE_INTERP_FLAGS = {"-I", "-B", "-u", "-E", "-s", "-IB", "-BI"}

VALUE_OPTIONS = ("--task", "--max-attempts", "--timeout")
# what each value may look like: a Gradle task (path) or a number - `--timeout 3300&&./audit.sh` is no timeout
VALUE_SHAPES = {"--task": r"[A-Za-z0-9_.:-]+", "--max-attempts": r"\d+", "--timeout": r"\d+"}

def stop_gate_options(args):
    # The options of a stop_gate.py call this installer understands ({"--task": "gauntletFast", ...}), else None.
    options, i = {}, 0
    while i < len(args):
        name, eq, value = args[i].partition("=")
        if args[i] == "--record-start":
            options[args[i]] = True
            i += 1
        elif eq and name in VALUE_OPTIONS and re.fullmatch(VALUE_SHAPES[name], value):
            options[name] = value
            i += 1
        elif args[i] in VALUE_OPTIONS and i + 1 < len(args) and re.fullmatch(VALUE_SHAPES[args[i]], args[i + 1]):
            options[args[i]] = args[i + 1]
            i += 2
        else:
            return None
    return options

def hook_key(managed, args):
    # What a managed call is FOR. One script serves several purposes: `stop_gate.py --task gauntletFast` and a
    # user's `stop_gate.py --task integrationTest` are different hooks, and only the first is ours to refresh.
    if managed == "gauntlet/hooks/guard.py":
        return os.path.basename(managed) if not args else None
    if managed == "gauntlet/hooks/session_start.sh":            # 4.x: no arguments; 5.0: --mode
        return os.path.basename(managed) if args in ([], ["--mode"]) else None
    if managed == "gauntlet/tools/report_check.py":
        return "report_check.py --hook" if args == ["--hook"] else None
    if managed != "gauntlet/hooks/stop_gate.py":
        return None
    options = stop_gate_options(args)
    if options is None:
        return None
    if options.get("--record-start"):
        return "stop_gate.py --record-start"
    return "stop_gate.py --task " + options.get("--task", "gauntletFast")   # stop_gate.py's own default task

def managed_script(raw):
    script = re.sub(r"^(?:\./)+", "", (raw or "").replace("\\", "/"))
    m = re.fullmatch(r"(?:.*/)?(gauntlet/(?:hooks|tools)/[A-Za-z0-9_.-]+)", script)
    if not m:
        return None
    managed = m.group(1)
    root_script = os.path.join(os.getcwd(), managed).replace(os.sep, "/")
    if script in (managed, "$CLAUDE_PROJECT_DIR/" + managed, "${CLAUDE_PROJECT_DIR}/" + managed, root_script):
        return managed
    return None

def gkey(entry):
    # Identify a gauntlet hook by the script it LAUNCHES (in either shell form `command: "python3 ..."` or Claude
    # Code's exec form `command: "python3", args: [...]`), not by a path merely mentioned somewhere in the command.
    # A user hook like `sha256sum .../gauntlet/hooks/guard.py` or `python3 -c '... guard.py ...'` only MENTIONS the
    # path - treating it as the gauntlet's own hook would overwrite the user's command on upgrade. The key is the
    # script plus its purpose (stop_gate.py: --task; report_check.py: --hook), so version-specific flags or command
    # form can change without duplicating the hook, while a user's custom stop_gate.py / report_check.py stays intact.
    if not isinstance(entry, dict):
        return None
    cmd = entry.get("command") or ""
    if "args" in entry:
        raw_args = entry.get("args")
        if not cmd or not isinstance(raw_args, list) or not all(isinstance(a, str) for a in raw_args):
            return None
        tokens, exec_form = [cmd, *raw_args], True
    else:
        if "\n" in cmd or "\r" in cmd:
            return None
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            return None
        exec_form = False
    return tokens_key(tokens, exec_form)

def tokens_key(tokens, exec_form):
    if not tokens:
        return None
    if os.path.basename(tokens[0]) in INTERPRETERS:
        idx = 1
        while idx < len(tokens) and tokens[idx] in SAFE_INTERP_FLAGS:
            idx += 1
        if idx >= len(tokens) or tokens[idx].startswith("-"):
            return None   # interpreter flags / inline code (-c, -m): not a plain hook-script launch
        managed, rest = managed_script(tokens[idx]), tokens[idx + 1:]
    else:
        managed, rest = managed_script(tokens[0]), tokens[1:]
    if not managed:
        return None
    if not exec_form and any(re.search(r"[\r\n;|&<>`]|\$\(", t) for t in rest):
        return None       # a compound user command (hook && auditor, redirection) is not ours to rewrite
    if managed == MODE_SCRIPT:
        # 5.0: `bash mode.sh python3 <hook> [args]` is the same hook as the bare `python3 <hook> [args]` of 4.x, so an
        # upgrade replaces the 4.x entry with the wrapped one instead of adding a second copy
        return tokens_key(rest, exec_form) if rest else None
    return hook_key(managed, rest)

def scale(event, hook, n):
    m = re.search(r"--timeout(?:\s+|=)(\d+)", hook.get("command", ""))
    inner = int(m.group(1)) if m else 0
    if event == "Stop":
        hook["timeout"] = max(1800, n * inner + 100)
    elif event == "SubagentStop":
        hook["timeout"] = max(7200, n * inner + 600)

n = max(1, int(os.environ.get("GAUNTLET_MOD_COUNT", "1")))
with open("gauntlet/claude/settings.json", encoding="utf-8") as f:
    ours = json.load(f)
if os.environ.get("GAUNTLET_EXISTED") == "1":
    with open(".claude/settings.json", encoding="utf-8") as f:     # as the preflight read it
        current = json.load(f)
else:
    current = {"hooks": {}, "permissions": {}}
current["disableAllHooks"] = False
hooks = current.setdefault("hooks", {})
for event, groups in ours["hooks"].items():
    existing = hooks.setdefault(event, [])
    our_by_key = {}
    for g in groups:
        for h in g.get("hooks", []):
            k = gkey(h)
            if k:
                our_by_key[k] = (g, h)
    present = set()
    moves = []
    on_failure_block = {
        gkey(hh)
        for gg in existing
        for hh in gg.get("hooks", [])
        if isinstance(hh, dict) and hh.get("onFailure") == "block" and gkey(hh) in our_by_key
    }
    for g in list(existing):                # refresh the gauntlet's own hooks; user hooks untouched
        own_group = all(gkey(hh) in our_by_key for hh in g.get("hooks", []))
        group_matcher_assigned = False
        for h in list(g.get("hooks", [])):
            k = gkey(h)
            if k in our_by_key:
                og, oh = our_by_key[k]
                h.clear()                   # drop stale args, async: true, once: true or custom timeouts
                h.update(json.loads(json.dumps(oh)))
                if k in on_failure_block:
                    h["onFailure"] = "block"
                if own_group and not group_matcher_assigned:
                    if "matcher" in og:
                        g["matcher"] = og["matcher"]
                    else:
                        g.pop("matcher", None)
                    group_matcher_assigned = True
                elif g.get("matcher") != og.get("matcher"):
                    moves.append((g, h, og))
                present.add(k)
    for g, h, og in moves:
        # A broad user matcher must stay on the user's group, but must not broaden the gauntlet hook's scope.
        g["hooks"] = [hh for hh in g.get("hooks", []) if hh is not h]
        ng = {key: json.loads(json.dumps(value)) for key, value in og.items() if key != "hooks"}
        ng["hooks"] = [h]
        existing.append(ng)
    for g in groups:                        # append gauntlet groups not already present
        if any(gkey(h) in present for h in g.get("hooks", [])):
            continue
        ng = json.loads(json.dumps(g))
        existing.append(ng)
        for h in ng.get("hooks", []):
            k = gkey(h)
            if k:
                present.add(k)
    # A kit hook held twice (copied by hand, or once more in a user's group) runs twice: Stop would run the gate
    # twice per stop. Keep the first copy of each; a group left empty by that goes too. User hooks stay as they
    # are, repeated or not.
    seen = set()
    for g in list(existing):
        entries = g.get("hooks", [])
        kept = []
        for h in entries:
            k = gkey(h)
            if k in our_by_key:
                if k in seen:
                    continue
                seen.add(k)
            kept.append(h)
        if len(kept) < len(entries):
            if kept:
                g["hooks"] = kept
            else:
                existing[:] = [other for other in existing if other is not g]
    for g in existing:                      # scale the outer timeout of the gauntlet's Gradle hooks by modules
        for h in g.get("hooks", []):
            k = gkey(h)
            if k in our_by_key and k.startswith("stop_gate.py --task "):
                scale(event, h, n)
perms = current.setdefault("permissions", {})
for key in ("allow", "deny"):
    merged = list(perms.get(key, []))
    merged += [rule for rule in ours["permissions"].get(key, []) if rule not in merged]
    perms[key] = merged
with open(".claude/settings.json", "w", encoding="utf-8") as f:
    json.dump(current, f, indent=2, ensure_ascii=False)
    f.write("\n")
PY
if [ "$existed" = 1 ]; then
  echo "  merged .claude/settings.json (gauntlet hooks refreshed, permissions united, disableAllHooks=false)"
else
  echo "  added  .claude/settings.json"
fi
python3 - <<'PY'
import glob, hashlib, json, os

# Stock SHA-256 digests shipped in releases through 4.14.2, so a clean upgrade from any unmodified prior release
# refreshes managed roles and workflows in place even if .claude/.gauntlet-manifest.json is absent.
STOCK_SHA256 = {
    ".claude/agents/specifier.md": {
        "00a2d386f3f2adb096f060968a2d18dc70adda6476540ac030adff2112c8ab69",
        "2c5605b83bc1d11d3c6f47a1ae0f0d1fc37b7955648770f3a4d179b77a8ef325",
        "37f2da22f1581d90d8e6e5663cda4f96963ff65d7b7ec64d72f9ca894bfe7b11",
        "960fa182e73fc56fa9890fc66e7ac66487ac7c3c75a6f95c9d2d18473fee6623",
        "a47c896305eca16a9ac04debe0caff4f1dd31405f495f260f50fcbccac76053e",
        "b18fb778a1d7b1af6a4cdbdfcaeac031a319c7707b1ba234624ecfbc05a79218",
        "cd07a0c48be9d2fbc4fcf6b701118f8d3cce3698c759126c4605022d606bb217",
        "ceccb0c3796caa2310977ad5f3c0ae71dca6ba8c8b981007d2160b0baa8e909b",
    },
    ".claude/agents/hardener.md": {
        "13578496f1edac7ed95a9835f2fdfa6e62af74a182d44e73c7b5ea73bdaead23",
        "5e5a05a56c18ab3201164c0b713bc17465f2c2e482bed4e89685d59ac06669b7",
        "7153d8ba35cde3ed9d2c4129e9df30c3f6d75db59ae922dea2cd5ab5475f1aca",
        "9904b3304d6b79b0c32a657855b801aed8d9949f9785e2f2eb117e1fe569fc91",
        "d1aa9c7d83cc54d4a84ad17edd62b9379e5c2a2e99d08b82fd8e810abeeb794f",
        "e07a5389bea2ad246ed5d95f09381eccb331670a7438d99196639c686a675572",
        "fd047c3d7c401b57410a613f8a75dee119c03187782f1a69206e8be2e69932cc",
    },
    ".claude/agents/reviewer.md": {
        "166618ea062a8d8ca89827ad16fce4ee3bf6768cf7c4b4c04f1d27eb331aee30",
        "3d5a2680db4da0e46e0aca15add23ae9a868f22ac0c887f7a443b825df903bb2",
        "a3a8c55a6fb66392d53a09a0537d572932b0f588c4720b9da2e6b096897f9c6c",
        "a88998667ff1a07e1955a55ad007915d33d67e314c9be8bb1c2107166ce9a486",
        "b00e2e9bf808047c7330074af1ba31fb7b4d395ed839c4aa4ef11182e3ded178",
        "c2efef75c33d7b685b6c794e8bb07281eabdf5ec9f0d34346cc3ff48efba5552",
        "c50f779fe37fd88a8b00aad5e9e24f97afb1b23906d88b46dd472a054ff2c5bf",
        "d156c7c7dee327ae66a485fd7d45b7c7ac89b313b9372e0da8fbedffb0cfa959",
        "d1fcfb50e6d03e74d538e050d61d977b2de29ce6af198139e7aae76c454a7693",
        "dac111e592c8cc946a2b8028c5344c0fc13cc32c424f6e59b5b8313207da0644",
        "21789f35d0b264f5a6123a8bed13476c3e11f90f300ece2965614c11f38f5010",
        "f80b45a54ab79f687b129c6fdce52cebea490a145386f896c032a23eb032fb81",
        "fcd140ed70fd847760df75b0ea115c71f7133564f53d67cb6f6ff3eace6f4a55",
    },
    ".claude/agents/checker.md": {
        "03bccc6392b7155ec9b74b7753b8a10cc624d7017bb9d1200c958a5795733394",
        "3b9ee241675e697b42ffa81c6d32204be893ed0e37b332dc5341f0aced8f4347",
        "3ed74d586d4778df9f3b261c0f3a2f7ab484503d0a33f74f68be032479b0c21a",
        "b39e5a4f781413d9de5d5f0aeffce928029af46c623daeccda3beb970df377e1",
    },
    ".github/workflows/gauntlet.yml": {
        "05a244486685ffe1a2be90b54ada1eb8a13453d7e66012853a923b73b6ededc8",
        "06ee4edb8ba7c3380ef068f4bb3afc216cefdfecce2b8880bc9e84021b025db4",
        "18db359fa7407f01f902cedafdc9d2df282419254716e0110d49f6477a4e5935",
        "363fcce5ff83deb8ab3024b05051d5ba42f254147724c85433c057fe96682c1e",
        "4352a6afe48441478a7154ead3cb14e258f7129f534806c27b5820da00c0a151",
        "4572a5ffc67df708065c3c9467c2b2260aa824d5aca1281ea2d2c27f4c5f9ec4",
        "4e6c33df66fae581dfe48757fe584cc6b51762a554db67e455a59f1a4bd108be",
        "56deee84a1e1e4e6e2fa156d0f57575765c61f046d86af0c8eca86fa5036875b",
        "5ae4aa0607a1be784c6860e12b71af95d3f938b3d483d3e6ac4f6953f5459944",
        "83512b0a472fc5a0ea1b1dee82a1702299ed6de0b14a13b3b80538d9c604bc03",
        "863a8ecc0d30b133f90437b606581d0a130cc651d2fd9622dc85908e529b4228",
        "8a0cf381d8ab8aaa8baa7b86187d4e1184ee87990eb30a506f923351e6ebed41",
        "afb9ac649051b979c7923f9277133b2dc2e5cda02b965581cee2bc7eb8d713c2",
        "ed78a5fe8e22dfa34ba78e91bf198e37ce9c6d993910b35ec94703d151ef4c08",
    },
    ".github/workflows/gauntlet-kit.yml": {
        "5f3c1a305f0b8593f34a7c58be93b83b1c07d2450baaf34e5858b114d31faaeb",
        "a67704445704afab727ecaf859fc67072987057076b31a8371132653cabda44b",
        "cd47ac2c32cbc9a8a6a514c5ab6d9af482b8fbdd8262a3983c1a125efb26e4d3",
    },
}

manifest_path = ".claude/.gauntlet-manifest.json"
prior_files = {}
manifest = {}
if os.path.isfile(manifest_path):
    try:
        with open(manifest_path, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            manifest = loaded
        if isinstance(loaded, dict) and isinstance(loaded.get("files"), dict):
            prior_files = loaded["files"]
    except (OSError, ValueError):
        prior_files = {}

items = []
for src in sorted(glob.glob("gauntlet/claude/agents/*.md")):
    items.append((src, ".claude/agents/" + os.path.basename(src), "role"))
for wf in ("gauntlet.yml", "gauntlet-kit.yml"):
    src = "gauntlet/ci/" + wf
    if os.path.isfile(src):
        items.append((src, ".github/workflows/" + wf, "workflow"))

new_files = {}
for key, val in prior_files.items():
    if isinstance(val, list):
        new_files[key] = [x for x in val if isinstance(x, str)]
    elif isinstance(val, str):
        new_files[key] = [val]

for src, dst, kind in items:
    with open(src, "rb") as f:
        src_bytes = f.read()
    src_sha = hashlib.sha256(src_bytes).hexdigest()
    known = list(new_files.get(dst, []))
    if os.path.exists(dst):
        with open(dst, "rb") as f:
            dst_bytes = f.read()
        dst_sha = hashlib.sha256(dst_bytes).hexdigest()
        if dst_bytes == src_bytes:
            print(f"  kept   {dst} (already current)")
        elif dst_sha in known or dst_sha in STOCK_SHA256.get(dst, ()):
            with open(dst, "wb") as f:
                f.write(src_bytes)
            if os.path.isfile(dst + ".gauntlet.new"):
                os.remove(dst + ".gauntlet.new")
            if dst_sha not in known:
                known.append(dst_sha)
            print(f"  updated {dst}")
        else:
            with open(dst + ".gauntlet.new", "wb") as f:
                f.write(src_bytes)
            if kind == "role":
                print(f"  review {dst}.gauntlet.new (merge the managed update into {dst}; the existing file is untouched)")
            else:
                print(f"  review {dst}.gauntlet.new (merge the managed update; the existing workflow is untouched)")
    else:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as f:
            f.write(src_bytes)
        print(f"  added  {dst}")
    if src_sha not in known:
        known.append(src_sha)
    new_files[dst] = known

manifest["files"] = new_files
bundle_info = os.environ.get("GAUNTLET_BUNDLE_INFO", "")
if bundle_info:
    manifest["kit"] = json.loads(bundle_info)
    print(f"  recorded kit {manifest['kit']['revision']} (bundle sha256 {manifest['kit']['bundle_sha256'][:12]}...) "
          f"in {manifest_path}")
elif "kit" not in manifest:
    print(f"  note   the kit revision is not recorded in {manifest_path}: GAUNTLET_BUNDLE=<gauntlet-kit-bundle.md> "
          "records it for kit_update.py")
with open(manifest_path, "w", encoding="utf-8") as f:
    json.dump(manifest, f, indent=2, ensure_ascii=False)
    f.write("\n")
PY
# 5.0: the owner's paths are guarded on GitHub. GitHub reads the first CODEOWNERS it finds in .github/, the root and
# docs/; an existing one in any of them is the project's and stays as it is - the kit's version goes next to it.
codeowners=
for candidate in .github/CODEOWNERS CODEOWNERS docs/CODEOWNERS; do
  if [ -e "$candidate" ] || [ -L "$candidate" ]; then codeowners=$candidate; break; fi
done
if [ -n "$codeowners" ]; then
  target="$codeowners.gauntlet.new"
else
  target=.github/CODEOWNERS
fi
rendered=$(mktemp)
if [ -n "$codeowner" ]; then
  sed "s#@<owner>#$codeowner#g" gauntlet/templates/CODEOWNERS > "$rendered"
else
  cp gauntlet/templates/CODEOWNERS "$rendered"
fi
# 5.2.2: the paths the owner added to HUMAN_OWNED of gauntlet/hooks/guard.py (a CI file, a workflow of the project) are
# guarded on GitHub too: each one the template lacks gets a line of its own, and the install names them. A path that
# CODEOWNERS cannot hold literally gets no line and is named (contract 14.7): GitHub's docs ("About code owners",
# CODEOWNERS syntax) confirm no escape of a space, * or ? and say the escape of a leading #, ! and [ ] do not work.
# Python writes the lines itself - a path is never split on its line breaks (contract 15.7) - and reads the literal
# additions HUMAN_OWNED += (...) in order; an expression it cannot read is named with its line, and so is a change of
# HUMAN_OWNED below the top level of the module (16.7). A path with a control character of Unicode gets no line.
python3 -I - gauntlet/hooks/guard.py gauntlet/templates/CODEOWNERS "$rendered" "${codeowner:-@<owner>}" <<'PY' || true
import ast, re, sys, unicodedata
guard, template, rendered, owner = sys.argv[1:5]
owned = []
tree = ast.parse(open(guard, encoding="utf-8").read())
def changes(node):
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(
        node, (ast.AugAssign, ast.AnnAssign)) and getattr(node, "value", None) is not None else []
    return any(getattr(t, "id", None) == "HUMAN_OWNED" for t in targets)
for node in ast.walk(tree):
    if changes(node) and node not in tree.body:
        print(f"  CODEOWNERS: HUMAN_OWNED at gauntlet/hooks/guard.py:{node.lineno} changes below the top level - its "
              "paths are not read; guard them on GitHub by hand")
for node in tree.body:
    if not changes(node):
        continue
    try:
        value = list(ast.literal_eval(node.value))
    except (ValueError, TypeError, SyntaxError):
        print(f"  CODEOWNERS: HUMAN_OWNED at gauntlet/hooks/guard.py:{node.lineno} is no literal tuple - its paths are "
              "not read; guard them on GitHub by hand")
        continue
    owned = owned + value if isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add) else value
listed = {line.split()[0] for line in open(template, encoding="utf-8")
          if line.strip() and not line.lstrip().startswith("#")}
named, unwritten = [], []
for path in dict.fromkeys(p for p in owned if isinstance(p, str)):
    if path == ".git/" or "/" + path in listed:
        continue
    if re.search(r"[\s*?\[\\!]", path) or path.startswith("#") or any(unicodedata.category(c) == "Cc" for c in path):
        unwritten.append("".join(c if c.isprintable() else repr(c)[1:-1] for c in path))
    else:
        named.append(path)
if named:
    with open(rendered, "a", encoding="utf-8") as f:
        f.write("\n# the project's paths of HUMAN_OWNED in gauntlet/hooks/guard.py\n")
        f.writelines(f"/{path} {owner}\n" for path in named)
    print("  CODEOWNERS: the project's paths of HUMAN_OWNED in gauntlet/hooks/guard.py - " + ", ".join(named))
if unwritten:
    print(f"  CODEOWNERS: no line for {', '.join(unwritten)} of HUMAN_OWNED in gauntlet/hooks/guard.py - CODEOWNERS "
          "cannot hold them literally (a space, a control character, *, ?, [, ! or a leading #); guard them on GitHub "
          "by hand")
PY
# the real directory of a path (docs/ may be a symbolic link), to delete nothing outside the project
inside_project() {
  local real
  real=$(cd "$(dirname "$1")" 2>/dev/null && pwd -P) || return 1
  case "$real/" in "$(pwd -P)/"*) return 0 ;; *) return 1 ;; esac
}
if [ -n "$codeowners" ] && [ ! -L "$codeowners" ] && cmp -s "$rendered" "$codeowners"; then
  # a re-run: the file is the kit's own, as this install writes it; a stale copy next to it goes
  if [ ! -e "$codeowners.gauntlet.new" ] && [ ! -L "$codeowners.gauntlet.new" ]; then
    :
  elif inside_project "$codeowners.gauntlet.new"; then
    rm -f "$codeowners.gauntlet.new"
  else
    echo "  refused to delete $codeowners.gauntlet.new (its directory lies outside the project)" >&2
  fi
  echo "  kept   $codeowners (already current)"
elif [ -L "$target" ] || [ -L "$(dirname "$target")" ]; then
  echo "  refused $target (a symbolic link; nothing is written through it)" >&2
else
  mkdir -p "$(dirname "$target")"
  cp "$rendered" "$target"
  if [ -n "$codeowners" ]; then
    echo "  review $target (merge the kit's owners into $codeowners; the existing file is untouched)"
  else
    echo "  added  $target"
  fi
  [ -n "$codeowner" ] || echo "  WARNING: $target names @<owner>: replace it with the owner (GAUNTLET_CODEOWNER=@name), GitHub skips the line otherwise"
fi
rm -f "$rendered"
# 5.0: every session loads the short rules of daily work, gauntlet/RULES.md; gauntlet/PROCESS.md is read by the refactor
# mode through gauntlet/REFACTOR.md and by the Antigravity adapter. The 4.x import line is replaced in place, every other
# line of the file stays as it is (bytes, line ends, order); a file without the import gets it as its first line, which
# lies outside any code block whatever the rest of the file holds.
if [ -f CLAUDE.md ]; then
  python3 - <<'PY'
import re
OLD, NEW = b"@gauntlet/CLAUDE.md", b"@gauntlet/RULES.md"
BOM = b"\xef\xbb\xbf"
# Claude Code skips imports in fenced code blocks and code spans. As in CommonMark: a fence opens with ``` or ~~~ (a
# backtick fence has no backtick in its info string), closes with the same character, as long or longer and nothing
# after it, and an unclosed fence runs to the end of the file; a code span opens with a run of n backticks and closes
# with the next run of exactly n inside the same paragraph (it may span lines); a run without its closer is text.
FENCE = re.compile(rb"^ {0,3}(`{3,}|~{3,})")
TICKS = re.compile(rb"`+")
with open("CLAUDE.md", "rb") as f:
    data = f.read()
bom = BOM if data.startswith(BOM) else b""
lines = data[len(bom):].splitlines(keepends=True)


def fenced_lines(lines):
    """Indexes of the lines that belong to a fenced code block, fences included."""
    inside, fence = set(), None
    for i, line in enumerate(lines):
        body = line.rstrip(b"\r\n")
        mark = FENCE.match(body)
        if fence is None:
            if mark and not (mark.group(1)[:1] == b"`" and b"`" in body[mark.end():]):
                fence = mark.group(1)
                inside.add(i)
            continue
        inside.add(i)
        if mark and mark.group(1)[:1] == fence[:1] and len(mark.group(1)) >= len(fence) and not body[mark.end():].strip():
            fence = None
    return inside


def span_lines(lines, fenced):
    """Indexes of the lines that lie wholly inside a code span opened on an earlier line of the same paragraph."""
    inside, paragraph = set(), []

    def close(paragraph):
        text = b"".join(lines[i] for i in paragraph)
        starts, offset = [], 0
        for i in paragraph:
            starts.append(offset)
            offset += len(lines[i])
        pos = 0
        while True:
            run = TICKS.search(text, pos)
            if run is None:
                return
            closer = next((m for m in TICKS.finditer(text, run.end()) if len(m.group()) == len(run.group())), None)
            if closer is None:
                pos = run.end()
                continue
            for k, i in enumerate(paragraph):
                if starts[k] >= run.end() and starts[k] + len(lines[i]) <= closer.start():
                    inside.add(i)
            pos = closer.end()

    for i, line in enumerate(lines):
        if i in fenced or not line.strip():
            close(paragraph)
            paragraph = []
        else:
            paragraph.append(i)
    close(paragraph)
    return inside


fenced = fenced_lines(lines)
code = fenced | span_lines(lines, fenced)
out, has_new, replaced = [], False, False
for i, line in enumerate(lines):
    body = line.rstrip(b"\r\n")
    if i not in code and body.rstrip(b" \t") in (OLD, NEW):
        body = body.rstrip(b" \t")
        replaced = replaced or body == OLD
        if has_new:                 # one import is enough: a second one, or the old one next to the new, goes
            continue
        has_new = True
        line = NEW + line[len(line.rstrip(b"\r\n")):]       # the line end stays, the trailing blanks go
    out.append(line)
if not has_new:
    eol = b"\r\n" if lines and lines[0].endswith(b"\r\n") else b"\n"
    out = [NEW + eol] + ([eol] if out else []) + out
with open("CLAUDE.md", "wb") as f:
    f.write(bom + b"".join(out))
if replaced:
    print("  updated CLAUDE.md (@gauntlet/CLAUDE.md -> @gauntlet/RULES.md)")
elif has_new:
    print("  kept   CLAUDE.md (already imports gauntlet/RULES.md)")
else:
    print("  added  @gauntlet/RULES.md to CLAUDE.md (as its first line)")
PY
else
  printf '@gauntlet/RULES.md\n' > CLAUDE.md
  echo "  added  CLAUDE.md"
fi
chmod +x gauntlet/hooks/*.py gauntlet/hooks/*.sh gauntlet/tools/report_check.py gauntlet/tools/prose_check.py gauntlet/tools/symbol_map.py gauntlet/tools/docs_registry.py gauntlet/tools/turbo.py gauntlet/tools/risk_map.py gauntlet/tools/ci_status.py gauntlet/install.sh 2>/dev/null || true
rm -rf gauntlet/claude gauntlet/ci
echo "  moved  gauntlet/claude and gauntlet/ci into place (sources removed)"

cat <<'NEXT'

Done. gauntlet/, .claude/, CLAUDE.md, CODEOWNERS, the kit's workflows and the other agent tools' files
(AGENTS.md, .codex/, .mcp.json and more - gauntlet/README.md, section 5) belong to the owner from now on. With
GAUNTLET_MODE=refactor the hooks are live and keep them read-only for agents; in the daily mode (GAUNTLET_MODE unset)
the hooks stay off, and GitHub guards these paths: the check `gauntlet kit unchanged` and the review of Code Owners.
Remaining steps (gauntlet/INSTALL.md): `git add -A`, commit, push, open the PR. After the merge the human makes
the checks `gauntlet` and `gauntlet kit unchanged` required for the base branch on GitHub, with GitHub Actions as
their source, and turns on "Require review from Code Owners" (gauntlet/README.md, section 5).
NEXT
if [ -e GEMINI.md ] || [ -L GEMINI.md ] || [ -e .agents ] || [ -L .agents ]; then
  cat <<'AGY'

Antigravity adapter detected (root GEMINI.md or .agents/ present; install.sh does not overwrite them):
copy gauntlet/adapters/antigravity/project/ into the repository root and run verify:
  cp gauntlet/adapters/antigravity/project/GEMINI.md GEMINI.md
  mkdir -p .agents && cp -R gauntlet/adapters/antigravity/project/.agents/. .agents/
  env -u GAUNTLET_GUARD python3 -I gauntlet/adapters/antigravity/agy_hooks.py verify
AGY
fi
python3 - <<'PY' || true
import json, shutil, subprocess

def repo_visibility():
    if shutil.which("gh") is None:
        return "unknown"
    try:
        r = subprocess.run(
            ["gh", "api", "repos/{owner}/{repo}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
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

vis = repo_visibility()
if vis == "public":
    print("\nPublic repository detected: configure a GitHub Actions policy for .github/workflows/gauntlet-kit.yml "
          "allowing\npull_request_target (Settings -> Actions -> Policies, or REST POST "
          "/repos/{owner}/{repo}/actions/policies with\nX-GitHub-Api-Version: 2026-03-10 - see gauntlet/INSTALL.md, "
          "step 8); without it, `gauntlet kit unchanged` will not\nstart on PRs.")
elif vis == "unknown":
    print("\nIf this repository is public on GitHub: configure a GitHub Actions policy for "
          ".github/workflows/gauntlet-kit.yml\nallowing pull_request_target (Settings -> Actions -> Policies, or REST "
          "POST /repos/{owner}/{repo}/actions/policies\nwith X-GitHub-Api-Version: 2026-03-10 - see "
          "gauntlet/INSTALL.md, step 8); without it, `gauntlet kit unchanged` will\nnot start on PRs. Private and "
          "internal repositories do not need this.")
PY
