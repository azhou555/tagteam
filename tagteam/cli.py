"""tagteam CLI: `hook <agent> <phase> [--check]`, `statusline`, `swiftbar`, `config`, `status`, `watch`, `install`, `uninstall`, `doctor`;
`background <job>` is the hook's own detached review; `heal` its detached self-heal tick."""
import argparse
import json
import os
import subprocess
import sys
import time
import traceback

from . import adapters, changes, config, core, desktop, doctor, harnesses, heal, health, install, ledger, live, quota, state


def hook(agent, phase):
    """Entry point for every agent hook. Never raises and never blocks on its own failure."""
    raw = sys.stdin.read()
    if os.environ.get("TAGTEAM_DEPTH") or os.environ.get("TAGTEAM", "").lower() == "off":
        print("{}")
        return
    ev = None
    try:
        ev = adapters.parse(agent, phase, json.loads(raw or "{}"))
        if ev is None or ev.phase == "ignore":
            print("{}")
            return
        repo = core.changes.repo_root(ev.cwd)
        if repo and os.path.exists(os.path.join(repo, ".tagteam-off")):
            print("{}")
            return
        try:
            cfg = config.load(repo)
        except config.ConfigError as e:
            state.log("config error, not reviewing", agent=agent, phase=phase, error=str(e))
            print(_not_reviewed(ev, "config error"))
            return
        missed = ev.phase == "turn-end" and agent in cfg["authors"]["review"] and core.missed_start(ev, repo)
        if missed:
            print(_not_reviewed(ev, "hook error at the start of the turn") if missed == "new" else "{}")
            return
        since = time.time()
        verdict = core.HANDLERS[ev.phase](ev, cfg)
        if not core.can_notice(ev):                  # nothing shows here: a turn problem goes to the desktop
            if ev.phase in ("turn-end", "plan-gate"):
                core.alert(ev, since)
        elif ev.phase == "turn-end" and verdict and verdict.get("action") == "allow" and verdict.get("message"):
            verdict = {**verdict, "message": verdict["message"] + _notice()}   # stamped only when it is shown
        print(adapters.encode(agent, ev.phase, verdict))
        try:
            heal.maybe_start()
        except Exception:
            pass
    except Exception as e:
        state.log("hook error", agent=agent, phase=phase, error=repr(e), tb=traceback.format_exc()[-2000:])
        try:
            live.note_error()
        except Exception:
            pass
        out = "{}"
        try:
            if ev is not None and ev.phase in ("pre", "touch") and agent in ledger.AUTHORS:
                ledger.distrust(ev)                  # the call went unrecorded
            elif ev is not None and ev.phase == "turn-start":
                core.start_failed(ev)
        except Exception:
            pass
        try:
            if ev is not None and ev.phase in ("turn-end", "plan-gate"):
                out = _not_reviewed(ev, "hook error")
            else:                                    # these phases show no message, so a crash goes to the desktop
                desktop.alert(agent, ev.session_id if ev else "", f"{health.GLYPH['broken']} {agent} hook failed, so "
                              "this turn may not be reviewed → see tagteam.log")
        except Exception:
            pass
        print(out)


def _not_reviewed(ev, why):
    """The allow verdict for a turn tagteam could not review, saying so in the agent, or on the desktop where the
    agent can't show it. Phases that show no message get an empty verdict."""
    if ev.phase not in ("turn-end", "plan-gate"):
        return adapters.encode(ev.agent, ev.phase, None)
    text = f"{health.GLYPH['broken']} not reviewed: {why}, see tagteam.log"
    if not core.can_notice(ev):
        desktop.alert(ev.agent, ev.session_id, text)
    return adapters.encode(ev.agent, ev.phase, {"action": "allow", "message": f"{adapters.MARKER} {text}"})


def _notice():
    """health.notice(), or "" if it fails: an advisory line must never cost the verdict it rides on."""
    try:
        return health.notice()
    except Exception as e:
        state.log("health notice failed", error=repr(e))
        return ""


def background(job):
    """The detached half of a non-blocking turn end, started by the hook; never raises."""
    try:
        core.background(job, alarm=True)
    except Exception as e:
        state.log("background review error", error=repr(e), tb=traceback.format_exc()[-2000:])
        try:
            live.note_error()
        except Exception:
            pass


def heal_tick():
    """The detached self-heal tick a hook started; never raises."""
    try:
        heal.tick(config.load())
    except Exception as e:
        state.log("heal tick error", error=repr(e), tb=traceback.format_exc()[-2000:])


