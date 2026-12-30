"""Claude Code: Claude-format hooks in ~/.claude/settings.json; `claude -p` as reviewer."""
import json
import os
import pathlib
import re

from .. import state
from ..adapters import HookEvent, extract_paths
from . import base

PATH = pathlib.Path.home() / ".claude" / "settings.json"
STATUSLINE_ORIG = state.HOME / "statusline.orig"
STATUSLINE_ORIG_REFRESH = state.HOME / "statusline.orig-refresh"   # user's refreshInterval before ours, or empty
REFRESH_S = 2                                                       # ticks the status line during a blocking review
TOUCH_MATCHER = "Write|Edit|MultiEdit|NotebookEdit|Bash"
TOUCH_TOOLS = set(TOUCH_MATCHER.split("|"))
# Calls the ownership ledger records. Codex reports shell as Bash (0.172); its other exec names are listed so a
# Post under one either closes its call or, with no Pre, makes the ledger fall back instead of missing the write.
LEDGER_TOOLS = {"claude": TOUCH_TOOLS,
                "codex": {"apply_patch", "Bash", "exec_command", "write_stdin", "shell", "local_shell"}}


def claude_shaped_owner(p):
    """Which agent produced a Claude-format payload. Copilot also executes hooks from .claude/settings.json."""
    transcript = p.get("transcript_path") or ""
    if "/.copilot/" in transcript or isinstance(p.get("timestamp"), str):
        return "copilot"
    if "/.codex/" in transcript or ("turn_id" in p and "prompt_id" not in p):
        return "codex"
    return "claude"


def parse_claude_shaped(agent, p):
    if claude_shaped_owner(p) != agent:
        return None
    sid, cwd = p.get("session_id", ""), p.get("cwd") or os.getcwd()
    ev = HookEvent(agent, "ignore", sid, cwd, turn_id=p.get("turn_id", ""))
    name = p.get("hook_event_name")
    if name in ("PreToolUse", "PostToolUse", "PostToolUseFailure") and p.get("tool_use_id") \
            and p.get("tool_name") in LEDGER_TOOLS.get(agent, ()):
        response = p.get("tool_response")            # a command run in the background, or moved there by its timeout
        ev.call = {"id": p["tool_use_id"], "agent_id": p.get("agent_id"), "tool": p.get("tool_name"),
                   "input": p.get("tool_input"),
                   "task": response.get("backgroundTaskId") if isinstance(response, dict) else None}
    if name == "UserPromptSubmit":
        ev.phase, ev.prompt = "turn-start", p.get("prompt", "")
    elif name in ("PostToolUse", "PostToolUseFailure"):     # a Bash that exits non-zero gets the Failure event
        ev.phase, ev.paths = "touch", extract_paths(p.get("tool_input"), cwd)
    elif name == "PreToolUse" and ev.call:
        ev.phase = "pre"
    elif name == "Stop":
        ev.phase = "turn-end"
        ev.last_message = p.get("last_assistant_message") or ""
        if isinstance(p.get("background_tasks"), list):
            ev.running = [{"id": t.get("id"), "type": t.get("type")} for t in p["background_tasks"]]
    elif name == "PreToolUse" and p.get("tool_name") == "ExitPlanMode":
        ev.phase = "plan-gate"
        ev.plan_text = (p.get("tool_input") or {}).get("plan", "")
    return ev


def claude_shaped_events(agent, entry_cmd, stop_timeout):
    def group(phase, timeout, matcher=None):
        g = {"hooks": [{"type": "command", "command": base.hook_cmd(entry_cmd, agent, phase), "timeout": timeout}]}
        return {"matcher": matcher, **g} if matcher else g
    events = {
        "UserPromptSubmit": [group("turn-start", 30)],
        "PostToolUse": [group("touch", 30, TOUCH_MATCHER if agent == "claude" else None)],
        "Stop": [group("turn-end", stop_timeout)],
    }
    if agent == "claude":
        events["PreToolUse"] = [group("plan-gate", stop_timeout, "ExitPlanMode"), group("pre", 30, TOUCH_MATCHER)]
        events["PostToolUseFailure"] = [group("touch", 30, TOUCH_MATCHER)]
    elif agent == "codex":      # a new hook Codex skips until the user approves it; until then the ledger falls back
        events["PreToolUse"] = [group("pre", 30)]
    return events


