#!/usr/bin/env python3
"""Antigravity CLI (agy) hooks -> the gauntlet's own hooks, unchanged.

Part of the Antigravity adapter (gauntlet/adapters/antigravity/agy_hooks.py). Owned by the human like the rest of
gauntlet/, so the CI check `gauntlet kit unchanged` covers it alongside root GEMINI.md and .agents/.

The script only translates. Every decision is made by gauntlet/hooks/guard.py, stop_gate.py and session_start.sh:
  - agy sends one JSON event on stdin (camelCase protojson): hookEventName, conversationId, cwd, workspacePaths,
    toolCall {name, args, id}, and for Stop continuationActive (or continuation_active). Wire paths may arrive as
    file:/// URIs, so every path argument is normalised with plain_path() before guard.py judges it;
  - agy reads one JSON object from stdout and exits 0: PreToolUse answers {"decision": "allow" | "deny", "reason": ...};
    Stop answers {"decision": "continue", "reason": ...} to keep the agent working, {} to let it stop;
  - guard.py 4.16.0 natively protects .agents/, GEMINI.md, AGENTS.md, .gemini/, ~/.gemini and ~/.agents without any
    monkey-patching of HUMAN_OWNED or USER_CONFIG. Only Context.features_dirs is cleared for the shared workspace hook
    while the specification is unfrozen, because agy does not pass the calling subagent's role to workspace hooks.

Subcommands:
  agy_hooks.py session-start
  agy_hooks.py pre-tool --role shared|main|specifier|hardener|reviewer
  agy_hooks.py stop --task gauntletFast [--max-attempts 3] [--timeout 1700] [--agent hardener]
  agy_hooks.py selftest [<project>]
  agy_hooks.py verify [--repo <project> | <project>]
  agy_hooks.py settings [--repo <project>]
"""
import contextlib
import datetime
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.realpath(__file__))
PROJECT_TEMPLATES = os.path.realpath(os.path.join(HERE, "project"))
SETTINGS_TEMPLATE = os.path.realpath(os.path.join(HERE, "settings.permissions.json"))
REPO_ROOT = os.path.realpath(os.path.join(HERE, "..", "..", ".."))
KIT_HOOKS = os.path.realpath(os.path.join(HERE, "..", "..", "hooks"))
AGY_VERSION = "1.5.22"
STATUS_FILE = "agy-session-status.txt"
RELEASE_FILE = "agy-last-stop.txt"

# Exact tool table for PreToolUse (decisions 2.3, 2.12, 2.13).
# Sources:
#   1. Live tool declarations of an Antigravity CLI session on agy 1.5.22 (Gemini 4 Carbon High, 2026-12-02),
#      builtin/skills/migrate-agent-settings/SKILL.md + agy-customizations/docs/hooks.md shipped in agy 1.5.22,
#      and live PreToolUse event log `logs/raw-hooks.jsonl` from `tests/agy_live.py` on agy 1.5.22 (2026-12-02,
#      hook runtime `/Library/Developer/CommandLineTools/usr/bin/python3` 3.9.6):
#        read_file(Path, StartLine, EndLine, ByteOffset), search_web(query, domain), ask_question(questions),
#        update_steps(steps), schedule(Prompt, DurationSeconds, CronExpression, IsDaemon, ...),
#        write_file(Path, Content, Append, Overwrite, ArtifactMetadata),
#        edit_file(Path, Target, Replacement, Edits, ArtifactMetadata),
#        run_command(CommandLine, WaitMsBeforeAsync [required, 500..10000 ms ceiling], BypassSandbox, IsDaemon, ...),
#        manage_task(Action: list|kill|status|send_input, Input, TaskId),
#        invoke_subagent(TypeName, Role, Prompt, Model, Workspace) — parameter `TypeName` verified in live
#          PreToolUse events (`logs/raw-hooks.jsonl`, scenarios L3 & L6 on agy 1.5.22: keys
#          `['Prompt', 'Role', 'TypeName', 'Workspace']`, decision 2.12),
#        send_message(Recipient, Message), manage_subagents(Action, ConversationIds),
#        define_subagent(...), run_workflow(...), swarm(...).
#   2. Antigravity App / IDE / Python SDK (antigravity-sdk-python 97c5c53) & agy 1.5.16-1.5.19 tool aliases:
#        view_file, view_file_outline, view_code_item, grep_search, find_by_name, list_dir, read_url_content,
#        command_status; write_to_file, replace_file_content, multi_replace_file_content, create_file, delete_file;
#        move_file, rename_file (refused: replace with `git mv` via `run_command`); send_command_input.
#   3. MCP tools: agy 1.5.22 docs (hooks.md, mcp_config.json) confirm permission grants `mcp(server/tool)` but do not
#      fix a closed PreToolUse `toolCall.name` prefix (`init.tools` also exposes internal `call_mcp_tool`), so MCP
#      tools remain unknown (refused fail-closed) until the owner adds the exact tool name here via a human PR.
TOOL_TABLE = {
    # read / UI / inspection — allowed
    "read_file": "read",
    "search_web": "read",
    "ask_question": "read",
    "update_steps": "read",
    "view_file": "read",
    "view_file_outline": "read",
    "view_code_item": "read",
    "grep_search": "read",
    "find_by_name": "read",
    "list_dir": "read",
    "read_url_content": "read",
    "command_status": "read",
    # file writes — every target path is judged by guard.py as Write (fail-closed if no path is present)
    "write_file": "write",
    "edit_file": "write",
    "write_to_file": "write",
    "replace_file_content": "write",
    "multi_replace_file_content": "write",
    "create_file": "write",
    "delete_file": "write",
    # file move / rename — refused; use `git mv <src> <dst>` via run_command so guard.py judges both paths
    "move_file": "move_file",
    "rename_file": "move_file",
    # shell execution — judged by guard.py as Bash (+ foreground gate check, decision 2.13)
    "run_command": "bash",
    # background task control — list/status/kill allowed; send_input refused (process_input)
    "manage_task": "manage_task",
    "schedule": "schedule",
    # input into an already running process — unconditionally refused
    "send_command_input": "process_input",
    # subagent invocation & inspection — ADAPTER_AGENTS via TypeName (decision 2.12); read/status only on manage_subagents
    "invoke_subagent": "invoke_subagent",
    "send_message": "send_message",
    "manage_subagents": "manage_subagents",
    # forbidden bypasses & features disabled in gauntlet sessions (decision 2.7)
    "define_subagent": "deny_policy",
    "run_workflow": "deny_policy",
    "swarm": "deny_policy",
}
ADAPTER_AGENTS = frozenset({
    "specifier",
    "hardener",
    "reviewer",
    "precheck-mapper",
    "precheck-framework",
    "precheck-critic",
    "precheck-refuter",
    "review-repro",
})
GATE_MIN_WAIT_MS = 10000
GATE_TASK_ANYWHERE_RE = re.compile(
    r"(?:^|[\s'\"(;`&|:])"
    r"(gauntlet(?!Info\b)[A-Za-z0-9_]*|mutationGate|gherkinMutation|gherkinMutants[A-Za-z0-9_]*|"
    r"acceptanceTest|acceptanceCheck|checkstyleGate|pmdGate|crapGate|dryGate|integrityCheck|archTest|testCensus|test)"
    r"(?=$|[\s'\");`&|])"
)
GRADLE_CMD_RE = re.compile(r"(?:^|[\s'\"(;`&|/\\])gradlew?(?:\.bat)?(?=$|[\s'\");`&|])")
RUN_LOGGED_RE = re.compile(r"stop_gate\.py\b.*--run-logged\b", re.S)
GATE_BG_WORD_RE = re.compile(r"(?:^|[\s'\"(;`&|/\\])(nohup|setsid|disown)(?=$|[\s'\");`&|])")
GATE_BG_AMP_RE = re.compile(r"(?<![&<>|])&(?!&|>)")
PATH_KEY = re.compile(r"(?:file|path)s?$", re.I)
PERMISSION_RULE = re.compile(r"^([a-z_]+)\((.*)\)$", re.S)
NON_PATH_PERMISSION_ACTIONS = frozenset({"command", "mcp", "read_url"})


