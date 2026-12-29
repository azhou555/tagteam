"""Install: each harness merges its hook config (every entry carries TAG so uninstall and re-install touch
exactly ours; Orca's and other entries are left alone); this module adds the menu bar item and launcher."""
import difflib
import importlib.metadata
import json
import os
import pathlib
import select
import shlex
import shutil
import subprocess
import sys
import time

from . import config, harnesses, live, resources, state
from .harnesses import base
from .harnesses import codex as codex_h

H = pathlib.Path.home()
SWIFTBAR_APP = pathlib.Path("/Applications/SwiftBar.app")
SWIFTBAR_DOMAIN = "com.ameba.SwiftBar"
SWIFTBAR_DIR = H / "SwiftBar"                                       # used only if SwiftBar has no folder yet
SWIFTBAR_OLD_DIR = state.HOME / "swiftbar"                          # earlier default; SwiftBar skips hidden dirs
SWIFTBAR_PLUGIN = "tagteam.1s.sh"                                   # SwiftBar reads the refresh interval from the name
OLD_PLUGINS = ("tagteam.2s.sh",)                                    # earlier intervals; install replaces them
SWIFTBAR_ENABLE = "swiftbar://enableplugin?name=tagteam"           # undoes a "Disable Plugin" SwiftBar remembers
LAUNCHER = H / "Applications" / "tagteam.app"                       # Spotlight: type "tagteam" to open the menu bar item
LAUNCHER_MARK = "Contents/Resources/tagteam-launcher"               # ownership marker inside the bundle
SWIFTBAR_MARK = "# Written by `tagteam install`; removed by `tagteam uninstall`."


def entry_argv():
    """argv that runs this tagteam: the installed executable, else this script, else `python -m tagteam`."""
    found = shutil.which("tagteam")
    if found:
        return [os.path.abspath(found)]
    me = os.path.realpath(sys.argv[0])
    if os.path.isfile(me) and os.access(me, os.X_OK):
        return [me]
    return [sys.executable, "-m", "tagteam"]                        # never point hooks at an unexecutable path


def entry():
    """The same, as a shell command prefix."""
    return shlex.join(entry_argv())


def check_agent(name):
    """Run the real hook parser on the bundled Stop payload in a child; 0 means this install can parse it."""
    payload = resources.path(f"fixtures/{name}-stop.json").read_text()
    try:
        r = subprocess.run([*entry_argv(), "hook", name, "turn-end", "--check"], input=payload,
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"  {e}", file=sys.stderr)
        return 1
    if r.returncode:
        print(f"  {r.stderr.strip()}", file=sys.stderr)
    return r.returncode


CHANGE, GOOD, ATTENTION, ERROR = (live.KINDS[k]["ansi"] for k in ("running", "passed", "unresolved", "blocked"))


def _paint():
    """Colors only on a terminal, and never with NO_COLOR set."""
    return live.Paint(sys.stdout.isatty() and not os.environ.get("NO_COLOR"))


def _names(names, c):
    return ", ".join(c.agent(n) for n in names)


PICK_KEYS = {"\x1b[A": "up", "\x1b[B": "down", "k": "up", "j": "down", " ": "toggle", "\n": "done", "\r": "done"}


def pick_step(n, cursor, chosen, key):
    """One keypress in the picker: the (cursor, chosen) after it. `chosen` holds indexes in the order picked."""
    if key in ("up", "down"):
        return (cursor + (1 if key == "down" else -1)) % n, chosen
    if key == "toggle":
        return cursor, [i for i in chosen if i != cursor] if cursor in chosen else chosen + [cursor]
    return cursor, chosen


def _key(fd):
    ch = os.read(fd, 1).decode(errors="ignore")
    while ch.startswith("\x1b") and len(ch) < 3 and select.select([fd], [], [], 0.05)[0]:
        ch += os.read(fd, 1).decode(errors="ignore")    # an arrow key is ESC [ A; a lone ESC is ignored
    return PICK_KEYS.get(ch)


