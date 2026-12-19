"""Context packs: what a worker gets besides its task, built here so the requester spends no tokens on it."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"

# Harness-injected user turns that are not the user's words.
_NOISE = re.compile(r"^\s*<(system-reminder|command-|local-command|task-notification|user-prompt-submit-hook|bash-)", re.I)


def conversation_digest(session_id: str | None, limit: int, per_message: int = 1500) -> str:
    """Recent user and assistant text from a Claude Code transcript, newest last, about `limit` chars.

    Tool calls, tool output and thinking are left out: the worker gets what was said and decided,
    not what was read.
    """
    if not session_id or limit <= 0:
        return ""
    path = next(CLAUDE_PROJECTS.glob(f"*/{session_id}.jsonl"), None)
    if not path:
        return ""
    msgs: list[str] = []
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("isSidechain") or e.get("isMeta") or e.get("type") not in ("user", "assistant"):
            continue
        content = (e.get("message") or {}).get("content")
        if isinstance(content, str):
            text = content
        else:
            text = "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
        text = text.strip()
        if not text or _NOISE.match(text):
            continue
        if len(text) > per_message:
            text = text[:per_message] + " […]"
        msgs.append(("User: " if e["type"] == "user" else "Assistant: ") + text)
    out: list[str] = []
    used = 0
    for m in reversed(msgs):
        if used + len(m) > limit and out:
            break
        out.append(m)
        used += len(m) + 2
    return "\n\n".join(reversed(out))


def git(cwd: str, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=60)
    if check and p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or f"git {' '.join(args)} failed")
    return p.stdout


def git_root(cwd: str) -> str | None:
    try:
        return git(cwd, "rev-parse", "--show-toplevel").strip() or None
    except (RuntimeError, OSError):
        return None


def diff(cwd: str, ref: str, limit: int) -> str:
    try:
        text = git(cwd, "diff", ref)
        untracked = git(cwd, "ls-files", "--others", "--exclude-standard").split()
    except (RuntimeError, OSError) as e:
        return f"(git diff unavailable: {e})"
    if len(text) > limit:
        text = text[:limit] + f"\n[… diff cut at {limit} chars; run `git diff {ref}` for the rest]"
    if untracked:
        text += "\nUntracked files: " + ", ".join(untracked[:50])
    return text.strip() or "(no changes)"


def describe_files(cwd: str, files: list[str]) -> list[str]:
    out = []
    for f in files:
        p = Path(f) if os.path.isabs(f) else Path(cwd) / f
        if p.is_file():
            try:
                with p.open(errors="replace") as fh:
                    n = sum(1 for _ in fh)
                out.append(f"- {f} ({n} lines)")
            except OSError:
                out.append(f"- {f}")
        elif p.is_dir():
            out.append(f"- {f}/ (directory)")
        else:
            out.append(f"- {f} (not found)")
    return out


def make_worktree(cwd: str, job_id: str, tag: str) -> tuple[str, str]:
    """A git worktree for one job at <repo>/.orchmcp/worktrees/<tag>-<job>, on branch orchmcp/<tag>/<job>."""
    root = git_root(cwd)
    if not root:
        raise RuntimeError(f"isolate needs a git repository; {cwd} is not in one")
    path = Path(root) / ".orchmcp" / "worktrees" / f"{tag}-{job_id}"
    branch = f"orchmcp/{tag}/{job_id}"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        exclude_from_git(root)
        try:
            git(root, "worktree", "add", "-b", branch, str(path), "HEAD")
        except RuntimeError:
            git(root, "worktree", "add", str(path), branch)
    return str(path), branch


def exclude_from_git(root: str) -> None:
    try:
        common = git(root, "rev-parse", "--git-common-dir").strip()
    except RuntimeError:
        return
    info = (Path(root) / common if not os.path.isabs(common) else Path(common)) / "info"
    info.mkdir(parents=True, exist_ok=True)
    exclude = info / "exclude"
    lines = exclude.read_text().splitlines() if exclude.exists() else []
    if ".orchmcp/" not in lines:
        with exclude.open("a") as f:
            f.write(("\n" if lines and lines[-1] else "") + ".orchmcp/\n")