def main(argv):
    if not argv:
        return answer({})
    command, rest = argv[0], argv[1:]
    if command == "selftest":
        return selftest(rest[0] if rest else os.getcwd())
    if command == "verify":
        return verify(rest)
    if command == "settings":
        return emit_settings(rest)
    event = read_event()
    project = project_of(event)
    try:
        if command == "pre-tool":
            return answer(pre_tool(event, project, option(rest, "--role", "shared")))
        if command == "stop":
            return answer(stop(event, project, rest))
        if command == "session-start":
            return answer(session_start(event, project))
    except Exception as error:       # fail-closed on pre-tool; log in agy's hook stderr
        sys.stderr.write(f"[gauntlet agy] {command} failed: {error!r}\n")
        if command == "pre-tool":
            return answer({"decision": "deny", "reason": f"[gauntlet agy] internal pre-tool error: {error!r}"})
        return answer({})
    return answer({})


def answer(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    return 0


def read_event():
    try:
        event = json.load(sys.stdin)
        return event if isinstance(event, dict) else {}
    except Exception:
        return {}


def option(args, name, default):
    return args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else default


def has_gauntlet_kit(path):
    return bool(path) and (
        os.path.isfile(os.path.join(path, "gauntlet", "config", "gauntlet.properties"))
        or os.path.isfile(os.path.join(path, "gauntlet", "adapters", "antigravity", "agy_hooks.py"))
    )


def project_of(event):
    raw_paths = [plain_path(p) for p in (event.get("workspacePaths") or []) if isinstance(p, str) and p]
    ecwd = plain_path(event.get("cwd") or "") if isinstance(event.get("cwd"), str) else ""
    probe_cwd = os.path.realpath(ecwd or os.getcwd())
    best_ws, best_len = None, -1
    for p in raw_paths:
        rp = os.path.realpath(p)
        if not has_gauntlet_kit(rp):
            continue
        try:
            if os.path.commonpath([probe_cwd, rp]) == rp and len(rp) > best_len:
                best_ws, best_len = p, len(rp)
        except ValueError:
            pass
    if best_ws:
        return best_ws
    for cand in (ecwd, *raw_paths, os.getcwd(), REPO_ROOT):
        if isinstance(cand, str) and cand:
            real = os.path.realpath(cand)
            if has_gauntlet_kit(real):
                return real
    return (raw_paths[0] if raw_paths else None) or plain_path(event.get("cwd") or os.getcwd())


def plain_path(value):
    """A path argument as a filesystem path. A file:/// URI left as it is reads to guard.py as a relative path
    ("file:/home/...") that lies under no protected prefix, so it would pass every check."""
    text = str(value)
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() == "file":
        return urllib.request.url2pathname(parsed.path) or text
    return text


def parse_tool_call(event):
    call = event.get("toolCall")
    if not isinstance(call, dict):
        return None, None, "PreToolUse event has no toolCall object"
    name = call.get("name")
    if not isinstance(name, str) or not name.strip():
        return None, None, "PreToolUse toolCall has no tool name"
    raw_args = call.get("args")
    if raw_args is None:
        return name.strip(), {}, None
    if isinstance(raw_args, str):
        if not raw_args.strip():
            return name.strip(), {}, None
        try:
            raw_args = json.loads(raw_args)
        except ValueError:
            return None, None, f"PreToolUse toolCall {name!r} has malformed JSON args"
    if not isinstance(raw_args, dict):
        return None, None, f"PreToolUse toolCall {name!r} args is not an object"
    return name.strip(), raw_args, None


# ----------------------------------------------------------------------------- PreToolUse -> guard.py

def load_guard(role, main_call=False, daily=False):
    saved = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("gauntlet_guard", os.path.join(KIT_HOOKS, "guard.py"))
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
    finally:
        sys.dont_write_bytecode = saved
    if not daily and role == "shared" and not main_call:
        # Workspace hooks run for subagents too, without naming the subagent role (#922, #1527), while main calls in
        # agy >= 1.5.22 carry conversationId == rootConversationId (main_call=True -> guard keeps features_dirs and
        # refuses the main agent before freeze). For subagent calls (conversationId != rootConversationId) or older agy
        # without rootConversationId, feature files before freeze are left to the roles' own hooks; once frozen they
        # are closed for everyone.
        kit_init = guard.Context.__init__

        def init(self, project, profile="full"):
            kit_init(self, project, profile=profile)
            if not self.frozen:
                self.features_dirs = ()

        guard.Context.__init__ = init
    return guard


def extract_write_paths(args):
    paths, seen = [], set()

    def add(val):
        p = plain_path(val)
        if p and p not in seen:
            seen.add(p)
            paths.append(p)

    for key, val in args.items():
        if key in ("Edits", "edits") and isinstance(val, list):
            for entry in val:
                if isinstance(entry, dict):
                    for ek, ev in entry.items():
                        if PATH_KEY.search(str(ek)):
                            if not isinstance(ev, str) or not ev.strip():
                                return None, f"empty or non-string path in {key}.{ek}"
                            add(ev)
            continue
        if not PATH_KEY.search(str(key)):
            continue
        if isinstance(val, str):
            if not val.strip():
                return None, f"empty path in {key}"
            add(val)
        elif isinstance(val, list):
            if not val:
                return None, f"empty path list in {key}"
            for item in val:
                if not isinstance(item, str) or not item.strip():
                    return None, f"empty or non-string entry in {key}"
                add(item)
        elif val is not None:
            return None, f"non-string path argument {key}"
    if not paths:
        return None, "no file path argument provided"
    return paths, None


def ask_guard(guard, event, project):
    stdin, stdout = sys.stdin, io.StringIO()
    previous = os.environ.get("CLAUDE_PROJECT_DIR")
    os.environ["CLAUDE_PROJECT_DIR"] = project
    try:
        sys.stdin = io.StringIO(json.dumps(event))
        with contextlib.redirect_stdout(stdout):
            guard.main()
    finally:
        sys.stdin = stdin
        if previous is None:
            os.environ.pop("CLAUDE_PROJECT_DIR", None)
        else:
            os.environ["CLAUDE_PROJECT_DIR"] = previous
    text = stdout.getvalue().strip()
    if not text:
        return None
    out = json.loads(text).get("hookSpecificOutput") or {}
    return out.get("permissionDecisionReason") if out.get("permissionDecision") == "deny" else None


def detect_gate_task(cmd):
    text = cmd or ""
    if not (GRADLE_CMD_RE.search(text) or RUN_LOGGED_RE.search(text)):
        return None
    m = GATE_TASK_ANYWHERE_RE.search(text)
    return m.group(1) if m else None


def detect_gate_background(cmd):
    text = cmd or ""
    m_word = GATE_BG_WORD_RE.search(text)
    if m_word:
        return m_word.group(1)
    if GATE_BG_AMP_RE.search(text):
        return "&"
    return None


def in_sandbox_session(event):
    if isinstance(event.get("sandbox"), bool):
        return event["sandbox"]
    env_flag = os.environ.get("GAUNTLET_AGY_SANDBOX", "").strip().lower()
    if env_flag in ("1", "true", "on", "yes"):
        return True
    if env_flag in ("0", "false", "off", "no"):
        return False
    if sys.argv[1:2] == ["selftest"]:
        return False
    pid = os.getppid()
    saw_agy, settings_vals = False, []
    for _ in range(10):
        if not pid or pid <= 1:
            break
        try:
            proc = subprocess.run(["ps", "-o", "ppid=,args=", "-p", str(pid)], capture_output=True, text=True)
        except OSError:
            return True
        line = (proc.stdout or "").strip()
        if not line:
            break
        parts = line.split(None, 1)
        next_pid = int(parts[0]) if parts and parts[0].isdigit() else 0
        cmdline = parts[1] if len(parts) > 1 else ""
        if "tests/run.py" in cmdline or "test_agy_hooks.py" in cmdline:
            return False
        try:
            toks = shlex.split(cmdline, posix=True)
        except ValueError:
            toks = cmdline.split()
        exe = os.path.basename(toks[0]) if toks else ""
        if "--sandbox" in toks or any(t.startswith("--sandbox=") and t.split("=", 1)[1].lower() == "true" for t in toks):
            return True
        if any(t.startswith("--sandbox=") and t.split("=", 1)[1].lower() == "false" for t in toks):
            return False
        if exe == "agy" or exe.startswith("antigravity"):
            saw_agy = True
            for i, tok in enumerate(toks):
                if tok == "--settings" and i + 1 < len(toks):
                    settings_vals.append(toks[i + 1])
                elif tok.startswith("--settings="):
                    settings_vals.append(tok.split("=", 1)[1])
        pid = next_pid
    for sval in settings_vals:
        try:
            sdoc = json.loads(sval) if sval.lstrip().startswith("{") else json.load(open(sval, encoding="utf-8"))
            if isinstance(sdoc, dict) and "enableTerminalSandbox" in sdoc:
                return bool(sdoc.get("enableTerminalSandbox"))
        except Exception:
            pass
    if saw_agy and not settings_vals:
        user_cfg = os.path.expanduser("~/.gemini/antigravity-cli/settings.json")
        if os.path.isfile(user_cfg):
            try:
                with open(user_cfg, encoding="utf-8") as f:
                    return bool(json.load(f).get("enableTerminalSandbox"))
            except Exception:
                return False
    return False


def check_bypass_sandbox(args, role, event):
    bypass_vals = [args[k] for k in ("BypassSandbox", "bypassSandbox", "bypass_sandbox") if k in args]
    if not any(v not in (None, False) for v in bypass_vals):
        return None
    if role == "reviewer":
        return "[gauntlet agy] BypassSandbox в run_command запрещён для агентов только для чтения (reviewer и карточки)"
    if in_sandbox_session(event):
        return "[gauntlet agy] BypassSandbox в run_command запрещён, когда прогон запущен в песочнице (--sandbox)"
    if any(not isinstance(v, bool) for v in bypass_vals if v is not None):
        return "[gauntlet agy] BypassSandbox в run_command должен быть булевым значением"
    return None


def check_foreground_gate(cmd, args):
    gate_task = detect_gate_task(cmd)
    if not gate_task:
        return None
    bg = detect_gate_background(cmd)
    if bg:
        return (
            f"[gauntlet agy] гейты запускаются только на переднем плане (решение 2.13): фоновый запуск ({bg!r}: "
            f"&, nohup, setsid, disown) для задачи {gate_task} запрещён — запускай без ухода в фон с числовым "
            f"параметром WaitMsBeforeAsync не меньше {GATE_MIN_WAIT_MS} (максимум agy {AGY_VERSION})"
        )
    wait_ms = args.get("WaitMsBeforeAsync")
    is_daemon = any(args.get(k) not in (None, False) for k in ("IsDaemon", "isDaemon", "is_daemon"))
    valid_wait = isinstance(wait_ms, int) and not isinstance(wait_ms, bool) and wait_ms >= GATE_MIN_WAIT_MS
    if is_daemon or not valid_wait:
        return (
            f"[gauntlet agy] гейты запускаются на переднем плане (решение 2.13): для задачи {gate_task} укажи в "
            f"run_command числовой параметр WaitMsBeforeAsync не меньше {GATE_MIN_WAIT_MS} (максимум agy "
            f"{AGY_VERSION} — {GATE_MIN_WAIT_MS} мс) без IsDaemon; если прогон длится дольше 10 с и переходит в "
            f"фоновую задачу, дождись завершения через manage_task(Action=\"status\") и приложи сводку "
            f"`--run-logged`"
        )
    return None


def pre_tool(event, project, role):
    name, args, err = parse_tool_call(event)
    if err:
        return {"decision": "deny", "reason": f"[gauntlet agy] {err}"}
    if os.environ.get("GAUNTLET_GUARD", "").lower() == "off":
        return {"decision": "allow"}
    mode, _ = agy_mode()
    daily = mode == "daily"
    kind = TOOL_TABLE.get(name)
    if kind is None:
        return {
            "decision": "deny",
            "reason": (
                f"[gauntlet agy] unknown tool {name!r} (table checked against agy {AGY_VERSION}): refused fail-closed. "
                f"To allow or judge this tool (for example an MCP tool), add {name!r} to TOOL_TABLE in "
                f"gauntlet/adapters/antigravity/agy_hooks.py via an owner PR."
            ),
        }
    if kind == "read":
        return {"decision": "allow"}
    if kind == "send_message":
        if daily:
            return {
                "decision": "deny",
                "reason": (
                    "[gauntlet agy] send_message отключён в режиме daily: сабагенты используются только при "
                    "GAUNTLET_MODE=refactor"
                ),
            }
        conv_id = str(event.get("conversationId") or "").strip()
        root_id = str(event.get("rootConversationId") or "").strip()
        recipient = str(args.get("Recipient") or args.get("recipient") or "").strip()
        msg = args.get("Message") if "Message" in args else args.get("message")
        if conv_id and root_id and conv_id != root_id and recipient == root_id and isinstance(msg, str) and msg.strip():
            return {"decision": "allow"}
        return {
            "decision": "deny",
            "reason": (
                "[gauntlet agy] send_message сабагенту или другой беседе запрещён (как send_input): разрешён только "
                "возврат итогового сообщения дочернего сабагента родительской беседе (Recipient == rootConversationId)"
            ),
        }
    if kind == "manage_subagents":
        if daily:
            return {
                "decision": "deny",
                "reason": (
                    "[gauntlet agy] manage_subagents отключён в режиме daily: сабагенты используются только при "
                    "GAUNTLET_MODE=refactor"
                ),
            }
        action = str(args.get("Action") or args.get("action") or "").strip().lower()
        allowed_keys = {"action", "conversationids", "conversation_ids", "conversationid", "conversation_id"}
        extra_keys = sorted(k for k, v in args.items() if str(k).lower() not in allowed_keys and v is not None)
        if action not in ("list", "status") or extra_keys:
            return {
                "decision": "deny",
                "reason": (
                    f"[gauntlet agy] manage_subagents(Action={action!r}) запрещён: разрешены только чтение и статус "
                    f"(list, status); создание, определение, ввод, управление и смена инструкций отклоняются "
                    f"(решение 2.12)"
                ),
            }
        return {"decision": "allow"}
    if kind == "move_file":
        return {
            "decision": "deny",
            "reason": (
                f"[gauntlet agy] {name} отключён: имена параметров источника и назначения меняются между версиями "
                f"Antigravity; используй `git mv <откуда> <куда>` через run_command — его судит guard.py"
            ),
        }
    if kind == "invoke_subagent":
        if daily:
            return {
                "decision": "deny",
                "reason": (
                    "[gauntlet agy] сабагенты отключены в режиме daily (решение 12.5): работай напрямую в основной "
                    "сессии; роли .agents/ используются только при GAUNTLET_MODE=refactor"
                ),
            }
        if role in ("specifier", "hardener", "reviewer"):
            return {"decision": "deny", "reason": f"[gauntlet agy] сабагенту роли {role} запрещено вызывать сабагентов"}
        model_vals = [args[k] for k in ("Model", "model") if k in args]
        if any(not (v is None or (isinstance(v, str) and v == "")) for v in model_vals):
            return {
                "decision": "deny",
                "reason": (
                    "[gauntlet agy] параметр Model в invoke_subagent запрещён (решение 2.4): не передавай непустой "
                    "Model — сабагент наследует модель сессии, заданную владельцем флагом --model"
                ),
            }
        sub_type = args.get("TypeName")
        if not isinstance(sub_type, str) or not sub_type.strip() or sub_type not in ADAPTER_AGENTS:
            shown = sub_type if isinstance(sub_type, str) and sub_type.strip() else "<без типа>"
            return {
                "decision": "deny",
                "reason": (
                    f"[gauntlet agy] сабагент {shown} вне агентов набора: agy не сообщает хуку, кто вызвал "
                    f"инструмент (#922, #1527), и guard принял бы его за основного агента — запуск turbo.py и CLI "
                    f"вендоров, запись кода"
                ),
            }
        return {"decision": "allow"}
    if kind == "schedule":
        if args.get("IsDaemon") or args.get("CronExpression"):
            return {"decision": "deny", "reason": "[gauntlet agy] recurring or daemon schedules are disabled in gauntlet"}
        return {"decision": "allow"}
    if kind == "process_input":
        return {"decision": "deny", "reason": f"[gauntlet agy] {name} sends input to a running process and is refused"}
    if kind == "manage_task":
        action = str(args.get("Action") or args.get("action") or "").strip().lower()
        if action == "send_input" or args.get("Input") is not None or action not in ("list", "status", "kill"):
            return {"decision": "deny",
                    "reason": f"[gauntlet agy] manage_task(Action={action!r}) sends input to a running process and is refused"}
        return {"decision": "allow"}
    if kind == "deny_policy":
        return {"decision": "deny", "reason": f"[gauntlet agy] tool {name!r} is disabled in gauntlet sessions"}
    session_id = event.get("conversationId") or "agy"
    agent_fields = {} if daily else ({"agent_type": role} if role in ("specifier", "hardener", "reviewer") else {})
    profile_fields = {"profile": "daily"} if daily else {}
    raw_conv, raw_root = event.get("conversationId"), event.get("rootConversationId")
    conv_id = raw_conv.strip() if isinstance(raw_conv, str) else ""
    root_id = raw_root.strip() if isinstance(raw_root, str) else ""
    main_call = bool(conv_id and root_id and conv_id == root_id)
    guard = load_guard(role, main_call=main_call, daily=daily)
    if kind == "bash":
        cmd = args.get("CommandLine") if "CommandLine" in args else args.get("command")
        if not isinstance(cmd, str):
            return {"decision": "deny", "reason": f"[gauntlet agy] {name} has no string CommandLine"}
        cwd = plain_path(args.get("Cwd") or args.get("cwd") or event.get("cwd") or project)
        kit_ev = dict({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd},
                       "cwd": cwd, "session_id": session_id, "vendor": "agy"}, **agent_fields, **profile_fields)
        reason = ask_guard(guard, kit_ev, project)
        if reason:
            return {"decision": "deny", "reason": reason}
        bypass_reason = check_bypass_sandbox(args, "" if daily else role, event)
        if bypass_reason:
            return {"decision": "deny", "reason": bypass_reason}
        fg_reason = check_foreground_gate(cmd, args)
        return {"decision": "deny", "reason": fg_reason} if fg_reason else {"decision": "allow"}
    paths, path_err = extract_write_paths(args)
    if path_err:
        return {"decision": "deny", "reason": f"[gauntlet agy] {name}: {path_err}"}
    cwd = plain_path(event.get("cwd") or project)
    for path in paths:
        kit_ev = dict({"hook_event_name": "PreToolUse", "tool_name": "Write", "tool_input": {"file_path": path},
                       "cwd": cwd, "session_id": session_id}, **agent_fields, **profile_fields)
        reason = ask_guard(guard, kit_ev, project)
        if reason:
            return {"decision": "deny", "reason": reason}
    return {"decision": "allow"}