def _pick(detected, preselected, notes, ordered=True):
    """Arrow keys move, space selects, enter saves. Reviewers (`ordered`): a pick's number is its place in the
    review order. Authors: a pick is just marked."""
    import termios
    import tty
    fd, out = sys.stdin.fileno(), sys.stdout
    cursor, chosen, c = 0, [detected.index(n) for n in preselected], _paint()
    if ordered:
        print(c.bold("Pick the agents that may review your changes.") + " Each one you pick "
              + c.bold(c.fg(ATTENTION, "receives your diffs")) + ".\n"
              + c.dim("↑/↓ move · space select · enter save. Numbers are the review order; "
                      "pick none to save nothing."))
    else:
        print("\n" + c.bold("Pick the agents whose turns get reviewed.") + " An unpicked agent works unreviewed.\n"
              + c.dim("↑/↓ move · space select · enter save."))

    def row(i, name):
        mark = c.brand("›") if i == cursor else " "
        num = " " if i not in chosen else c.bold(c.fg(GOOD, str(chosen.index(i) + 1) if ordered else "x"))
        return f"\x1b[2K{mark} [{num}] {c.agent(name, f'{name:8}')}{c.dim(notes.get(name, ''))}\n"

    def draw(first):
        out.write(("" if first else f"\x1b[{len(detected)}F") + "".join(row(i, n) for i, n in enumerate(detected)))
        out.flush()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        out.write("\x1b[?25l")
        draw(True)
        while (key := _key(fd)) != "done":
            cursor, chosen = pick_step(len(detected), cursor, chosen, key)
            draw(False)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        out.write("\x1b[?25h")
        out.flush()
    return [detected[i] for i in chosen]


def ask_consent(detected, preselected, notes=None):
    """The picker on a terminal, else a numbered prompt on stdin. Returns the picked agents in order; none is [].
    End of input (no one there to answer, e.g. stdin is /dev/null) is None: keep what is saved."""
    notes = notes or {}
    if sys.stdin.isatty() and sys.stdout.isatty():
        return _pick(detected, preselected, notes)
    c = _paint()
    print("These agents can review your changes. Each one you pick " + c.bold(c.fg(ATTENTION, "receives your diffs"))
          + ". Pick reviewers in order (e.g. 2,1), or press Enter for none:")
    for i, name in enumerate(detected, 1):
        print(f"  {i}. [{'x' if name in preselected else ' '}] {c.agent(name, f'{name:8}')}{c.dim(notes.get(name, ''))}")
    if preselected:
        print("  ([x] = enabled in your old config; type their numbers to keep them)")
    while True:
        line = sys.stdin.readline()
        if not line:
            print(c.dim("no answer (end of input): reviewers.use stays as it is"))
            return None
        if not line.strip():
            return []
        try:
            nums = [int(t) for t in line.replace(",", " ").split()]
            if not all(1 <= n <= len(detected) for n in nums):
                raise ValueError
        except ValueError:
            print(f"Enter numbers 1-{len(detected)} separated by commas, or press Enter for none:")
            continue
        return list(dict.fromkeys(detected[n - 1] for n in nums))


SIGN_IN = {True: "credentials found", None: "sign-in unknown", False: "signed out"}    # logged_in is never False today


def reviewer_note(name, cfg):
    """What a reviewer runs with, from config: `model sonnet · credentials found`."""
    r = cfg.get("reviewers", {}).get(name, {})
    bits = [f"model {r['model']}" if r.get("model") else "default model"]
    if r.get("effort"):
        bits.append(f"{r['effort']} effort")
    return " · ".join(bits + [SIGN_IN[harnesses.get(name).logged_in()]])


def choose_reviewers(reviewers, yes, shown=None):
    """The reviewer list to save as `reviewers.use`, or None to leave it as it is. Never derived from detection:
    the list comes from --reviewers or an answer at the prompt, and --yes alone picks none. `shown`: the agents to
    offer (default: every installed one)."""
    found = [n for n in (harnesses.detected() if shown is None else shown) if harnesses.get(n).reviewer]
    use = None
    if reviewers is None and not yes and found:
        cfg = config.load()
        old = cfg.get("reviewers", {})
        use = old.get("use")                          # None: never saved; [] was saved on purpose
        reviewers = ask_consent(found, [n for n in use if n in found] if use is not None
                                else [n for n in found if old.get(n, {}).get("enabled") is True],
                                {n: reviewer_note(n, cfg) for n in found})
    if reviewers or (reviewers == [] and use):        # deselecting a saved list at the prompt clears it
        return reviewers
    return None


