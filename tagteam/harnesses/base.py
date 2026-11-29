"""Author and Reviewer roles, plus the pieces every harness shares: hook-config helpers and output parsing."""
import dataclasses
import json
import os
import re
import shlex
import shutil
import time
from typing import Callable

from .. import resources

TAG = "tagteam-hook-form=1"
SEVERITIES = ("blocker", "major", "minor", "nit")


@dataclasses.dataclass(frozen=True)
class Author:
    parse: Callable            # (phase, payload) -> HookEvent | None
    encode: Callable           # (phase, verdict) -> stdout
    install: Callable          # (entry_cmd, stop_timeout, dry_run) -> (path, old text, new text)
    uninstall: Callable
    can_block_at_stop: bool
    can_notice: bool
    has_plan_gate: bool
    can_add_context: bool      # turn-start output reaches the model (UserPromptSubmit additionalContext)
    has_status_line: bool = False   # shows tagteam's live status; others get a background result at the next prompt


@dataclasses.dataclass(frozen=True)
class Reviewer:
    argv: Callable             # (prompt, options, workdir, deadline, cwd) -> (argv, stdin_text, output_file)
    parse: Callable            # (stdout, out_file) -> normalized result | None
    usage: Callable            # (stdout, workdir) -> subset of {input_tokens, output_tokens, cost_usd, premium_requests}
    reads_repo: bool = True
    reads: Callable = None     # (stdout, cwd) -> {"calls": tool calls, "paths": [files they named]}; None: not logged


def events(stdout):
    """The JSON objects of an event stream, one per line; other lines are skipped."""
    for line in (stdout or "").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            yield e


SHELLS = {"sh", "bash", "zsh"}


def shell_paths(command, cwd):
    """Existing files a shell command names, as absolute paths: each word that is a file under `cwd` or absolute.
    A `zsh -lc '<script>'` wrapper (how Codex runs commands) is unwrapped first."""
    try:
        words = shlex.split(command)
        if len(words) == 3 and os.path.basename(words[0]) in SHELLS and words[1] in ("-c", "-lc"):
            words = shlex.split(words[2])
    except ValueError:
        return []
    paths = (os.path.normpath(os.path.join(cwd, w)) for w in words if not w.startswith("-"))
    return [p for p in paths if os.path.isfile(p)]


def no_usage(stdout, workdir):
    return {}


def envelope_usage(stdout, cost_key=None):
    """Best-effort usage from a CLI's JSON envelope: {input_tokens, output_tokens, cost_usd}; {} on any surprise."""
    env = extract_json(stdout)
    if not isinstance(env, dict):
        return {}
    u = env.get("usage") if isinstance(env.get("usage"), dict) else {}
    found = {"input_tokens": u.get("input_tokens"), "output_tokens": u.get("output_tokens"),
             "cost_usd": env.get(cost_key) if cost_key else None}
    return {k: v for k, v in found.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def signed_in_if(path, needle=None):
    """True if the CLI's local credential file exists (and mentions `needle`); None when we can't tell offline."""
    try:
        text = path.read_text() if needle else ""
        return True if path.exists() and (not needle or needle in text) else None
    except OSError:
        return None


def schema_path():
    return resources.path("findings.schema.json")


def encode(phase, verdict, notice, block_decision="block", context=False):
    """verdict: None (no-op) or {"action": "block" | "allow" | "context", "message": str}.

    An allow message is a notice for the user; only harnesses with `notice` have a field to show it. A context
    message is for the model at turn start; only harnesses with `context` take it. A context verdict's optional
    "notice" goes to the user alongside it.
    """
    if not verdict:
        return "{}"
    msg = verdict["message"]
    if verdict["action"] == "context":
        out = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": msg}} if context else {}
        if verdict.get("notice") and notice:
            out["systemMessage"] = verdict["notice"]
        return json.dumps(out) if out else "{}"
    if verdict["action"] != "block":
        return json.dumps({"systemMessage": msg}) if msg and notice else "{}"
    if phase == "plan-gate":
        return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                  "permissionDecision": "deny",
                                                  "permissionDecisionReason": msg}})
    return json.dumps({"decision": block_decision, "reason": msg})