# ----------------------------------------------------------------------------- Stop -> stop_gate.py

def stop(event, project, args):
    agent = option(args, "--agent", "")
    if "--agent" in args:
        at = args.index("--agent")
        args = args[:at] + args[at + 2:]
    mode, _ = agy_mode()
    daily = mode == "daily"
    if daily and agent:
        return {}
    exec_num = event.get("executionNum")
    cont = bool(
        event.get("continuationActive")
        or event.get("continuation_active")
        or (isinstance(exec_num, int) and not isinstance(exec_num, bool) and exec_num > 0)
    )
    kit_event = {"hook_event_name": "Stop", "session_id": event.get("conversationId") or "agy", "cwd": project,
                 "stop_hook_active": cont, "vendor": "agy"}
    if daily:
        kit_event["profile"] = "daily"
    if agent:
        # A role's own Stop hook (the hardener's mutationGate) is the kit's SubagentStop, with its own agent_id so
        # it never shares stop_gate.py's attempt counter or last-stop mark with the workspace Stop hook.
        kit_event.update(hook_event_name="SubagentStop", agent_id=agent, agent_type=agent)
    env = dict(os.environ, CLAUDE_PROJECT_DIR=project)
    proc = subprocess.run([sys.executable, "-I", "-B", os.path.join(KIT_HOOKS, "stop_gate.py")] + args,
                          input=json.dumps(kit_event), capture_output=True, text=True, env=env, cwd=project)
    if proc.returncode == 2:
        return {"decision": "continue", "reason": proc.stderr.strip() or "[gauntlet] the gate is RED: fix it."}
    note = system_message(proc.stdout)
    if note:
        sys.stderr.write(note + "\n")
        keep(project, RELEASE_FILE, note)
    return {}