def choose_authors(authors, yes, agents):
    """The author list to save as `authors.review`, or None to keep it. Asked only on a terminal (a script passes
    --authors). Agents this install doesn't wire keep their setting."""
    if authors is not None or yes or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return authors
    wired = [n for n in harnesses.ALL if n in agents and harnesses.get(n).author]
    current = config.load()["authors"]["review"]
    if not wired:
        return None
    picked = _pick(wired, [n for n in wired if n in current], {}, ordered=False)
    new = [n for n in harnesses.ALL if n in picked or (n in current and n not in wired)]
    return None if set(new) == set(current) else new


def save_consent(reviewers, authors, dry_run=False):
    """Save who may review (`reviewers.use`; None leaves it) and whose turns are reviewed (`authors.review`)."""
    saved, c = {}, _paint()
    if reviewers is not None:
        saved["reviewers"] = ("reviewers", "use", reviewers)
    elif not config.load().get("reviewers", {}).get("use"):
        print(c.fg(ATTENTION, "no reviewer list saved: nothing is reviewed") + " until you run "
              "`tagteam install --reviewers codex,claude` (names in your preferred order)")
    if authors is not None:
        saved["authors"] = ("authors", "review", authors)
    for table, key, items in saved.values():
        print(f"{'would save' if dry_run else 'saved'} {table}.{key} = "
              + (_names(items, c) or c.fg(ATTENTION, "(none): nothing is reviewed")))
        if not dry_run:
            config.save_user(table, key, items)


def set_consent(reviewers, authors, yes, dry_run=False):
    save_consent(choose_reviewers(reviewers, yes), authors, dry_run)


def intro(c):
    return (f"{c.bold(c.brand('tagteam'))} {c.dim(_version())}\n"
            "When a coding agent finishes a turn that changed code, a plan or a design, a different agent reviews the "
            "change,\nread-only. Large changes, plans and designs wait for the review; small ones are reviewed in the "
            "background.\nReviews run on this machine through the agent apps you already use. "
            + c.bold("Your diffs go only to the reviewers you pick.") + "\n")


def _version():
    try:
        return importlib.metadata.version("tagteam")
    except importlib.metadata.PackageNotFoundError:
        return "(from a checkout)"


def _tilde(p):
    p = str(p)
    return "~" + p[len(str(H)):] if p.startswith(str(H) + os.sep) else p


def agent_lines(c, shown):
    """One line per main agent and per optional one in `shown`, then the installed optional ones left out."""
    found = harnesses.detected()
    for name, h in harnesses.ALL.items():
        if name not in shown and name not in harnesses.MAIN:
            continue
        if name not in found:
            yield "  " + c.dim(f"{name:9}not installed")
            continue
        signed = h.logged_in()
        sign_in = c.fg(GOOD, SIGN_IN[signed]) if signed else c.dim(SIGN_IN[signed])
        hooks = c.fg(GOOD, "tagteam hooks in place") if harnesses.has_hooks(name) else c.dim("no tagteam hooks yet")
        yield f"  {c.agent(name, f'{name:9}')}installed · {sign_in} · {hooks}"
    hidden = [n for n in found if n not in shown]
    if hidden:
        yield "  " + c.dim(f"Also installed: {', '.join(hidden)}. `tagteam install --all` offers them too.")


def plan(agents, menubar=True):
    """Everything install would change, worked out without writing: each agent's hook check, every hook file
    rendered (name -> (path, old text, new text)), whether the routing migration applies, and the menu bar line
    (None: --no-menubar)."""
    routing = config.migrate_routing(dry_run=True)
    cfg = config.load(note_legacy=True)
    stop_timeout = 2 * cfg["review"]["deadline_s"] + 60     # a wait for a background review, then our own
    entry_cmd = entry()
    files = {}
    for name, h in harnesses.ALL.items():
        if name in agents and h.author:
            rc = check_agent(name)
            if rc:
                print(_paint().fg(ATTENTION, f"{name}: kept existing hooks") + f" (check failed with exit {rc}; "
                      f"`{entry_cmd} hook {name} turn-end --check` shows why)")
                continue
            files[name] = h.author.install(entry_cmd, stop_timeout, True)
    return {"entry": entry_cmd, "stop_timeout": stop_timeout, "files": files, "routing": routing,
            "menubar": menubar_plan() if menubar else None}


