"""Registry of supported agent CLIs. Each harness bundles how to be an author (hooks) and a reviewer (headless run)."""
import dataclasses
import shutil
from typing import Callable

from . import agy, claude, codex, copilot, opencode
from .base import TAG, Author, Reviewer

MAIN = ("claude", "codex")                  # set up and shown by default; the others are optional


@dataclasses.dataclass(frozen=True)
class Harness:
    name: str
    detect: Callable
    author: Author | None
    reviewer: Reviewer | None
    hooks_path: Callable                    # () -> where this agent's tagteam hooks live
    logged_in: Callable                     # () -> True / False / None (can't tell cheaply and offline)
    hook_trust: Callable | None = None      # (events=None) -> "unapproved" | "stale" | "trusted" | None


def _on_path(cli):
    return lambda: shutil.which(cli) is not None


ALL = {name: Harness(name, _on_path(name), mod.AUTHOR, mod.REVIEWER, lambda m=mod: m.PATH, mod.logged_in,
                     getattr(mod, "hook_trust", None))
       for name, mod in (("claude", claude), ("codex", codex), ("copilot", copilot), ("agy", agy),
                         ("opencode", opencode))}


def get(name):
    if name not in ALL:
        raise ValueError(f"unknown agent {name}")
    return ALL[name]


def has_hooks(name):
    try:
        return TAG in ALL[name].hooks_path().read_text(errors="ignore")
    except OSError:
        return False


def in_use(cfg):
    """The agents to show: the main ones, and each optional one that has tagteam's hooks or is a reviewer."""
    revs = cfg["reviewers"]
    use = revs.get("use")
    if use is None:                             # an old config's reviewers, until a list is saved
        use = [n for n in ALL if revs.get(n, {}).get("enabled") is True]
    return [n for n in ALL if n in MAIN or n in use or has_hooks(n)]


def detected():
    return [name for name, h in ALL.items() if h.detect()]