def hook_cmd(entry_cmd, agent, phase):
    return f": {TAG}; {entry_cmd} hook {agent} {phase}"


def ours(entry):
    return TAG in json.dumps(entry)


def load(p):
    return json.loads(p.read_text()) if p.exists() else {}


def save(p, data, dry_run):
    """Write `data` as JSON (see `write`). A file already holding equal JSON keeps its bytes and gets no backup."""
    old = p.read_text() if p.exists() else None
    if old is not None and _parses_to(old, data):
        return p, old, old
    return write(p, json.dumps(data, indent=2, ensure_ascii=False) + "\n", dry_run, json.loads)


def _parses_to(text, data):
    try:
        return json.loads(text) == data
    except ValueError:
        return False


def write(p, text, dry_run, check=None):
    """Write `text`, backing up the old file first; `check` re-validates the written copy before it replaces the
    file. Returns (path, old text or "", new text); a dry run only returns it."""
    old = p.read_text() if p.exists() else ""
    if dry_run:
        return p, old, text
    p.parent.mkdir(parents=True, exist_ok=True)
    bak = None
    if p.exists():
        bak = p.with_name(p.name + f".tagteam-bak-{time.strftime('%Y%m%d%H%M%S')}")
        shutil.copyfile(p, bak)
    tmp = p.with_name(p.name + ".tagteam-tmp")
    tmp.write_text(text)
    if check:
        check(tmp.read_text())
    tmp.replace(p)
    print(f"updated {p}" + (f" (backup: {bak.name})" if bak else ""))
    return p, old, text


def strip(hooks):
    for event in list(hooks):
        if isinstance(hooks[event], list):
            hooks[event] = [e for e in hooks[event] if not ours(e)]
            if not hooks[event]:
                del hooks[event]


def extract_json(text):
    text = (text or "").strip()
    for candidate in (text, re.sub(r"^```(?:json)?\s*|\s*```$", "", text)):
        try:
            return json.loads(candidate)
        except ValueError:
            pass
    i, j = text.find("{"), text.rfind("}")
    if i >= 0 and j > i:
        try:
            return json.loads(text[i:j + 1])
        except ValueError:
            pass
    return None


def normalize(data):
    if not isinstance(data, dict) or "findings" not in data:
        return None
    findings = []
    for f in data.get("findings") or []:
        if not isinstance(f, dict) or not f.get("claim"):
            continue
        sev = f.get("severity") if f.get("severity") in SEVERITIES else "minor"
        try:
            conf = float(f.get("confidence", 0.5))
        except (TypeError, ValueError):
            conf = 0.5
        findings.append({"severity": sev, "file": str(f.get("file") or ""), "line": f.get("line"),
                         "claim": str(f["claim"]), "evidence": str(f.get("evidence") or ""),
                         "suggested_fix": str(f.get("suggested_fix") or ""), "confidence": conf})
    verdict = data.get("verdict") if data.get("verdict") in ("approve", "changes_requested") else (
        "changes_requested" if findings else "approve")
    return {"verdict": verdict, "summary": str(data.get("summary") or ""), "findings": findings}


def parse_wrapped(stdout, out_file=None, wrapped=False):
    """Findings from stdout (or out_file); `wrapped` for CLIs whose JSON envelope carries them."""
    if out_file and os.path.exists(out_file):
        data = extract_json(open(out_file).read())
    else:
        data = extract_json(stdout)
    if isinstance(data, dict) and wrapped:
        so = data.get("structured_output")
        data = so if isinstance(so, dict) else extract_json(data.get("result") or data.get("response") or "")
    return normalize(data)