def _same(old, new):
    try:
        return json.loads(old) == json.loads(new)
    except ValueError:
        return old == new                                 # a plugin file, not JSON


def describe(old, new):
    """One line for a hook file's change: hooks added or updated, and the Claude status line taken over."""
    try:
        o = json.loads(old) if old.strip() else {}
    except ValueError:
        o = None
    try:
        n = json.loads(new)
    except ValueError:
        n = new

    def rest(d):
        return {k: v for k, v in d.items() if k != "statusLine"} if isinstance(d, dict) else d
    what = []
    if _same(old, new):
        return "already up to date"
    if rest(o) != rest(n):
        what.append("create it with tagteam's hooks" if not old else
                    "update tagteam's hooks" if base.TAG in old else "add tagteam's hooks")
    if isinstance(o, dict) and isinstance(n, dict) and o.get("statusLine") != n.get("statusLine"):
        what.append("show tagteam in your status line (your own command still runs)")
    return "; ".join(what) or "already up to date"


def summary(p, reviewers, authors, c=None):
    """What install will do, one row per file or setting. Changes stand out; what stays as it is is dimmed."""
    c = c or live.Paint(False)

    def change(text):
        return c.dim(text) if text == "already up to date" or text.startswith("skipped") else c.fg(CHANGE, text)
    rows = [(_tilde(path), change(describe(old, new))) for path, old, new in p["files"].values()]
    current = config.load().get("reviewers", {}).get("use")
    settings = [c.fg(CHANGE, 'routing.mode = "quota"') + " (keeps how your existing config routes reviews)"] \
        if p["routing"] else []
    settings.append(c.fg(CHANGE, "reviewers.use = ") + (_names(reviewers, c) or c.fg(ATTENTION, "(none): nothing is reviewed"))
                    if reviewers is not None and reviewers != current
                    else c.dim("reviewers.use stays ") + _names(current, c) if current
                    else c.fg(ATTENTION, "reviewers.use not set: nothing is reviewed until you pick reviewers"))
    cfg = config.load()
    current = cfg["authors"]["review"]
    known = [n for n in current if n in harnesses.in_use(cfg) or n in p["files"]]
    settings.append(c.fg(CHANGE, "authors.review = ")
                    + (_names(authors, c) or c.fg(ATTENTION, "(none): nothing is reviewed"))
                    if authors is not None and authors != current
                    else c.dim("authors.review stays ") + (_names(known, c) or c.fg(ATTENTION, "(none)"))
                    + (c.dim(" (and optional agents, once set up)") if len(known) < len(current) else ""))
    rows += [(_tilde(state.HOME / "config.toml") if i == 0 else "", s) for i, s in enumerate(settings)]
    rows.append(("menu bar", change(p["menubar"] or "skipped (--no-menubar): SwiftBar and the launcher are left "
                                                    "as they are")))
    w = max(len(label) for label, _ in rows) + 3
    return ("\n" + c.bold("tagteam install will:") + "\n" + "".join(f"  {label:{w}}{text}\n" for label, text in rows)
            + c.dim("Each file is copied beside itself as <name>.tagteam-bak-<time> before it changes."))


def diffs(p, c=None):
    c = c or live.Paint(False)
    out = []
    for path, old, new in p["files"].values():
        out += difflib.unified_diff(old.splitlines(), new.splitlines(), str(path), f"{path} (after install)",
                                    lineterm="")
    return "\n".join(c.bold(ln) if ln.startswith(("---", "+++")) else c.fg(GOOD, ln) if ln.startswith("+")
                     else c.fg(ERROR, ln) if ln.startswith("-") else c.dim(ln) if ln.startswith("@@") else ln
                     for ln in out)


def confirm():
    print("\n" + _paint().bold("Apply? [Y/n] "), end="", flush=True)
    return sys.stdin.readline().strip().lower() in ("", "y", "yes")


