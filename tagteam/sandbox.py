"""Run each reviewer in its own disposable checkout of the turn's snapshot, and detect writes that escape it."""
import concurrent.futures as cf
import contextlib
import json
import hashlib
import os
import shutil
import tempfile
import time
import typing

from . import changes, state

PREFIX = "tagteam-review-"
MARK = "tagteam-owned"      # in a worktree's admin dir: tagteam made it, so cleanup may delete it
# Copilot runs a trusted repo's own hooks (.claude/settings.json, .github/hooks) and MCP servers, even in -p and in a
# worktree of it.
COPILOT_SETTINGS = ".github/copilot/settings.local.json"
COPILOT_MCP = (".mcp.json", ".github/mcp.json")
_GIT_ENV = {"GIT_AUTHOR_NAME": "tagteam", "GIT_COMMITTER_NAME": "tagteam",
            "GIT_AUTHOR_EMAIL": "tagteam@localhost", "GIT_COMMITTER_EMAIL": "tagteam@localhost",
            "GIT_AUTHOR_DATE": "@0 +0000", "GIT_COMMITTER_DATE": "@0 +0000"}


def stale_s(cfg):
    """Idle time after which a tagteam-review-* worktree is a leftover: well past any live review's deadline."""
    return max(7200, 2 * cfg["review"]["deadline_s"])


def _remove(repo, path):
    try:
        changes.git(repo, "worktree", "remove", "-f", "-f", path)
    except (RuntimeError, OSError) as e:
        state.log("sandbox worktree not removed cleanly", path=path, error=repr(e))
    shutil.rmtree(path, ignore_errors=True)


def _mark(path):
    """Record in the worktree's own admin dir (.git/worktrees/<id>) that tagteam made it."""
    admin = changes.git(path, "rev-parse", "--absolute-git-dir").strip()
    with open(os.path.join(admin, MARK), "w"):
        pass


def _read(p):
    with open(p) as f:
        return f.read().strip()


def _marked(repo):
    """[(checkout path, admin dir)] for each linked worktree tagteam marked. The admin dirs are listed directly: the
    main checkout has none, and a name or a location proves nothing (a user's checkout can be tagteam-review-*)."""
    root = os.path.join(repo, changes.git(repo, "rev-parse", "--git-common-dir").strip(), "worktrees")
    out = []
    for name in os.listdir(root) if os.path.isdir(root) else []:
        admin = os.path.join(root, name)
        try:
            if os.path.exists(os.path.join(admin, MARK)):
                dotgit = os.path.join(admin, _read(os.path.join(admin, "gitdir")))   # relative with useRelativePaths
                out.append((os.path.dirname(os.path.normpath(dotgit)), admin))
        except OSError:
            continue
    return out


def _is_registration(path, admin):
    """Whether `path` is still exactly that linked worktree: a real dir (not a symlink to somewhere else) whose
    `.git` is a file pointing back at `admin`. A main checkout's `.git` is a dir, so it never passes."""
    dotgit = os.path.join(path, ".git")
    if os.path.islink(path) or os.path.islink(dotgit) or not os.path.isfile(dotgit):
        return False
    try:
        pointer = _read(dotgit)
    except OSError:
        return False
    return pointer.startswith("gitdir: ") and \
        os.path.realpath(os.path.join(path, pointer[8:])) == os.path.realpath(admin)        # relative to the checkout


def _clear_stale(repo, stale_s):
    """Drop this tool's own leftovers (a killed review): marked worktrees whose checkout is gone, or idle past
    `stale_s`, which must exceed any live review's deadline. Deletes nothing git itself won't remove."""
    for path, admin in _marked(repo):
        if not os.path.lexists(path):
            shutil.rmtree(admin, ignore_errors=True)        # what `git worktree prune` does for this one entry
            continue
        if not _is_registration(path, admin):
            state.log("sandbox leftover kept: its path is no longer that worktree", path=path, admin=admin)
            continue
        try:
            if time.time() - os.path.getmtime(path) <= stale_s:
                continue
            changes.git(repo, "worktree", "remove", "-f", "-f", path)
        except (RuntimeError, OSError) as e:
            state.log("sandbox leftover kept: git would not remove it", path=path, error=repr(e))