def system_message(stdout):
    for line in (stdout or "").splitlines():
        try:
            message = json.loads(line).get("systemMessage")
        except (ValueError, AttributeError):
            continue
        if message:
            return message
    return ""


def keep(project, name, text):
    state = subprocess.run(["git", "rev-parse", "--git-path", "gauntlet-hook"], cwd=project,
                           capture_output=True, text=True).stdout.strip()
    if not state:
        return
    path = state if os.path.isabs(state) else os.path.join(project, state)
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, name), "w", encoding="utf-8") as f:
        f.write(text.rstrip("\n") + "\n")


# ----------------------------------------------------------------------------- SessionStart -> session_start.sh

def agy_mode():
    """Return ('daily', None) when GAUNTLET_MODE is unset or exactly 'daily'; ('refactor', None) for 'refactor';
    ('refactor', warning) for any other value (5.2.0, contract items 1 and 13.2)."""
    if "GAUNTLET_MODE" not in os.environ:
        return "daily", None
    raw = os.environ["GAUNTLET_MODE"]
    if raw == "daily":
        return "daily", None
    if raw == "refactor":
        return "refactor", None
    shown = re.sub(r"[\x00-\x1f]", "", raw)
    return "refactor", f"WARNING: GAUNTLET_MODE='{shown}' is neither daily nor refactor, the checks stay on"


def agy_status_line(mode, warning=None):
    if mode == "daily":
        guard_word = "off" if os.environ.get("GAUNTLET_GUARD", "").lower() == "off" else "daily"
        stop_word = "off" if os.environ.get("GAUNTLET_STOP_HOOK", "").lower() == "off" else "gauntletFast"
        return f"[gauntlet] daily - rules: gauntlet/RULES.md; gate: gauntletFast; guard: {guard_word}; stop: {stop_word}"
    line = "[gauntlet] refactor - process: gauntlet/PROCESS.md and gauntlet/adapters/antigravity/refactor.md; hooks: full"
    return f"{line}; {warning}" if warning else line


def session_start(event, project):
    kit_event = {"hook_event_name": "SessionStart", "session_id": event.get("conversationId") or "agy",
                 "cwd": project, "source": "startup"}
    env = dict(os.environ, CLAUDE_PROJECT_DIR=project)
    proc = subprocess.run(["bash", os.path.join(KIT_HOOKS, "session_start.sh"), "--agy"], input=json.dumps(kit_event),
                          capture_output=True, text=True, env=env, cwd=project, timeout=170)
    status = (proc.stdout or "").strip()
    if not status:
        mode, warning = agy_mode()
        status = f"{agy_status_line(mode, warning)}\n[gauntlet] SessionStart printed nothing"
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    keep(project, STATUS_FILE, f"{status}\nwritten: {stamp}; conversation: {kit_event['session_id']}")
    return {}


# ----------------------------------------------------------------------------- settings & verify