def apply(p):
    """Write what `plan` worked out: the routing migration, each hook file (atomic, backed up), then the menu bar.
    A hook failure raises; a menu bar failure is reported and leaves the hooks in place."""
    if p["routing"] and config.migrate_routing():
        print('kept quota routing for your existing config (routing.mode = "quota")')
    for name, (path, old, new) in p["files"].items():
        if not _same(old, new):                           # an up-to-date file keeps its bytes and gets no backup
            harnesses.get(name).author.install(p["entry"], p["stop_timeout"], False)
    try:
        if p["menubar"] is not None:
            install_swiftbar()
    except (OSError, subprocess.CalledProcessError) as e:
        print(_paint().fg(ATTENTION, f"menu bar: failed ({e}).") + " Hooks are in place, so reviews still run; "
              "re-run install to retry.")
    n = live.backfill()
    if n:
        print(f"seeded {n} past reviews into {state.path('runs.jsonl')}")


def install(agents):
    """Hooks and menu bar for `agents`, with no prompts."""
    apply(plan(agents))


def next_steps(p):
    cfg = config.load()
    use, c = cfg.get("reviewers", {}).get("use") or [], _paint()
    print("\n" + c.bold("Next:"))
    trust = harnesses.get("codex").hook_trust
    if "codex" in p["files"] and trust and trust() != "trusted":   # also hooks left unapproved by an earlier install
        n = codex_h.waiting()
        hooks = f"{n} hook{'s' if n != 1 else ''}" if n else "hooks"
        print("  - " + c.bold(c.fg(ATTENTION, "Action needed:")) + f" open {c.agent('codex')}, run /hooks, and "
              f"approve tagteam's {hooks}. Codex runs no new hook until you do.")
    author = next((a for a in p["files"] if a in cfg["authors"]["review"] and any(r != a for r in use)), None)
    if author:
        print(f"  - {c.bold('Try it:')} ask {c.agent(author)} for a change of {cfg['triggers']['min_changed_lines']}+ "
              f"lines. When its turn ends, {' or '.join(c.agent(r) for r in use if r != author)} reviews it; "
              "`tagteam watch` or the menu bar shows it live.")
    elif not use:
        print("  - " + c.fg(ATTENTION, "Nothing is reviewed yet:") + " run `tagteam install` again and pick reviewers.")
    print(f"  - {c.bold('Settings:')} {_tilde(state.HOME / 'config.toml')} (`tagteam config` shows every value). "
          "Re-run `tagteam install` to change reviewers; `tagteam uninstall` removes everything.")
    from . import doctor
    print("\n" + c.bold("Health check (`tagteam doctor`):"))
    doctor.run(False, False)


def run(agents, reviewers, authors, yes, dry_run, menubar=True, everything=False):
    """`tagteam install`: say what tagteam is, choose reviewers, show the plan, confirm, apply, say what's next.
    Nothing is written before the confirm. `agents` None wires the main agents and any optional one already wired
    or named in `authors`; `everything` (--all) offers and wires every installed agent. Returns the exit code."""
    c = _paint()
    found = harnesses.detected()
    named = {*(agents or ()), *(reviewers or ()), *(authors or ())}
    shown = found if everything else [n for n in found if n in named or n in harnesses.in_use(config.load())]
    if agents is None:
        agents = [n for n in shown if everything or n in harnesses.MAIN or n in (authors or ()) or harnesses.has_hooks(n)]
    print(intro(c))
    print("\n".join(agent_lines(c, shown)) + "\n")
    if len(shown) < 2 or not agents:                      # no agents: only optional reviewers, no author to wire
        print(c.fg(ERROR, "tagteam needs two agents: one writes, a different one reviews.")
              + (" Run `tagteam install --all` to use the optional ones you have." if len(found) > 1 else
                 f" Installed: {_names(found, c) or 'none'}.\nInstall and sign in to "
                 f"{' or '.join(c.agent(n) for n in harnesses.MAIN if n not in found)}, then run `tagteam install` again."))
        return 1
    try:
        use = choose_reviewers(reviewers, yes, shown)
        authors = choose_authors(authors, yes, agents)
        p = plan(agents, menubar)
        print(summary(p, use, authors, c))
        if dry_run:
            print("\n" + (diffs(p, c) or c.dim("no hook file changes")) + "\n\n" + c.bold("(dry run: nothing was written)"))
            return 0
        if not yes and not confirm():
            print(c.dim("nothing was changed"))
            return 1
    except KeyboardInterrupt:
        print("\n" + c.dim("cancelled: nothing was changed"))
        return 130
    try:
        apply(p)
    except (OSError, ValueError) as e:
        print("\n" + c.bold(c.fg(ERROR, f"install stopped: {e}")) + "\nFiles updated above were backed up first (names shown). Fix the cause and "
              "run `tagteam install` again; it replaces only tagteam's own entries.")
        return 1
    save_consent(use, authors)
    next_steps(p)
    return 0