def _worktree(repo, commit):
    """Register an empty worktree. Run these one at a time: `worktree add` reads every sibling's admin files,
    and a concurrent add can catch one half-written ("failed to read .git/worktrees/<name>/commondir")."""
    path = os.path.realpath(tempfile.mkdtemp(prefix=PREFIX))
    if changes.in_repo(path, repo):
        shutil.rmtree(path, ignore_errors=True)
        raise OSError(f"temp dir {path} is inside the repo")
    try:
        changes.git(repo, "-c", "core.hooksPath=/dev/null", "worktree", "add", "--no-checkout", "--detach", path, commit)
    except (RuntimeError, OSError):
        shutil.rmtree(path, ignore_errors=True)
        raise
    try:
        _mark(path)
    except (RuntimeError, OSError):          # unmarked, cleanup would never take it: drop the registration now
        _remove(repo, path)
        raise
    return path


def _json_dict(p):
    try:
        with open(p) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _no_repo_code(path):
    """Turn off what Copilot would start from the reviewed repo: all hooks (its own settings.json can't undo it)
    and the repo's MCP servers, which Copilot reads from .mcp.json or else .github/mcp.json."""
    p = os.path.join(path, COPILOT_SETTINGS)
    if not os.path.realpath(p).startswith(path + os.sep):       # a symlink in the repo would write outside
        state.log("copilot hooks and MCP left on in sandbox: settings path leaves it", path=path)
        return
    cur = _json_dict(p)
    servers = [n for f in COPILOT_MCP for n in _json_dict(os.path.join(path, f)).get("mcpServers") or {}]
    off = cur.get("disabledMcpServers") if isinstance(cur.get("disabledMcpServers"), list) else []
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump({**cur, "disableAllHooks": True, "disabledMcpServers": list(dict.fromkeys(off + servers))}, f)


def _populate(path):
    """Check out the files; touches only this worktree's index and tree, so these run in parallel."""
    changes.git(path, "-c", "core.hooksPath=/dev/null", "reset", "-q", "--hard", env={"GIT_LFS_SKIP_SMUDGE": "1"})
    _no_repo_code(path)


@contextlib.contextmanager
def checkouts(repo, tree, names, cwd=None, stale_s=7200):
    """Yield {name: path}: one throwaway worktree of `tree` per name, all removed on exit whatever happens.
    Without a repo, or if worktrees can't be made, every name gets `cwd` (flags plus `Watch` only)."""
    cwd = cwd or os.getcwd()
    made, lock = [], None
    try:
        if repo and tree:
            try:
                lock = _registry_lock(repo)
                with state.locked(lock):
                    _clear_stale(repo, stale_s)
                    commit = changes.git(repo, "commit-tree", tree, "-m", "tagteam-review", env=_GIT_ENV).strip()
                    for _ in names:
                        made.append(_worktree(repo, commit))
                with cf.ThreadPoolExecutor(max_workers=max(1, len(names))) as ex:
                    list(ex.map(_populate, made))
            except (RuntimeError, OSError) as e:
                state.log("sandbox unavailable, reviewing in place", repo=repo, error=repr(e))
                _remove_all(repo, lock, made)
                made = []
        yield dict(zip(names, made)) if made else {n: cwd for n in names}
    finally:
        _remove_all(repo, lock, made)


def _registry_lock(repo):
    """Lock name for `repo`'s .git/worktrees. Other tagteam processes (another session, a background review) add
    and remove worktrees of the same repo, and git doesn't make that safe: see `_worktree`."""
    return "worktrees-" + hashlib.sha256(os.path.realpath(_common_dir(repo)).encode()).hexdigest()[:16]