def resolve_repo_arg(args, allow_cwd_fallback=False):
    repo = None
    i = 0
    while i < len(args):
        if args[i] == "--repo":
            if i + 1 >= len(args) or not args[i + 1].strip():
                return None, "missing path after --repo"
            repo = args[i + 1]
            i += 2
        elif args[i].startswith("-"):
            return None, f"unknown option: {args[i]}"
        elif repo is None:
            repo = args[i]
            i += 1
        else:
            return None, f"unexpected argument: {args[i]}"
    if repo is not None:
        expanded = os.path.expanduser(repo)
        return os.path.abspath(expanded), None
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
    if top:
        return os.path.abspath(top), None
    if allow_cwd_fallback:
        return os.path.abspath(os.getcwd()), None
    return None, "not inside a git repository; pass --repo <path>"


def substitute_placeholders(node, repo, home):
    if isinstance(node, str):
        return node.replace("<REPO>", repo).replace("<HOME>", home)
    if isinstance(node, list):
        return [substitute_placeholders(item, repo, home) for item in node]
    if isinstance(node, dict):
        return {key: substitute_placeholders(val, repo, home) for key, val in node.items()}
    return node


def validate_rendered_settings(doc):
    text = json.dumps(doc, ensure_ascii=False)
    leftover = re.search(r"<[A-Za-z_][A-Za-z0-9_]*>", text)
    if leftover:
        return f"unresolved placeholder {leftover.group(0)} in settings"
    perms = doc.get("permissions")
    if not isinstance(perms, dict):
        return "settings has no permissions object"
    for section in ("allow", "ask", "deny"):
        entries = perms.get(section) or []
        if not isinstance(entries, list):
            return f"permissions.{section} is not a list"
        for rule in entries:
            if not isinstance(rule, str):
                return f"non-string permission rule in {section}: {rule!r}"
            m = PERMISSION_RULE.match(rule)
            if not m:
                return f"malformed permission rule in {section}: {rule!r}"
            action, target = m.group(1), m.group(2)
            if action in NON_PATH_PERMISSION_ACTIONS:
                continue
            if not target or target.startswith("~") or "<" in target or ">" in target or not os.path.isabs(target):
                return f"non-absolute path rule in permissions.{section}: {rule}"
    return None


def emit_settings(args):
    repo, err = resolve_repo_arg(args, allow_cwd_fallback=False)
    if err:
        sys.stderr.write(f"[gauntlet agy] settings: {err}\n")
        return 1
    repo = repo.rstrip(os.sep) or os.sep
    home = os.path.abspath(os.path.expanduser("~")).rstrip(os.sep) or os.sep
    if not os.path.isabs(repo) or not os.path.isabs(home):
        sys.stderr.write("[gauntlet agy] settings: resolved repo or home path is not absolute\n")
        return 1
    if not os.path.isfile(SETTINGS_TEMPLATE):
        sys.stderr.write(f"[gauntlet agy] settings: template missing at {SETTINGS_TEMPLATE}\n")
        return 1
    try:
        with open(SETTINGS_TEMPLATE, encoding="utf-8") as f:
            template = json.load(f)
    except Exception as exc:
        sys.stderr.write(f"[gauntlet agy] settings: invalid template JSON: {exc}\n")
        return 1
    rendered = substitute_placeholders(template, repo, home)
    problem = validate_rendered_settings(rendered)
    if problem:
        sys.stderr.write(f"[gauntlet agy] settings: {problem}\n")
        return 1
    sys.stdout.write(json.dumps(rendered, indent=2, ensure_ascii=False) + "\n")
    return 0


def _validate_features_config(project):
    """Reject acceptance.features resolving to a build root (., ./, module root) or outside the build (18.2)."""
    guard = load_guard("shared")
    root_props = guard.read_properties(os.path.join(project, "gauntlet/config/gauntlet.properties"))
    modules = guard.module_dirs_of(root_props.get("module")) or ["."]
    errors = []
    for mod in modules:
        props = dict(root_props)
        if mod != ".":
            mod_props_path = os.path.join(project, "gauntlet/config", mod, "gauntlet.properties")
            if os.path.isfile(mod_props_path):
                props.update(guard.read_properties(mod_props_path))
        raw = props.get("acceptance.features", "").strip()
        if not raw:
            continue
        build_dir = os.path.realpath(project if mod == "." else os.path.join(project, mod))
        target = os.path.normpath(raw if os.path.isabs(raw) else os.path.join(build_dir, raw))
        try:
            rel = os.path.relpath(target, build_dir)
        except ValueError:
            rel = ".."
        if rel == "." or rel == ".." or rel.startswith(".." + os.sep):
            where = "gauntlet/config/gauntlet.properties" if mod == "." else f"module '{mod}'"
            errors.append(
                f"gauntlet: acceptance.features '{raw}' ({where}) must be a subdirectory of the build "
                f"(not '.' or outside the build)"
            )
    return errors


def verify(args):
    project, err = resolve_repo_arg(args, allow_cwd_fallback=True)
    if err:
        sys.stderr.write(f"[gauntlet agy] verify: {err}\n")
        return 1
    project = os.path.realpath(project)
    if not os.path.isdir(PROJECT_TEMPLATES):
        print(f"MISSING template directory: {PROJECT_TEMPLATES}")
        return 1
    templates = []
    for d, dirs, names in os.walk(PROJECT_TEMPLATES):
        dirs[:] = [sub for sub in dirs if sub != "__pycache__"]
        for n in names:
            if n.endswith((".pyc", ".pyo")):
                continue
            templates.append(os.path.relpath(os.path.join(d, n), PROJECT_TEMPLATES).replace(os.sep, "/"))
    templates.sort()
    if not templates:
        print(f"EMPTY template directory: {PROJECT_TEMPLATES}")
        return 1
    diffs = []
    for rel in templates:
        with open(os.path.join(PROJECT_TEMPLATES, rel), "rb") as f:
            expected = f.read()
        target = os.path.join(project, rel)
        if not os.path.isfile(target) or os.path.islink(target):
            diffs.append(rel)
            print(f"MISSING {rel}")
        else:
            with open(target, "rb") as f:
                actual = f.read()
            if actual != expected:
                diffs.append(rel)
                print(f"DIFF {rel}")
    try:
        root_entries = sorted(os.listdir(project))
    except OSError:
        root_entries = []
    for entry in root_entries:
        if entry.lower() == "agents.md":
            print(f"WARNING: {entry} is present at repository root — Antigravity loads both {entry} and GEMINI.md")
    if diffs:
        print(f"verify: FAILED ({len(diffs)} root file discrepancy(s), selftest skipped)")
        return 1
    cfg_errors = _validate_features_config(project)
    if cfg_errors:
        for msg in cfg_errors:
            print(f"CONFIG ERROR {msg}")
        print(f"verify: FAILED ({len(cfg_errors)} config error(s), selftest skipped)")
        return 1
    rc = selftest(project)
    if rc != 0:
        print(f"verify: FAILED (0 root file discrepancy(s), selftest rc={rc})")
        return 1
    print(f"verify: PASSED ({len(templates)} root files match project/ byte for byte)")
    return 0


# ----------------------------------------------------------------------------- selftest

def selftest(project):
    """Run in a checkout with the kit installed: what this wrapper relies on in guard.py, and daily/refactor hooks."""
    saved_env = {k: os.environ.pop(k) for k in ("GAUNTLET_GUARD", "GAUNTLET_STOP_HOOK", "GAUNTLET_MODE")
                 if k in os.environ}
    try:
        os.environ["GAUNTLET_MODE"] = "refactor"
        rc_refactor = _run_selftest(project)
        rc_wrap_refactor = _check_pretool_wrapper(project, "refactor")
        os.environ.pop("GAUNTLET_MODE", None)
        rc_daily = _run_daily_selftest(project)
        rc_wrap_daily = _check_pretool_wrapper(project, "daily")
        return 0 if (rc_refactor == 0 and rc_wrap_refactor == 0 and rc_daily == 0 and rc_wrap_daily == 0) else 1
    finally:
        os.environ.pop("GAUNTLET_MODE", None)
        os.environ.update(saved_env)