def _swiftbar_dir():
    if state.extras_off() or not shutil.which("defaults"):                # not macOS: no SwiftBar
        return None
    r = subprocess.run(["defaults", "read", SWIFTBAR_DOMAIN, "PluginDirectory"], capture_output=True, text=True)
    return pathlib.Path(os.path.expanduser(r.stdout.strip())) if r.returncode == 0 and r.stdout.strip() else None


def swiftbar_plugin():
    env = f"TAGTEAM_HOME='{os.environ['TAGTEAM_HOME']}' " if os.environ.get("TAGTEAM_HOME") else ""
    return ("#!/bin/sh\n"
            "# <swiftbar.title>tagteam</swiftbar.title>\n"
            "# <swiftbar.hideAbout>true</swiftbar.hideAbout>\n"
            "# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>\n"
            "# <swiftbar.hideLastUpdated>true</swiftbar.hideLastUpdated>\n"
            "# <swiftbar.hideDisablePlugin>true</swiftbar.hideDisablePlugin>\n"
            f"{SWIFTBAR_MARK}\n"
            f"{env}exec {entry()} swiftbar\n")


def _ours_plugin(p):
    try:
        return SWIFTBAR_MARK.encode() in p.read_bytes()             # bytes: a binary plugin is simply not ours
    except OSError:
        return False


def _remove_plugins(d, names=(SWIFTBAR_PLUGIN, *OLD_PLUGINS)):
    """Delete tagteam's plugins in `d`, never a user's file of the same name. Returns the paths removed."""
    gone = [d / n for n in names if _ours_plugin(d / n)]
    for p in gone:
        p.unlink()
    return gone


def _menubar():
    """Where the plugin goes, as (folder, SwiftBar's current folder or None), or why the menu bar is skipped."""
    if state.extras_off():
        return "skipped (TAGTEAM_NO_MACOS_EXTRAS is set)"
    if not SWIFTBAR_APP.exists():
        return "skipped. SwiftBar isn't installed (macOS only: brew install --cask swiftbar, then re-run install)"
    current = _swiftbar_dir()
    legacy = current == SWIFTBAR_OLD_DIR
    if current and not legacy and any(part.startswith(".") for part in current.parts):
        return (f"skipped. SwiftBar ignores hidden folders, and its plugin folder {current} is inside one; "
                "pick a visible folder in SwiftBar's preferences, then re-run install")
    target = SWIFTBAR_DIR if current is None or legacy else current
    plugin = target / SWIFTBAR_PLUGIN
    if plugin.exists() and not _ours_plugin(plugin):
        return f"skipped. {plugin} exists and isn't tagteam's"
    return target, current


def _launcher_script():
    return (f'do shell script "{relaunch_sh()}"\n'
            'display notification "Look for the sage two-person icon in the menu bar." with title "tagteam"')


def _menubar_current(target, current):
    """The plugin, SwiftBar's folder and the launcher already match what install would write."""
    try:
        return (target == current and (target / SWIFTBAR_PLUGIN).read_text() == swiftbar_plugin()
                and not any(_ours_plugin(target / n) for n in OLD_PLUGINS)
                and (LAUNCHER / LAUNCHER_MARK).read_text() == _launcher_script())
    except OSError:
        return False