def _remove_all(repo, lock, paths):
    if paths:
        with state.locked(lock):
            for p in paths:
                _remove(repo, p)


@contextlib.contextmanager
def checkout(repo, tree, cwd=None, stale_s=7200):
    with checkouts(repo, tree, ["_"], cwd, stale_s) as m:
        yield m["_"]


def overlay(repo, files, base="HEAD"):
    """Tree id of `base` plus `files` ({path: text}), built in a scratch index: the repo's working tree, index and
    refs are untouched; only new objects land in its store."""
    with tempfile.TemporaryDirectory() as d:
        env = {"GIT_INDEX_FILE": os.path.join(d, "index")}
        changes.git(repo, "read-tree", base, env=env)
        for i, (rel, text) in enumerate(files.items()):
            src = os.path.join(d, f"f{i}")
            with open(src, "w") as f:
                f.write(text)
            sha = changes.git(repo, "hash-object", "-w", "--no-filters", src).strip()
            changes.git(repo, "update-index", "--add", "--cacheinfo", f"100644,{sha},{rel}", env=env)
        return changes.git(repo, "write-tree", env=env).strip()


def _common_dir(repo):
    common = changes.git(repo, "rev-parse", "--git-common-dir").strip()
    return common if os.path.isabs(common) else os.path.join(repo, common)


UNCHECKABLE = (RuntimeError, OSError, UnicodeDecodeError)    # git failed, or printed what isn't UTF-8


class Shared(typing.NamedTuple):
    """The shared git dir as one scan saw it: what a sandboxed `git config` or hook install changes."""
    config: list | None         # git's own entries, in order, that could run code or redirect git; None: not parsed
    tracking: list              # branch.* entries: VS Code and `git push -u` write them mid-review, nothing runs them
    digest: str | None          # of the config file's bytes, "" with no such file; None: unreadable
    hooks: dict                 # {path: digest, None where a symlink dangles}
    unread: list                # hook paths that couldn't be read


def _shared(repo):
    common = _common_dir(repo)
    path, hooks_dir = os.path.join(common, "config"), os.path.join(common, "hooks")
    exists = True
    try:                                             # git fails on a missing file; it is just an empty config
        try:
            os.lstat(path)                           # not lexists(): it calls a failed lookup a missing file
        except FileNotFoundError:
            exists = False
        listed = changes.git(common, "config", "--file", path, "--null", "--list", text=False) if exists else b""
        entries = [e for e in listed.split(b"\0") if e]                              # each is key, line break, value
        tracking = [e for e in entries if e.startswith(b"branch.")]
        config = [e for e in entries if not e.startswith(b"branch.")]
    except UNCHECKABLE:
        config, tracking = None, []
    hooks, unread = {}, []

    def missed(e):
        if not isinstance(e, FileNotFoundError):     # no hooks dir: nothing to read
            unread.append(e.filename or hooks_dir)
    for root, _, files in os.walk(hooks_dir, onerror=missed):
        for p in (os.path.join(root, f) for f in files):
            try:
                with open(p, "rb") as f:
                    hooks[p] = hashlib.sha256(f.read()).hexdigest()
            except FileNotFoundError:                # a dangling symlink runs nothing
                hooks[p] = None
            except OSError:
                unread.append(p)
    if unread:
        state.log("git hooks not fully read", repo=repo, unread=unread[:5])
    return Shared(config, tracking, changes.file_digest(path) if exists else "", hooks, unread)


def _shared_delta(old, new):
    """(changed config entries and hooks, changed branch tracking, whether both scans could tell). A hook either scan
    couldn't read is left out: a difference there proves nothing. Config git couldn't parse is judged by its bytes."""
    unread = {*old.unread, *new.unread}
    hooks = _delta(*({k: v for k, v in m.items() if not any(k == u or k.startswith(u + os.sep) for u in unread)}
                     for m in (old.hooks, new.hooks)))
    appeared = (old.digest == "") != (new.digest == "")      # even an empty file: only a write makes or removes it
    if old.config is not None and new.config is not None and (old.config != new.config or not appeared):
        return _entry_delta(old.config, new.config) + hooks, _entry_delta(old.tracking, new.tracking), not unread
    known = old.digest is not None and new.digest is not None
    return ["(git config changed)"] * (known and old.digest != new.digest) + hooks, [], known and not unread