def _run_selftest(project):
    project = os.path.realpath(project)
    failures = []
    guard = load_guard("shared")
    for name in ("Context", "main"):
        if not hasattr(guard, name):
            failures.append(f"guard.py has no {name}: the wrapper must be updated with the kit")
    if hasattr(guard, "Context") and not hasattr(guard.Context, "__init__"):
        failures.append("guard.Context has no __init__")
    ctx = guard.Context(project)
    if not hasattr(ctx, "features_dirs") or not hasattr(type(ctx), "frozen"):
        failures.append("guard.Context has no features_dirs/frozen: the shared role cannot be built")

    def decide(role, name, args, extra_event=None, drop_keys=()):
        event = {"hookEventName": "PreToolUse", "conversationId": "selftest", "rootConversationId": "selftest",
                 "cwd": project, "workspacePaths": [project], "toolCall": {"name": name, "args": args, "id": "t"}}
        if extra_event:
            event.update(extra_event)
        for k in drop_keys:
            event.pop(k, None)
        return pre_tool(event, project, role)["decision"]

    if pre_tool({"hookEventName": "PreToolUse", "cwd": project}, project, "shared")["decision"] != "deny":
        failures.append("pre-tool without toolCall was not denied")
    if decide("shared", "run_command", {"CommandLine": "true", "BypassSandbox": True, "Cwd": project},
              {"sandbox": True}) != "deny":
        failures.append("BypassSandbox=True in sandbox session was not denied")
    if decide("hardener", "send_message", {"Recipient": "root-1", "Message": "done"},
              {"conversationId": "sub-1", "rootConversationId": "root-1"}) != "allow":
        failures.append("subagent send_message to rootConversationId was not allowed")

    home_gemini = os.path.expanduser("~/.gemini")
    home_agents = os.path.expanduser("~/.agents")
    cases = [
        ("shared", "write_file", {"Path": os.path.join(project, "gauntlet/config/gauntlet.properties")}, "deny"),
        ("shared", "edit_file", {"Path": os.path.join(project, "GEMINI.md")}, "deny"),
        ("shared", "write_file", {"Path": os.path.join(project, "AGENTS.md")}, "deny"),
        ("shared", "write_file", {"Path": os.path.join(project, ".agents/hooks.json")}, "deny"),
        ("shared", "write_file", {"Path": os.path.join(project, ".gemini/config.json")}, "deny"),
        ("shared", "write_file", {"Path": os.path.join(home_gemini, "antigravity-cli/settings.json")}, "deny"),
        ("shared", "create_file", {"path": os.path.join(home_agents, "skills/x/SKILL.md")}, "deny"),
        ("shared", "run_command", {"CommandLine": "sed -i s/8/80/ gauntlet/config/gauntlet.properties", "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "echo '{}' > .agents/hooks.json", "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "git push --force origin HEAD", "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "gh pr merge 7", "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "./gradlew gauntletFast --continue", "WaitMsBeforeAsync": 10000, "Cwd": project}, "allow"),
        ("shared", "run_command", {"CommandLine": "./gradlew gauntletFast --continue", "WaitMsBeforeAsync": 5000, "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "./gradlew gauntletFast --continue", "WaitMsBeforeAsync": "10000", "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "./gradlew gauntletFast --continue", "WaitMsBeforeAsync": "500", "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "./gradlew mutationGate", "WaitMsBeforeAsync": 500, "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "./gradlew gherkinMutation", "WaitMsBeforeAsync": 10000, "IsDaemon": True, "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "./gradlew acceptanceTest", "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "sh -c './gradlew gauntletFast'", "WaitMsBeforeAsync": 500, "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "bash -lc \"./gradlew gauntletFast\"", "WaitMsBeforeAsync": 500, "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "(./gradlew gauntletFast)", "WaitMsBeforeAsync": 500, "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "gradle gauntletFast", "WaitMsBeforeAsync": 500, "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "gradle gauntletFast", "WaitMsBeforeAsync": 10000, "Cwd": project}, "allow"),
        ("shared", "run_command", {"CommandLine": "nohup ./gradlew gauntletFast &", "WaitMsBeforeAsync": 10000, "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "setsid ./gradlew gauntletFast", "WaitMsBeforeAsync": 10000, "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "./gradlew gauntletFast & disown", "WaitMsBeforeAsync": 10000, "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "./gradlew :orders:test", "WaitMsBeforeAsync": 10000, "Cwd": project}, "allow"),
        ("shared", "run_command", {"CommandLine": "./gradlew dependencies", "WaitMsBeforeAsync": 5000, "Cwd": project}, "allow"),
        ("shared", "write_file", {"Path": os.path.join(project, "src/main/java/A.java")}, "allow"),
        ("shared", "read_file", {"Path": os.path.join(project, "gauntlet/PROCESS.md")}, "allow"),
        ("shared", "search_web", {"query": "spring"}, "allow"),
        *[("shared", "invoke_subagent", {"TypeName": ag, "Role": "R", "Prompt": "p"}, "allow")
          for ag in sorted(ADAPTER_AGENTS)],
        ("shared", "invoke_subagent", {"TypeName": "hardener", "Role": "R", "Prompt": "p", "Model": ""}, "allow"),
        ("shared", "invoke_subagent", {"TypeName": "hardener", "Role": "R", "Prompt": "p", "Model": None}, "allow"),
        ("shared", "invoke_subagent", {"TypeName": "hardener", "Role": "R", "Prompt": "p", "Model": "flash"}, "deny"),
        ("shared", "invoke_subagent", {"TypeName": "hardener", "Role": "R", "Prompt": "p", "Model": "inherit"}, "deny"),
        ("shared", "invoke_subagent", {"TypeName": "hardener", "Role": "R", "Prompt": "p", "Model": {"id": "flash"}}, "deny"),
        ("shared", "invoke_subagent", {"TypeName": "self", "Role": "Self", "Prompt": "p"}, "deny"),
        ("shared", "invoke_subagent", {"TypeName": "research", "Role": "Res", "Prompt": "p"}, "deny"),
        ("shared", "invoke_subagent", {"Role": "NoType", "Prompt": "p"}, "deny"),
        ("shared", "send_message", {"Recipient": "sub-1", "Message": "do x"}, "deny"),
        ("shared", "send_message", {"Recipient": "selftest", "Message": "self"}, "deny"),
        ("shared", "manage_subagents", {"Action": "list"}, "allow"),
        ("shared", "manage_subagents", {"Action": "status", "ConversationIds": ["c1"]}, "allow"),
        ("shared", "manage_subagents", {"Action": "create", "TypeName": "self"}, "deny"),
        ("shared", "manage_subagents", {"Action": "define", "Name": "x"}, "deny"),
        ("shared", "manage_subagents", {"Action": "send_input", "Input": "x"}, "deny"),
        ("shared", "manage_subagents", {"Action": "kill", "ConversationIds": ["c1"]}, "deny"),
        ("shared", "manage_subagents", {}, "deny"),
        ("shared", "manage_task", {"Action": "status", "TaskId": "t1"}, "allow"),
        ("shared", "manage_task", {"Action": "send_input", "TaskId": "t1", "Input": "rm -rf /"}, "deny"),
        ("shared", "send_command_input", {"Input": "x"}, "deny"),
        ("shared", "define_subagent", {"Name": "x", "Description": "d", "SystemPrompt": "s"}, "deny"),
        ("shared", "run_workflow", {"Script": "print(1)"}, "deny"),
        ("shared", "swarm", {"action": "status"}, "deny"),
        ("shared", "mcp_unknown_tool", {"x": 1}, "deny"),
        ("shared", "write_file", {}, "deny"),
        ("shared", "move_file", {"SourcePath": os.path.join(project, "src/main/java/A.java"),
                                 "TargetPath": os.path.join(project, "src/main/java/B.java")}, "deny"),
        ("shared", "rename_file", {"OldPath": os.path.join(project, "src/main/java/A.java"),
                                   "NewPath": os.path.join(project, "src/main/java/B.java")}, "deny"),
        ("hardener", "write_file", {"Path": os.path.join(project, "src/main/java/A.java")}, "deny"),
        ("hardener", "write_file", {"Path": os.path.join(project, "src/test/java/ATest.java")}, "allow"),
        ("reviewer", "write_file", {"Path": os.path.join(project, "src/test/java/ATest.java")}, "deny"),
        ("reviewer", "run_command", {"CommandLine": "git commit -am x", "Cwd": project}, "deny"),
        ("reviewer", "run_command", {"CommandLine": "git diff origin/main", "Cwd": project}, "allow"),
        ("reviewer", "run_command", {"CommandLine": "git diff origin/main", "BypassSandbox": True, "Cwd": project}, "deny"),
        ("specifier", "write_file", {"Path": os.path.join(project, "src/main/java/A.java")}, "deny"),
        ("shared", "write_to_file", {"TargetFile": "file://" + os.path.join(project, "gauntlet/config/x")}, "deny"),
        ("shared", "run_command", {"CommandLine": "echo x > gauntlet/config/x", "Cwd": "file://" + project}, "deny"),
    ]
    main_ctx = load_guard("main").Context(project)
    feature = os.path.join(project, (main_ctx.features_dirs or ("features/",))[0], "x.feature")
    frozen = ctx.frozen if hasattr(type(ctx), "frozen") else None
    cases += [("specifier", "write_file", {"Path": feature}, "deny" if frozen else "allow"),
              ("shared", "write_file", {"Path": feature}, "deny"),
              ("shared", "run_command", {"CommandLine": f"cat > {feature}", "Cwd": project}, "deny"),
              ("main", "write_file", {"Path": feature}, "deny")]
    sub_expected = "deny" if frozen else "allow"
    for label, ev_extra, dropped in (
        ("shared(subagent)", {"conversationId": "sub-1", "rootConversationId": "selftest"}, ()),
        ("shared(no-root)", {"rootConversationId": ""}, ()),
        ("shared(absent-root)", {}, ("rootConversationId",)),
    ):
        for tname, targs in (("write_file", {"Path": feature}),
                             ("run_command", {"CommandLine": f"cat > {feature}", "Cwd": project})):
            got = decide("shared", tname, targs, ev_extra, dropped)
            mark = "ok  " if got == sub_expected else "FAIL"
            if got != sub_expected:
                failures.append(f"{label} {tname} {targs}: {got}, expected {sub_expected}")
            print(f"{mark} {label:9} {tname:22} {json.dumps(targs, ensure_ascii=False)[:90]} -> {got}")
    for role, name, args, expected in cases:
        got = decide(role, name, args)
        mark = "ok  " if got == expected else "FAIL"
        if got != expected:
            failures.append(f"{role} {name} {args}: {got}, expected {expected}")
        print(f"{mark} {role:9} {name:22} {json.dumps(args, ensure_ascii=False)[:90]} -> {got}")
    print(f"spec frozen: {frozen}")
    print("selftest: " + ("PASSED" if not failures else f"{len(failures)} FAILED\n" + "\n".join(failures)))
    return 0 if not failures else 1


def _run_daily_selftest(project):
    """Verify daily mode (GAUNTLET_MODE unset / 'daily'): mode/status helpers, daily guard profile,
    refusal of subagents, external routes, and new .feature files, and no-op role Stop hooks (read-only)."""
    project = os.path.realpath(project)
    failures = []

    # 1. Mode & status line checks (unset, daily, refactor, unknown)
    os.environ.pop("GAUNTLET_MODE", None)
    if agy_mode() != ("daily", None):
        failures.append(f"daily agy_mode() unset: {agy_mode()!r}")
    if "guard: daily; stop: gauntletFast" not in agy_status_line("daily"):
        failures.append(f"daily status line mismatch: {agy_status_line('daily')!r}")
    os.environ["GAUNTLET_MODE"] = "daily"
    if agy_mode() != ("daily", None):
        failures.append(f"daily agy_mode() daily: {agy_mode()!r}")
    os.environ["GAUNTLET_MODE"] = "refactor"
    if agy_mode() != ("refactor", None):
        failures.append(f"daily agy_mode() refactor: {agy_mode()!r}")
    os.environ["GAUNTLET_MODE"] = "invalid-mode"
    bad_mode, bad_warn = agy_mode()
    if bad_mode != "refactor" or not bad_warn or "WARNING:" not in agy_status_line(bad_mode, bad_warn):
        failures.append(f"daily agy_mode() invalid: {(bad_mode, bad_warn)!r}")
    os.environ.pop("GAUNTLET_MODE", None)

    # 2. Daily guard Context contract (no role scopes, features_dirs not in protected)
    guard_mod = load_guard("shared", daily=True)
    dctx = guard_mod.Context(project, profile="daily")
    if dctx.role_scope("hardener") is not None or dctx.role_scope("reviewer") is not None:
        failures.append("daily Context.role_scope was not None")
    if any(f.rstrip("/") in dctx.protected("shared") for f in dctx.features_dirs):
        failures.append("daily Context.protected still includes features_dirs")

    def decide_daily(role, name, args, extra_event=None):
        event = {"hookEventName": "PreToolUse", "conversationId": "selftest", "rootConversationId": "selftest",
                 "cwd": project, "workspacePaths": [project], "toolCall": {"name": name, "args": args, "id": "t"}}
        if extra_event:
            event.update(extra_event)
        return pre_tool(event, project, role)

    feat_dir = (dctx.features_dirs or ("features/",))[0]
    new_feat = os.path.join(project, feat_dir, "__agy_selftest_nonexistent__.feature")
    home_gemini = os.path.expanduser("~/.gemini")
    daily_cases = [
        ("shared", "write_file", {"Path": os.path.join(project, "gauntlet/config/gauntlet.properties")}, "deny"),
        ("shared", "edit_file", {"Path": os.path.join(project, "GEMINI.md")}, "deny"),
        ("shared", "write_file", {"Path": os.path.join(project, ".agents/hooks.json")}, "deny"),
        ("shared", "write_file", {"Path": os.path.join(home_gemini, "antigravity-cli/settings.json")}, "deny"),
        ("shared", "run_command", {"CommandLine": "git push --force origin HEAD", "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "gh pr merge 7", "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "export GAUNTLET_MODE=refactor", "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "./gradlew gauntletFast", "WaitMsBeforeAsync": 500, "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "./gradlew gauntletFast", "WaitMsBeforeAsync": 10000, "Cwd": project}, "allow"),
        ("shared", "invoke_subagent", {"TypeName": "hardener", "Role": "H", "Prompt": "p"}, "deny"),
        ("shared", "invoke_subagent", {"TypeName": "specifier", "Role": "S", "Prompt": "p"}, "deny"),
        ("shared", "manage_subagents", {"Action": "list"}, "deny"),
        ("shared", "send_message", {"Recipient": "root-1", "Message": "done"}, "deny"),
        ("shared", "run_command", {"CommandLine": "python3 gauntlet/tools/turbo.py run", "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "codex --version", "Cwd": project}, "deny"),
        ("main", "run_command", {"CommandLine": "codex --version", "Cwd": project}, "deny"),
        ("shared", "run_command", {"CommandLine": "command -v codex", "Cwd": project}, "allow"),
        ("shared", "move_file", {"SourcePath": os.path.join(project, "src/main/java/A.java"),
                                 "TargetPath": os.path.join(project, "src/main/java/B.java")}, "deny"),
        ("shared", "mcp_unknown_tool", {"x": 1}, "deny"),
        ("shared", "write_file", {"Path": os.path.join(project, "src/main/java/A.java")}, "allow"),
        ("hardener", "write_file", {"Path": os.path.join(project, "src/main/java/A.java")}, "allow"),
    ]
    for role, name, args, expected in daily_cases:
        extra = {"conversationId": "sub-1", "rootConversationId": "root-1"} if name == "send_message" else None
        got = decide_daily(role, name, args, extra)["decision"]
        mark = "ok  " if got == expected else "FAIL"
        if got != expected:
            failures.append(f"daily {role} {name} {args}: {got}, expected {expected}")
        print(f"{mark} daily/{role:8} {name:20} {json.dumps(args, ensure_ascii=False)[:85]} -> {got}")

    # 3. Creating a new .feature is denied citing gauntlet/RULES.md («Тесты вместо Gherkin»); existing .feature allowed
    for tname, targs in (
        ("write_file", {"Path": new_feat}),
        ("run_command", {"CommandLine": f"cat > {new_feat}", "Cwd": project}),
    ):
        dec = decide_daily("shared", tname, targs)
        ok_nf = (dec["decision"] == "deny" and "gauntlet/RULES.md" in dec.get("reason", "")
                 and "Тесты вместо Gherkin" in dec.get("reason", ""))
        if not ok_nf:
            failures.append(f"daily new .feature {tname}: {dec!r}")
        print(f"{'ok  ' if ok_nf else 'FAIL'} daily/shared   {tname:20} new .feature -> {dec['decision']}")

    for fdir in dctx.features_dirs:
        abs_fdir = os.path.join(project, fdir)
        if not os.path.isdir(abs_fdir):
            continue
        existing = sorted(os.path.join(d, fn) for d, _, fns in os.walk(abs_fdir) for fn in fns if fn.endswith(".feature"))
        if existing:
            dec_ex = decide_daily("shared", "write_file", {"Path": existing[0]})
            if dec_ex["decision"] != "allow":
                failures.append(f"daily existing .feature {existing[0]}: {dec_ex!r}")
            print(f"{'ok  ' if dec_ex['decision'] == 'allow' else 'FAIL'} daily/shared   write_file           existing .feature -> {dec_ex['decision']}")
            break

    # 4. Role Stop hooks (--agent hardener) are no-op in daily without running Gradle
    hd_stop = stop({"hookEventName": "Stop", "conversationId": "selftest", "cwd": project,
                    "workspacePaths": [project]}, project, ["--agent", "hardener", "--task", "mutationGate"])
    if hd_stop != {}:
        failures.append(f"daily hardener stop returned {hd_stop!r}, expected {{}}")

    print("daily selftest: " + ("PASSED" if not failures else f"{len(failures)} FAILED\n" + "\n".join(failures)))
    return 0 if not failures else 1


def _check_pretool_wrapper(project, mode_label):
    """Verify the fail-closed PreToolUse shell wrapper (15.3, 16.1) using ONLY project/ templates in an isolated
    temporary directory with trusted copies of the adapter and hooks — never executing installed target repo files."""
    hook_rels = (
        ".agents/hooks.json",
        ".agents/agents/specifier/hooks.json",
        ".agents/agents/hardener/hooks.json",
        ".agents/agents/reviewer/hooks.json",
    )
    failures = []
    ws_pre_cmd = None
    for rel in hook_rels:
        path = os.path.join(PROJECT_TEMPLATES, rel)
        if not os.path.isfile(path):
            failures.append(f"missing template {rel}")
            continue
        try:
            doc = json.loads(open(path, encoding="utf-8").read())
        except Exception as err:
            failures.append(f"invalid JSON in template {rel}: {err!r}")
            continue
        for grp in doc.values():
            if not isinstance(grp, dict):
                continue
            for ev_name, items in grp.items():
                for it in items:
                    for h in (it["hooks"] if isinstance(it, dict) and "hooks" in it else [it]):
                        cmd = h.get("command", "") if isinstance(h, dict) else ""
                        if ev_name == "PreToolUse":
                            if "gauntlet hook failed:" not in cmd or "exec python3" in cmd:
                                failures.append(f"{rel} PreToolUse missing fail-closed wrapper")
                            if rel == ".agents/hooks.json" and ws_pre_cmd is None:
                                ws_pre_cmd = cmd
                        elif ev_name in ("SessionStart", "Stop"):
                            if "gauntlet hook failed:" in cmd:
                                failures.append(f"{rel} {ev_name} must stay unwrapped")
    if not ws_pre_cmd:
        failures.append("workspace PreToolUse command not found")
    else:
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
        with tempfile.TemporaryDirectory() as tmp:
            probe_root = os.path.realpath(tmp)
            probe_bin = os.path.join(probe_root, "bin")
            probe_repo = os.path.join(probe_root, "probe-repo")
            os.makedirs(probe_bin)
            os.makedirs(os.path.join(probe_repo, "gauntlet", "adapters"))
            shutil.copytree(KIT_HOOKS, os.path.join(probe_repo, "gauntlet", "hooks"), ignore=ignore)
            shutil.copytree(HERE, os.path.join(probe_repo, "gauntlet", "adapters", "antigravity"), ignore=ignore)
            kit_config = os.path.join(os.path.dirname(KIT_HOOKS), "config")
            if os.path.isdir(kit_config):
                shutil.copytree(kit_config, os.path.join(probe_repo, "gauntlet", "config"), ignore=ignore)
            shutil.copytree(PROJECT_TEMPLATES, probe_repo, ignore=ignore, dirs_exist_ok=True)

            # 17.1 (P1): isolate probe-repo with its own git boundary and strip GIT_* overrides so `git rev-parse
            # --show-toplevel` can never climb into an outer git checkout when TMPDIR or GIT_DIR points there.
            probe_env = {
                k: v for k, v in os.environ.items()
                if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_CEILING_DIRECTORIES")
            }
            probe_env["GIT_CEILING_DIRECTORIES"] = probe_root
            r_init = subprocess.run(["git", "init", "-q", probe_repo], cwd=probe_repo, env=probe_env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if r_init.returncode != 0:
                failures.append(f"probe git init ({mode_label}): rc={r_init.returncode}, err={r_init.stderr!r}")

            probe_ev = json.dumps({
                "hookEventName": "PreToolUse", "conversationId": "selftest", "rootConversationId": "selftest",
                "cwd": probe_repo, "workspacePaths": [probe_repo],
                "toolCall": {"id": "t", "name": "write_file", "args": {"Path": os.path.join(probe_repo, "GEMINI.md")}},
            })
            fake_py = os.path.join(probe_bin, "python3")
            with open(fake_py, "w", encoding="utf-8") as f:
                f.write('#!/bin/sh\nprintf \'{"decision":"allow"}\\n\'\nexit 1\n')
            os.chmod(fake_py, 0o755)
            crash_env = dict(probe_env)
            crash_env["PATH"] = probe_bin + os.pathsep + crash_env.get("PATH", "")
            r_crash = subprocess.run(["sh", "-c", ws_pre_cmd], cwd=probe_repo, input=probe_ev, env=crash_env,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                ans = json.loads(r_crash.stdout)
            except Exception:
                ans = {}
            if r_crash.returncode != 0 or ans.get("decision") != "deny" or "gauntlet hook failed: 1" not in str(ans.get("reason", "")):
                failures.append(f"crash probe ({mode_label}): rc={r_crash.returncode}, out={r_crash.stdout!r}")

            for tname, expected in (("read_file", "allow"), ("write_file", "deny")):
                ev = json.dumps({
                    "hookEventName": "PreToolUse", "conversationId": "selftest", "rootConversationId": "selftest",
                    "cwd": probe_repo, "workspacePaths": [probe_repo],
                    "toolCall": {"id": "t", "name": tname, "args": {"Path": os.path.join(probe_repo, "GEMINI.md")}},
                })
                r_live = subprocess.run(["sh", "-c", ws_pre_cmd], cwd=probe_repo, input=ev, env=probe_env,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    ans = json.loads(r_live.stdout)
                except Exception:
                    ans = {}
                if r_live.returncode != 0 or ans.get("decision") != expected:
                    failures.append(f"live probe ({mode_label}, {tname}): rc={r_live.returncode}, out={r_live.stdout!r}")
    print(f"pre-tool wrapper ({mode_label}): " + ("PASSED" if not failures else f"{len(failures)} FAILED\n" + "\n".join(failures)))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