def menubar_plan():
    m = _menubar()
    if isinstance(m, str):
        return m
    target, current = m
    if _menubar_current(target, current):
        return "already up to date"
    return (f"write {_tilde(target / SWIFTBAR_PLUGIN)}"
            + (" and restart SwiftBar so it loads that folder" if target != current else "")
            + f"; add {_tilde(LAUNCHER)} so Spotlight finds tagteam")


def install_swiftbar():
    """Menu bar item via SwiftBar, if it's installed. Uses the user's plugin folder, or ~/SwiftBar if none.

    Order matters: the plugin is written before SwiftBar is repointed or the legacy copy is removed, so a
    failure leaves the previous setup working.
    """
    m = _menubar()
    if isinstance(m, str):
        print(f"menu bar: {m}")
        return
    target, current = m
    if _menubar_current(target, current):
        _start_swiftbar()                            # files match, but SwiftBar may be quit or the plugin disabled
        print("menu bar: already up to date")
        return
    legacy = current == SWIFTBAR_OLD_DIR
    plugin = target / SWIFTBAR_PLUGIN
    target.mkdir(parents=True, exist_ok=True)
    plugin.write_text(swiftbar_plugin())
    plugin.chmod(0o755)
    _remove_plugins(target, OLD_PLUGINS)             # two intervals would show two icons
    if target != current:
        subprocess.run(["defaults", "write", SWIFTBAR_DOMAIN, "PluginDirectory", str(target)], check=True)
        if legacy:
            _remove_plugins(current)
        subprocess.run(["pkill", "-x", "SwiftBar"], check=False)    # SwiftBar reads its folder only at launch
        for _ in range(25):
            if not _swiftbar_running():
                break
            time.sleep(0.2)
    _start_swiftbar()
    print(f"menu bar: wrote {plugin}")
    install_launcher()


def _start_swiftbar():
    if not _swiftbar_running():                      # opening a running SwiftBar pops "SwiftBar is already running"
        subprocess.run(["open", "-g", "-a", str(SWIFTBAR_APP)], check=False)
    subprocess.run(["open", "-g", SWIFTBAR_ENABLE], check=False)
    subprocess.run(["open", "-g", "swiftbar://refreshallplugins"], check=False)


def relaunch_sh():
    """The launcher's restart. Opening a running SwiftBar pops "SwiftBar is already running", so wait until it quit."""
    return ("pkill -x SwiftBar; for i in $(seq 25); do pgrep -qx SwiftBar || break; sleep 0.2; done; "
            f"pgrep -qx SwiftBar || open -g -a '{SWIFTBAR_APP}'; open -g '{SWIFTBAR_ENABLE}'")


def _swiftbar_running():
    return subprocess.run(["pgrep", "-qx", "SwiftBar"], check=False).returncode == 0


def install_launcher():
    """A tiny app so Spotlight finds "tagteam": it starts SwiftBar (or refreshes it if running)."""
    if LAUNCHER.exists() and not (LAUNCHER / LAUNCHER_MARK).exists():
        print(f"launcher: skipped. {LAUNCHER} exists and isn't tagteam's")
        return
    # Always a clean restart: a running SwiftBar can be stuck with no items, and `open` on a running one pops
    # "SwiftBar is already running", so wait until it has quit. Then re-enable the plugin: SwiftBar keeps a
    # disabled plugin hidden across restarts.
    script = _launcher_script()
    shutil.rmtree(LAUNCHER, ignore_errors=True)
    LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["osacompile", "-o", str(LAUNCHER), "-e", script], check=True, capture_output=True)
    (LAUNCHER / LAUNCHER_MARK).write_text(script)       # what it was built from: a reinstall compares it
    subprocess.run(["mdimport", str(LAUNCHER)], check=False, capture_output=True)   # index it for Spotlight now
    print(f"launcher: wrote {LAUNCHER} (Spotlight: tagteam)")


def uninstall():
    for h in harnesses.ALL.values():
        if h.author:
            h.author.uninstall()
    d = _swiftbar_dir()
    for p in _remove_plugins(d) if d else []:
        print(f"removed {p}")
    if not state.extras_off() and (LAUNCHER / LAUNCHER_MARK).exists():
        shutil.rmtree(LAUNCHER)
        print(f"removed {LAUNCHER}")
