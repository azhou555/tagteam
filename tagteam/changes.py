"""Detect what a turn changed by diffing working-tree snapshots, not by trusting tool names."""
import fnmatch
import hashlib
import os
import pathlib
import select
import shutil
import signal
import subprocess
import tempfile


MAX_DIFF_BYTES = 1 << 20      # one file's diff; reviewers see at most max_diff_chars of it anyway


def git(repo, *args, env=None, check=True, text=True):
    """Git's output. As text, line endings are normalized and bytes that aren't UTF-8 raise; text=False: its bytes."""
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=text,
                       env={**os.environ, **(env or {})})
    if check and r.returncode != 0:
        err = r.stderr if text else r.stderr.decode(errors="replace")
        raise RuntimeError(f"git {' '.join(args)}: {err.strip()}")
    return r.stdout


def kill_group(proc):
    """SIGKILL a child's process group. It may have just exited: Linux then says ESRCH, macOS EPERM. EPERM alone
    doesn't prove that, so the child itself is killed too (a no-op once it has exited)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        proc.kill()


def capped_diff(repo, *args):
    """`git diff` text cut at MAX_DIFF_BYTES. Git diffs a file as text when its first 8000 bytes hold no NUL
    (a .run installer: a script with a binary payload), so a 1 GB "text" diff must not load whole."""
    # This reads until git exits, not until EOF: a diff driver can leave a process holding either pipe. What git wrote
    # is in the pipes by then, so there is nothing to wait for. Reading stderr too keeps a chatty driver from blocking
    # on a full pipe or filling memory or disk.
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    got, keep = {out_r: b"", err_r: b""}, {out_r: MAX_DIFF_BYTES + 1, err_r: 4000}
    try:
        try:
            p = subprocess.Popen(["git", "-C", str(repo), "diff", *args], stdout=out_w, stderr=err_w,
                                 start_new_session=True)
        finally:
            os.close(out_w)
            os.close(err_w)
        live = [out_r, err_r]
        while live and len(got[out_r]) < keep[out_r]:
            exited = p.poll() is not None                   # asked before reading, so the last read misses nothing
            ready = select.select(live, [], [], 0 if exited else 0.05)[0]
            for fd in ready:
                chunk = os.read(fd, 65536)
                got[fd] += chunk[:keep[fd] - len(got[fd])]
                if not chunk or exited and len(got[fd]) >= keep[fd]:
                    live.remove(fd)
            if exited:
                live = [fd for fd in live if fd in ready]
        if len(got[out_r]) >= keep[out_r]:
            kill_group(p)
        p.wait()
    finally:
        os.close(out_r)
        os.close(err_r)
    out, why = got[out_r], got[err_r].decode(errors="replace").strip()
    cut = len(out) > MAX_DIFF_BYTES
    if p.returncode != 0 and not cut:
        raise RuntimeError(f"git diff {' '.join(args)}: {why}")
    text = out[:MAX_DIFF_BYTES].decode(errors="replace")
    return text + f"\n... [diff cut at {MAX_DIFF_BYTES} bytes]" if cut else text


NO_REPO = ("not a git repository (or any", "must be run in a work tree", "cannot change to")


def repo_root(cwd, strict=True):
    """The work tree `cwd` is in, or None when it is in none. A git that can't say (an unaccepted Xcode license, a
    broken config, a bad GIT_DIR, a repo owned by someone else) raises: read as "no repo", it would skip the review
    in silence. With strict=False that is None too."""
    r = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                       env={**os.environ, "LC_ALL": "C"})                 # NO_REPO is git's English
    if r.returncode == 0:
        return r.stdout.strip()
    if strict and not any(why in r.stderr for why in NO_REPO):
        raise RuntimeError(f"git rev-parse --show-toplevel: {r.stderr.strip()}")
    return None


def in_repo(path, repo):
    """True if `path` is `repo` or inside it. Symlinks resolve on both sides: git reports the real
    top-level while agents report paths through whatever cwd they were started in."""
    if not repo:
        return False
    p, r = os.path.realpath(path), os.path.realpath(repo)
    return p == r or p.startswith(r + os.sep)


def snapshot(repo):
    """Tree id of the full working state (tracked + untracked, minus ignored), user index untouched.

    Seeding the temp index from the real one means only dirty files get re-hashed.
    """
    with tempfile.TemporaryDirectory() as d:
        idx = os.path.join(d, "index")
        real = git(repo, "rev-parse", "--git-path", "index").strip()
        real = real if os.path.isabs(real) else os.path.join(repo, real)
        if os.path.exists(real):
            shutil.copy2(real, idx)             # keep its mtime: git re-hashes entries as new as the index ("racy git")
        env = {"GIT_INDEX_FILE": idx}
        # untracked nested repos list as "dir/"; `add -A` would make them gitlinks, or abort on one with no commit
        nested = [f":(exclude,literal){p}" for p in git(repo, "ls-files", "-o", "--exclude-standard", "-z").split("\0")
                  if p.endswith("/")]
        git(repo, "-c", "core.safecrlf=false", "add", "-A", "--", *nested, env=env)  # a safecrlf abort would skip the review
        return git(repo, "write-tree", env=env).strip()


def blob_ids(repo, paths):
    """{path: blob id, or None if missing}, as `git hash-object` gives it: the repo's filters apply. A symlink is
    hashed as git stores it, its target string, not the file it points to. In a repo the blobs are written, so a
    later diff can show what a file held before a tool call."""
    links = {p: _link_blob(p) for p in paths if os.path.islink(p)}
    present = [p for p in paths if p not in links and os.path.isfile(p)]
    ids = git(repo or "/", "-c", "core.safecrlf=false", "hash-object", *(["-w"] if repo else []),   # -w applies safecrlf
              "--", *present).split() if present else []
    return {**dict.fromkeys(paths), **dict(zip(present, ids)), **links}


def blob_diff(repo, rel, a, b):
    """(lines changed, diff text) between two blob ids (None = absent), labelled as `rel`; lines None = binary."""
    empty = git(repo, "hash-object", "-w", "/dev/null").strip()
    a, b = a or empty, b or empty
    stat = git(repo, "diff", "--numstat", a, b)
    if not stat.strip():                             # e.g. an empty file created: absent and empty share one blob
        return 0, ""
    added, deleted = stat.split("\t")[:2]
    text = capped_diff(repo, a, b).replace(f"a/{a}", f"a/{rel}").replace(f"b/{b}", f"b/{rel}")
    return (None if added == "-" else int(added) + int(deleted)), text


def _link_blob(path):
    target = os.fsencode(os.readlink(path))
    return hashlib.sha1(b"blob %d\0" % len(target) + target).hexdigest()


def tree_deltas(repo, base, head):
    """{repo-relative path: [base blob, head blob]} for paths that differ; None = absent on that side."""
    fields = git(repo, "diff-tree", "-r", "-z", "--no-renames", base, head).split("\0")
    none = lambda sha: None if set(sha) == {"0"} else sha
    return {rel: [none(meta.split()[2]), none(meta.split()[3])] for meta, rel in zip(fields[::2], fields[1::2]) if rel}


def ignored(rel, patterns):
    return any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(os.path.basename(rel), p) for p in patterns)


def diff_trees(repo, base, head, ignore):
    """[{path, status, lines_changed, diff}] between two tree ids."""
    lines = {}
    for rec in git(repo, "diff", "--numstat", "-z", "--no-renames", base, head).split("\0"):
        if rec:
            a, d, rel = rec.split("\t", 2)
            lines[rel] = None if a == "-" else int(a) + int(d)      # None = binary
    status = {}
    fields = git(repo, "diff", "--name-status", "-z", "--no-renames", base, head).split("\0")
    for code, rel in zip(fields[::2], fields[1::2]):
        status[rel] = {"A": "added", "D": "deleted"}.get(code, "modified")
    return [{"path": rel, "status": status.get(rel, "modified"), "lines_changed": n,
             "diff": capped_diff(repo, "--no-renames", base, head, "--", rel)}
            for rel, n in lines.items() if n is not None and not ignored(rel, ignore)]


def file_digest(p):
    try:
        return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()
    except OSError:
        return None


def outside_changes(paths, digests, ignore):
    """Changes to files outside any repo (plans in ~/.claude/plans, non-git dirs).

    `digests` maps path -> digest at turn start (None if absent then).
    """
    out = []
    for p in paths:
        now = file_digest(p)
        if now == digests.get(p, "unseen") or ignored(p, ignore):
            continue
        try:
            text = pathlib.Path(p).read_text(errors="replace")
        except OSError:
            text = ""
        out.append({"path": p, "status": "deleted" if now is None else "modified",
                    "lines_changed": text.count("\n") + 1 if text else 0,
                    "diff": f"(full content of {p})\n{text}"})
    return out


def refs(repo):
    """{refname: sha} for every ref, plus HEAD when detached."""
    out = {}
    for line in git(repo, "for-each-ref", "--format=%(refname) %(objectname)").splitlines():
        name, sha = line.rsplit(" ", 1)
        out[name] = sha
    if git(repo, "symbolic-ref", "-q", "HEAD", check=False) == "":
        head = git(repo, "rev-parse", "-q", "--verify", "HEAD", check=False).strip()
        if head:
            out["HEAD"] = head
    return out


def _log(repo, *rev_args, limit=10):
    return git(repo, "log", "--oneline", "--no-decorate", f"-{limit}", *rev_args, check=False).strip().splitlines()


def ref_activity(repo, old, new):
    """Readable lines describing ref moves between two `refs()` maps: commits, rewrites, pushes, deletions."""
    lines = []
    for name in sorted(set(old) | set(new)):
        a, b = old.get(name), new.get(name)
        if a == b:
            continue
        if a is None:
            lines.append(f"created {name} at {b[:7]}")
        elif b is None:
            lines.append(f"deleted {name} (was {a[:7]})")
        elif subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", a, b],
                            capture_output=True).returncode == 0:
            commits = _log(repo, f"{a}..{b}")
            n = git(repo, "rev-list", "--count", f"{a}..{b}").strip()
            lines.append(f"{name}: {a[:7]} -> {b[:7]}, {n} new commit(s)"
                         + "".join(f"\n    {c}" for c in commits))
        else:
            commits = _log(repo, b, "--not", a)
            lines.append(f"{name}: REWRITTEN {a[:7]} -> {b[:7]} (not a fast-forward; old history replaced)"
                         + "".join(f"\n    {c}" for c in commits))
    return lines
