"""Merge reviewer findings into one allow/block decision and the message the author sees."""
import difflib
import hashlib
import json
import os

from .adapters import MARKER

RANK = {"blocker": 0, "major": 1, "minor": 2, "nit": 3}


def _canon(path):
    return os.path.normpath(path) if path else path


def same(a, b):
    """The one test for "the same issue": same file, nearby line, similar claim."""
    return (_canon(a["file"]) == _canon(b["file"]) and abs((a["line"] or 0) - (b["line"] or 0)) <= 3
            and difflib.SequenceMatcher(None, a["claim"].lower(), b["claim"].lower()).ratio() > 0.55)


def dedupe(findings):
    """Same issue -> keep the most severe; remember who agreed and every [slot, path] that raised it."""
    kept = []
    for f in sorted(findings, key=lambda f: (RANK[f["severity"]], -f["confidence"])):
        dup = next((k for k in kept if same(k, f)), None)
        if dup:
            dup["reviewers"] = sorted(set(dup["reviewers"]) | {f["reviewer"]})
            dup["confidence"] = max(dup["confidence"], f["confidence"])
            dup["pairs"] = sorted(map(list, {*map(tuple, dup.get("pairs", [])), *map(tuple, f.get("pairs", []))}))
        else:
            kept.append({**f, "reviewers": [f["reviewer"]]})
    return kept


def gated(issues, gate="block"):
    """Issues opened before gates existed block."""
    return [f for f in issues if f.get("gate", "block") == gate]


def demote(issues):
    """After the confirm round nothing blocks again this cycle, but an issue it still found is real: it stays open
    as a suggestion instead of being dropped."""
    return [{**f, "gate": "advise"} for f in issues]


def decide(results, cfg, round_no, mode="block", carried=(), owned=None):
    """results: {reviewer: result-or-None}. Returns (action, issues, advisory): issues are the findings at or
    above `block_at`, each with a `gate`, and only `block`-gated ones block. A finding outside `owned` (the files the
    session's own tool calls changed; None = all) is a suggestion, marked `not_own`. Otherwise a blocker always
    blocks, a re-checked suggestion stays one, and anything else takes the review's `mode`."""
    rv = cfg["review"]
    findings = [{**f, "reviewer": r} for r, res in results.items() if res for f in res["findings"]]
    merged = dedupe(findings)
    advise = gated(carried, "advise")
    for f in merged:
        f["not_own"] = owned is not None and os.path.normpath(f["file"] or ".") not in owned
        f["gate"] = ("advise" if f["not_own"] else "block" if f["severity"] == "blocker" else
                     "advise" if any(same(f, c) for c in advise) else mode)
    threshold = RANK[rv["block_at"]]
    issues = [f for f in merged if RANK[f["severity"]] <= threshold and f["confidence"] >= rv["min_confidence"]]
    advisory = [f for f in merged if f not in issues]
    action = "block" if gated(issues) and round_no <= cfg["limits"]["max_rounds_per_turn"] else "allow"
    return action, issues, advisory


def loc(f):
    return f"{f.get('file') or '(general)'}" + (f":{f['line']}" if f.get("line") else "")


def items(issues):
    lines = []
    for i, f in enumerate(issues, 1):
        lines.append(f"{i}. [{f['severity']}] {loc(f)}: {f['claim']}  ({', '.join(f['reviewers'])})"
                     + ("  [not blocking: this file changed outside your own tool calls]" if f.get("not_own") else ""))
        if f["evidence"]:
            lines.append(f"   Evidence: {f['evidence']}")
        if f["suggested_fix"]:
            lines.append(f"   Fix: {f['suggested_fix']}")
    return lines


def key(f):
    """One issue's identity for "already sent in full": where, what, and its gate (a demoted one is new)."""
    return hashlib.sha1(json.dumps([f.get("file"), f.get("line"), f.get("claim"), f.get("gate", "block")]).encode()
                        ).hexdigest()[:12]


# The block lands after the author's answer to the user, so its reply would bury that answer: ask for it last.
CLOSE = ("When done, keep your reply to the reviewers brief, then end with a short answer to the user's request "
         "(what was done and the result, fixes included). Your last message is what the user reads.")


def message(assignments, issues, advisory, round_no, max_rounds, failed):
    """The block reason: a one-line header, then every finding whole (the author fixes better with all of it)."""
    who = ", ".join(r for r in assignments if r not in failed)
    lines = [f"{MARKER} ✗ {len(gated(issues))} to fix ({who} · round {round_no}/{max_rounds}). "
             "Disagree? Say why; reviewers read your reply.", ""]
    lines += items(gated(issues))
    for title, part in (("Not blocking; fix when convenient:", gated(issues, "advise")),
                        ("Minor notes (optional):", advisory)):
        if part:
            lines += ["", title] + items(part)
    return "\n".join(lines + ["", CLOSE])


def suggestions(advise, sent, session=None):
    """The next prompt's note on open suggestions: new ones (`key` not in `sent`) whole, the rest one line."""
    new, old = [f for f in advise if key(f) not in sent], [f for f in advise if key(f) in sent]
    n = f"{len(advise)} open suggestion{'s' if len(advise) != 1 else ''}"
    if not new:
        return f"{MARKER} ● {n} ({', '.join(map(loc, old))}), not blocking; details sent earlier."
    return "\n".join([f"{MARKER} ● {n}, not blocking; fix when convenient:"] + items(new) + (
        [f"Also open, sent earlier: {', '.join(map(loc, old))}"] if old else []) + [
        "To decline one, run `tagteam dismiss <file:line>" + (f" --session {session}" if session else "")
        + " --reason \"...\"`; reviewers see the reason."])