def _entry_delta(old, new):
    """Compared exactly, then written as `key=value` for people. Git uses the last of several values, so order counts."""
    shown = lambda sign, entries: sorted(
        sign + e.decode(errors="backslashreplace").replace("\n", "=", 1) for e in entries)
    return shown("+", set(new) - set(old)) + shown("-", set(old) - set(new)) or (
        ["(git config entries reordered)"] if old != new else [])


def _delta(old, new):
    return sorted(f"+{k}" if k in new else f"-{k}" for k in set(old) ^ set(new)) + sorted(
        k for k in set(old) & set(new) if old[k] != new[k])


def _refs(repo):
    return {k: v for k, v in changes.refs(repo).items() if not k.startswith("refs/remotes/")}


def written(path, tree):
    """The paths in which a sandbox no longer matches `tree` (tagteam's own Copilot settings aside); raises if
    git can't tell."""
    now = changes.snapshot(path)
    if now == tree:
        return []
    wrote = changes.git(path, "diff", "--name-only", tree, now).split()
    return [p for p in wrote if p != COPILOT_SETTINGS] if wrote else ["(tree changed)"]


def dirty(path, tree):
    """`written`, but empty (and logged) if git can't tell."""
    try:
        return written(path, tree)
    except (RuntimeError, OSError) as e:
        state.log("sandbox not re-checked", path=path, error=repr(e))
        return []


class Watch:
    """What the review must not change. `after()` reports, in three classes of increasing doubt:
    git: shared config entries (`+key=value` / `-key=value`) and hook paths that changed (a security signal),
    outside: touched outside-repo files that changed, repo: {tree: [paths], refs: [names], config: [branch.*
    entries]} for the real working tree, non-remote refs and branch tracking (maybe the user's own doing).
    `unchecked` is True once a check failed or couldn't read everything: an empty report then proves nothing."""

    def __init__(self, repo, tree, outside_paths=()):
        self.repo, self.tree = repo, tree
        self.outside = {p: changes.file_digest(p) for p in outside_paths}
        self.git = self.refs = None
        self.unchecked = False
        if repo:
            with self._check("git config and hooks not watched"):
                self.git = _shared(repo)
            with self._check("git refs not watched"):
                self.refs = _refs(repo)

    @contextlib.contextmanager
    def _check(self, failed):
        """One check that may fail without costing the others."""
        try:
            yield
        except UNCHECKABLE as e:
            self.unchecked = True
            state.log(failed, repo=self.repo, error=repr(e))

    def after(self):
        repo = {"tree": [], "refs": [], "config": []}
        out = {"git": [], "outside": [p for p, d in self.outside.items() if changes.file_digest(p) != d], "repo": repo}
        if not self.repo:
            return out
        if self.git is not None:
            with self._check("git config and hooks not re-checked"):
                out["git"], repo["config"], complete = _shared_delta(self.git, _shared(self.repo))
                self.unchecked |= not complete
        if self.refs is not None:
            with self._check("git refs not re-checked"):
                refs = _refs(self.repo)
                repo["refs"] = sorted(k for k in set(refs) | set(self.refs) if refs.get(k) != self.refs.get(k))
        if self.tree:
            with self._check("working tree not re-checked"):
                head = changes.snapshot(self.repo)
                if head != self.tree:
                    repo["tree"] = ["(tree changed)"]        # stands if git fails to list the paths, or lists none
                    repo["tree"] = (changes.git(self.repo, "diff", "--name-only", self.tree, head).split()
                                    or repo["tree"])
        return out
