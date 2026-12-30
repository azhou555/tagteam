"""Codex: Claude-format hooks in ~/.codex/hooks.json; `codex exec` as reviewer."""
import json
import os
import pathlib
import re
import tomllib

from .. import state
from . import base
from .claude import install_claude_shaped, parse_claude_shaped, uninstall_claude_shaped

PATH = pathlib.Path.home() / ".codex" / "hooks.json"
CONFIG = pathlib.Path.home() / ".codex" / "config.toml"


def logged_in():
    return base.signed_in_if(pathlib.Path.home() / ".codex" / "auth.json")


def snapshot_path():
    return state.HOME / "codex-trust-at-install.json"


def _keys(event, i, group):
    """Codex's approval keys for one hook group: `<file>:<snake_event>:<group>:<hook>`."""
    return [f"{PATH}:{re.sub(r'(?<!^)(?=[A-Z])', '_', event).lower()}:{i}:{j}" for j in range(len(group.get("hooks", [])))]


def _our_keys(events=None):
    hooks = json.loads(PATH.read_text()).get("hooks", {})
    return [k for event, groups in hooks.items() if isinstance(groups, list) and (not events or event in events)
            for i, g in enumerate(groups) if base.ours(g) for k in _keys(event, i, g)]


def _records():
    return tomllib.loads(CONFIG.read_text()).get("hooks", {}).get("state", {})


def _hash(records, key):
    h = (records.get(key) or {}).get("trusted_hash")
    return h if isinstance(h, str) else None


def save_trust_snapshot(before=None):
    """Codex keys approvals by hook position, so rewriting a hook leaves its old approval in place but stale.
    Remember which approvals existed at install so `hook_trust` can tell them from ones given after. Only the
    hooks this install changed (all of them without `before`, our entries before it), plus those an earlier install
    changed that still wait: any other hook's old approval is still valid, and Codex doesn't ask again."""
    try:
        records = _records() if CONFIG.exists() else {}      # no Codex config yet: nothing was approved before
        changed = [k for e, i, g in _our_entries() or [] if (e, i, g) not in (before or []) for k in _keys(e, i, g)]
        old = state.read_json(snapshot_path()) or {}
        waiting = [k for k in _our_keys() if k in old and old[k] == _hash(records, k)]
        snap = {k: h for k in changed + waiting if (h := _hash(records, k))}
        snapshot_path().parent.mkdir(parents=True, exist_ok=True)
        snapshot_path().write_text(json.dumps(snap, indent=2) + "\n")
    except (OSError, ValueError):
        pass


def hook_trust(events=None):
    """Whether Codex runs tagteam's hooks (only those for `events`, when given): "unapproved" (a hook has no
    approval), "stale" (approval predates the install that changed the hook, so Codex skips it), "trusted", or None
    when we can't tell. An event in `events` whose hook is missing beside our others is "unapproved". Codex's own
    hash is never recomputed."""
    try:
        keys, records = _our_keys(events), _records()
        missing = any(not _our_keys((e,)) for e in events or ()) and _our_keys()
    except (OSError, ValueError):
        return None
    if missing:
        return "unapproved"
    if not keys:
        return None
    if any(_hash(records, k) is None for k in keys):
        return "unapproved"
    try:
        snap = json.loads(snapshot_path().read_text())
    except (OSError, ValueError):
        return None
    return "stale" if any(snap.get(k) == _hash(records, k) for k in keys) else "trusted"


def waiting():
    """How many of tagteam's hooks Codex will skip until the user approves them in /hooks, or None if unreadable."""
    try:
        keys, records = _our_keys(), _records()
        snap = json.loads(snapshot_path().read_text()) if snapshot_path().exists() else {}
    except (OSError, ValueError):
        return None
    return sum(_hash(records, k) is None or snap.get(k) == _hash(records, k) for k in keys)


def _our_entries():
    """tagteam's hook groups with their positions (Codex keys approvals by position), or None if unreadable."""
    try:
        hooks = json.loads(PATH.read_text()).get("hooks", {})
    except (OSError, ValueError):
        return None
    return [(event, i, g) for event, groups in hooks.items() if isinstance(groups, list)
            for i, g in enumerate(groups) if base.ours(g)]


def install(entry_cmd, stop_timeout, dry_run):
    before = _our_entries()
    change = install_claude_shaped("codex", PATH, entry_cmd, stop_timeout, dry_run)
    if not dry_run and _our_entries() != before:     # unchanged hooks keep their approvals: so must the snapshot
        save_trust_snapshot(before)
    return change


def argv(prompt, options, workdir, deadline, cwd):
    model = options.get("model")
    out = os.path.join(workdir, "out.json")
    # approval_policy=never matters: with the user's auto_review approver, read-only alone let apply_patch through.
    cmd = ["codex", "exec", "-s", "read-only", "-c", 'approval_policy="never"', "--skip-git-repo-check", "--json",
           "--output-schema", str(base.schema_path()), "-o", out]
    return cmd + (["-m", model] if model else []) + ["-"], prompt, out


def reads(stdout, cwd):
    """Codex reads files only through shell commands: the files each finished command named."""
    cmds = [e["item"].get("command") or "" for e in base.events(stdout) if e.get("type") == "item.completed"
            and isinstance(e.get("item"), dict) and e["item"].get("type") == "command_execution"]
    return {"calls": len(cmds), "paths": [p for c in cmds for p in base.shell_paths(c, cwd)]}


AUTHOR = base.Author(
    parse=lambda phase, payload: parse_claude_shaped("codex", payload),
    encode=lambda phase, verdict: base.encode(phase, verdict, notice=True, context=True),
    install=install,
    uninstall=lambda: uninstall_claude_shaped(PATH),
    can_block_at_stop=True, can_notice=True, has_plan_gate=False,
    can_add_context=True)       # codex-rs hooks output_parser.rs: parse_user_prompt_submit reads additionalContext
REVIEWER = base.Reviewer(argv=argv, parse=lambda stdout, out_file: base.parse_wrapped(stdout, out_file),
                         usage=base.no_usage, reads=reads)