def install_claude_shaped(agent, path, entry_cmd, stop_timeout, dry_run, before_save=None):
    data = base.load(path)
    hooks = data.setdefault("hooks", {})
    base.strip(hooks)
    for event, entries in claude_shaped_events(agent, entry_cmd, stop_timeout).items():
        hooks.setdefault(event, []).extend(entries)
    if before_save:
        before_save(data)
    return base.save(path, data, dry_run)


def uninstall_claude_shaped(path, before_save=None):
    if path.exists():
        data = base.load(path)
        base.strip(data.get("hooks", {}))
        if before_save:
            before_save(data)
        base.save(path, data, False)


def ours_statusline(command):
    return "tagteam-statusline" in command or bool(re.search(r"tagteam'? statusline\s*$", command))


def wrap_statusline(data, entry_cmd, dry_run):
    """Idempotent: re-running over an existing wrapper still upgrades its command and refreshInterval."""
    sl = data.get("statusLine") or {}
    wrapper = f"{entry_cmd} statusline"
    if not dry_run:
        STATUSLINE_ORIG.parent.mkdir(parents=True, exist_ok=True)
        if not ours_statusline(sl.get("command", "")):
            STATUSLINE_ORIG.write_text(sl.get("command", ""))
        if not STATUSLINE_ORIG_REFRESH.exists():     # first install with this field: what's there now is the user's
            STATUSLINE_ORIG_REFRESH.write_text(str(sl.get("refreshInterval", "")))
    refresh = min(sl["refreshInterval"], REFRESH_S) if "refreshInterval" in sl else REFRESH_S
    data["statusLine"] = {**sl, "type": "command", "command": wrapper, "refreshInterval": refresh}


def unwrap_statusline(data):
    if ours_statusline((data.get("statusLine") or {}).get("command", "")):
        orig = STATUSLINE_ORIG.read_text() if STATUSLINE_ORIG.exists() else ""
        refresh = STATUSLINE_ORIG_REFRESH.read_text() if STATUSLINE_ORIG_REFRESH.exists() else ""
        if orig:
            data["statusLine"]["command"] = orig
            if refresh:
                data["statusLine"]["refreshInterval"] = int(refresh)
            else:
                data["statusLine"].pop("refreshInterval", None)
        else:
            data.pop("statusLine")
        STATUSLINE_ORIG_REFRESH.unlink(missing_ok=True)


def install(entry_cmd, stop_timeout, dry_run):
    wrap = None if state.extras_off() else lambda data: wrap_statusline(data, entry_cmd, dry_run)
    return install_claude_shaped("claude", PATH, entry_cmd, stop_timeout, dry_run, before_save=wrap)


def uninstall():
    uninstall_claude_shaped(PATH, before_save=unwrap_statusline)


def logged_in():
    return base.signed_in_if(pathlib.Path.home() / ".claude" / ".credentials.json")     # macOS may use the keychain


def argv(prompt, options, workdir, deadline, cwd):
    model = options.get("model")
    out = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--json-schema", base.schema_path().read_text(),
           "--permission-mode", "plan", "--disallowedTools", "Write", "Edit", "NotebookEdit",
           "--setting-sources", "user"]           # not the reviewed repo's settings, which can carry hooks
    return out + (["--model", model] if model else []), prompt, None


def _result(stdout):
    """The `result` event that ends a stream-json run: the same envelope `--output-format json` prints alone."""
    return next((json.dumps(e) for e in reversed(list(base.events(stdout))) if e.get("type") == "result"), stdout)


def reads(stdout, cwd):
    """The files each tool call named: Read/Grep paths, and the files a Bash command names."""
    calls = [c for e in base.events(stdout) if e.get("type") == "assistant"
             for c in (e.get("message") or {}).get("content") or []
             if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") != "StructuredOutput"]
    paths = [p for c in calls for p in (base.shell_paths(c["input"].get("command") or "", cwd) if c.get("name") == "Bash"
                                        else extract_paths(c.get("input"), cwd)) if os.path.isfile(p)]
    return {"calls": len(calls), "paths": paths}


AUTHOR = base.Author(
    parse=lambda phase, payload: parse_claude_shaped("claude", payload),
    encode=lambda phase, verdict: base.encode(phase, verdict, notice=True, context=True),
    install=install, uninstall=uninstall, can_block_at_stop=True, can_notice=True, has_plan_gate=True,
    has_status_line=True,
    can_add_context=True)
REVIEWER = base.Reviewer(argv=argv, parse=lambda stdout, out_file: base.parse_wrapped(_result(stdout), out_file, wrapped=True),
                         usage=lambda stdout, workdir: base.envelope_usage(_result(stdout), "total_cost_usd"), reads=reads)