def check(agent, phase):
    """Fails closed, unlike `hook`: parse stdin with the real harness parser and run nothing else."""
    try:
        ev = adapters.parse(agent, phase, json.loads(sys.stdin.read()))
        if ev is None or ev.phase == "ignore":
            raise ValueError(f"payload is not a {agent} {phase} event")
    except Exception as e:
        print(f"{agent} {phase}: {e!r}", file=sys.stderr)
        return 1
    print(f"ok {agent} {phase}")
    return 0


def statusline():
    """Claude Code status line: save its JSON for the quota reader, show the user's original line, then ours."""
    try:
        raw = sys.stdin.buffer.read().decode(errors="replace")
    except Exception:
        raw = ""
    try:
        q = state.path("quota", "claude.json")
        tmp = q.with_name(f"claude.json.{os.getpid()}")
        tmp.write_text(raw)
        tmp.replace(q)
    except Exception:
        pass
    try:
        orig = state.HOME / "statusline.orig"
        if orig.exists() and orig.read_text().strip():
            r = subprocess.run(["sh", "-c", orig.read_text()], input=raw, capture_output=True, text=True)
            if r.returncode == 0 and r.stdout.rstrip("\n"):
                print(r.stdout.rstrip("\n"))
    except Exception:
        pass
    try:
        print(live.statusline_segment(raw))
    except Exception:
        pass


def status(days):
    cfg = config.load()
    now = time.time()
    print("Headroom (fraction of usage limit left):")
    shown = harnesses.in_use(cfg)
    for a, ac in cfg["routing"]["quota"]["agents"].items():
        if a not in shown:
            continue
        h = quota.headroom(a, cfg, now)
        tier = ac["tier"]
        print(f"  {a:8} {tier:8} {'unknown' if h is None else f'{h:.0%}'}")
    runs = state.read_jsonl(state.path("runs.jsonl"), now - days * 86400)
    print(f"\nReviews in the last {days}d: {len(runs)}  (blocked {sum(r['action'] == 'block' for r in runs)})")
    hist = state.read_jsonl(state.path("history.jsonl"), now - days * 86400)
    print(f"Reviewer calls in the last {days}d: {len(hist)}")
    by = {}
    for r in hist:
        b = by.setdefault(r["reviewer"], {"n": 0, "fail": 0, "secs": 0.0})
        b["n"] += 1
        b["fail"] += 0 if r.get("ok") else 1
        b["secs"] += r.get("duration", 0)
    for a, b in sorted(by.items(), key=lambda kv: -kv[1]["n"]):
        share = b["n"] / len(hist)
        print(f"  {a:8} {b['n']:4} ({share:.0%})  failed {b['fail']}  avg {b['secs'] / b['n']:.0f}s")
    print("\n" + "\n".join(live.week_lines(now)))
    running = live.active(now)
    if running:
        print("\nRunning now:")
        for r in running:
            print(f"  {r['run_id']}  {r['author']:7} -> {','.join(r['reviewers'])}  {now - r['started']:.0f}s"
                  f"{'  in background' if r.get('background') else ''}")
    if runs:
        print("\nRecent runs:")
        for r in runs[-5:]:
            who = ",".join(live.reviewer_label(r, n) for n in r["reviewers"]) or "-"
            print(f"  {r['run_id']}  {r['author']:7} -> {who:20} {live.summary(r)}"
                  f"  ({live._mode(r)})")


def show_config():
    try:
        cfg, sources = config.load_with_sources(core.changes.repo_root(os.getcwd(), strict=False), note_legacy=True)
    except config.ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 1
    for k, v in config.flat(cfg).items():
        print(f"{k} = {json.dumps(v)}  # {sources[k]}")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="tagteam", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Cross-agent review for coding agents. When Claude Code or Codex finishes a turn that changed\n"
                    "code, a plan or a design, a different agent reviews the change. Copilot CLI, Antigravity (agy)\n"
                    "and OpenCode are optional: `tagteam install --all`.",
        epilog="Start with `tagteam install`. Then `tagteam doctor` checks each agent, `tagteam watch` shows\n"
               "reviews live, and `tagteam config` prints every setting.")
    sub = p.add_subparsers(dest="cmd", metavar="command")
    h = sub.add_parser("hook", help="internal: run by the agents' hooks")
    h.add_argument("agent", choices=list(harnesses.ALL))
    h.add_argument("phase")
    h.add_argument("--check", action="store_true", help="parse stdin only; exit 1 if it is not a valid payload")
    sub.add_parser("statusline", help="internal: the Claude status line")
    sub.add_parser("swiftbar", help="internal: the menu bar item")
    sub.add_parser("config", help="print the effective config and where each value came from")
    s = sub.add_parser("status", help="usage headroom per agent and reviews over the last days")
    s.add_argument("--days", type=int, default=7)
    i = sub.add_parser("install", help="pick reviewers and add tagteam's hooks to your agents (asks before writing)")
    i.add_argument("--dry-run", action="store_true", help="show what would change, with a diff of each file; write nothing")
    i.add_argument("--agents", help="agents to wire hooks for (default: Claude Code, Codex and any already wired)")
    i.add_argument("--all", action="store_true", help="also offer the optional agents: Copilot CLI, Antigravity (agy), OpenCode")
    i.add_argument("--reviewers", help="agents that may review your changes, in order; saves reviewers.use")
    i.add_argument("--authors", help="agents whose turns get reviewed; saves authors.review")
    i.add_argument("--menubar", action=argparse.BooleanOptionalAction, default=True,
                   help="add the macOS menu bar item and Spotlight launcher (default); --no-menubar leaves them alone")
    i.add_argument("--yes", action="store_true", help="don't prompt or ask to confirm; without --reviewers the saved list is kept")
    d = sub.add_parser("doctor", help="check each agent's hooks and reviewer status; read-only")
    d.add_argument("--probe", action="store_true", help="also run one tiny real review per listed reviewer (costs money)")
    d.add_argument("--clear", action="store_true", help="re-enable reviewers the sandbox disabled and resume paused ones, then check")
    d.add_argument("--fix", action="store_true", help="run one self-heal pass now (may probe reviewers), then check")
    w = sub.add_parser("watch", help="live view of running and recent reviews")
    w.add_argument("--once", action="store_true")
    sub.add_parser("uninstall", help="remove tagteam's hooks, status line, menu bar item and launcher")
    b = sub.add_parser("background", help="internal: a non-blocking review, started by the Stop hook")
    b.add_argument("job")
    sub.add_parser("heal", help="internal: the detached self-heal tick")
    x = sub.add_parser("dismiss", help="decline an open suggestion with a reason reviewers will read")
    x.add_argument("where", help="the suggestion's location as listed, e.g. tagteam/sandbox.py:59")
    x.add_argument("--reason", required=True)
    x.add_argument("--session", help="the session named in the suggestion list (needed when several have it open)")
    a = p.parse_args(argv)
    if a.cmd is None:
        p.print_help()
        return
    if a.cmd == "hook":
        if a.check:
            sys.exit(check(a.agent, a.phase))
        hook(a.agent, a.phase)
    elif a.cmd == "statusline":
        statusline()
    elif a.cmd == "swiftbar":
        live.main(["swiftbar"])
    elif a.cmd == "config":
        sys.exit(show_config())
    elif a.cmd == "status":
        status(a.days)
    elif a.cmd == "doctor":
        if a.fix:
            try:
                cfg = config.load()
            except config.ConfigError as e:
                sys.exit(f"config error: {e}")
            events = heal.tick(cfg)
            print("a heal tick is already running" if events is None else
                  "\n".join(f"{e['reviewer'] or 'tagteam'} {e['action']}: {e['why']}" for e in events) or "nothing to fix")
        sys.exit(doctor.run(a.probe, a.clear))
    elif a.cmd == "watch":
        live.watch(once=a.once)
    elif a.cmd == "install":
        names = {k: a.__dict__[k].split(",") if a.__dict__[k] else None for k in ("reviewers", "authors")}
        bad = [n for v in names.values() for n in v or [] if n not in harnesses.ALL]
        if bad:
            p.error(f"unknown agent: {', '.join(bad)} (choose from {', '.join(harnesses.ALL)})")
        try:
            agents = a.agents.split(",") if a.agents else None
            rc = install.run(agents, names["reviewers"], names["authors"], a.yes, a.dry_run, a.menubar, a.all)
        except config.ConfigError as e:
            sys.exit(f"config error: {e}")
        sys.exit(rc)
    elif a.cmd == "background":
        background(a.job)
    elif a.cmd == "heal":
        heal_tick()
    elif a.cmd == "dismiss":
        try:
            session, n = core.dismiss(changes.repo_root(os.getcwd()), a.where, a.reason, a.session)
        except (ValueError, RuntimeError) as e:
            sys.exit(str(e))
        print(f"dismissed {n} suggestion{'s' if n != 1 else ''} at {a.where} ({session})")
    elif a.cmd == "uninstall":
        install.uninstall()
