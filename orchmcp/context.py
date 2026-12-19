"""Context packs: what a worker gets besides its task, built here so the requester spends no tokens on it."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
CODEX_SESSIONS = Path.home() / ".codex" / "sessions"

# Harness-injected user turns that are not the user's words.
_NOISE = re.compile(r"^\s*<(system-reminder|command-|local-command|task-notification|user-prompt-submit-hook|bash-)", re.I)
# session ids go into glob patterns; anything else could escape the search tree.
_SESSION_OK = re.compile(r"^[A-Za-z0-9_-]+$")


def _claude_messages(path: Path) -> list[tuple[str, str]]:
    """(role, text) pairs from a Claude Code transcript, in file order. Tool use, tool results,
    thinking and sidechain/meta turns are left out."""
    msgs: list[tuple[str, str]] = []
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return msgs
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if e.get("isSidechain") or e.get("isMeta") or e.get("type") not in ("user", "assistant"):
            continue
        content = (e.get("message") or {}).get("content")
        if isinstance(content, str):
            text = content
        else:
            text = "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
        msgs.append(("User" if e["type"] == "user" else "Assistant", text))
    return msgs


def _codex_messages(path: Path, session_id: str) -> list[tuple[str, str]]:
    """(role, text) pairs from a Codex rollout file, in file order. Only `item_completed` events of
    this thread's UserMessage and AgentMessage items count; `response_item` lines repeat the same
    messages and add system instructions, so they are ignored."""
    msgs: list[tuple[str, str]] = []
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return msgs
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get("type") != "event_msg":
            continue
        payload = e.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "item_completed":
            continue
        if payload.get("thread_id") != session_id:
            continue
        item = payload.get("item")
        if not isinstance(item, dict):
            continue
        itype = str(item.get("type") or "")
        if itype not in ("UserMessage", "AgentMessage"):
            continue
        parts = []
        for b in item.get("content") or []:
            if isinstance(b, dict) and str(b.get("type") or "").lower() == "text" and isinstance(b.get("text"), str):
                parts.append(b["text"])
        msgs.append(("User" if itype == "UserMessage" else "Assistant", "\n".join(parts)))
    return msgs


def conversation_digest(session_id: str | None, limit: int, per_message: int = 1500) -> str:
    """Recent user and assistant text from a Claude Code or Codex transcript, newest last, about `limit` chars.

    Tool calls, tool output and thinking are left out: the worker gets what was said and decided,
    not what was read.
    """
    if not session_id or limit <= 0:
        return ""
    if not _SESSION_OK.match(session_id):
        return ""
    path = next(CLAUDE_PROJECTS.glob(f"*/{session_id}.jsonl"), None)
    if path:
        pairs = _claude_messages(path)
    else:
        path = next(CODEX_SESSIONS.glob(f"*/*/*/rollout-*-{session_id}.jsonl"), None)
        pairs = _codex_messages(path, session_id) if path else []
    msgs: list[str] = []
    for role, text in pairs:
        text = text.strip()
        if not text or _NOISE.match(text):
            continue
        if len(text) > per_message:
            text = text[:per_message] + " […]"
        msgs.append(role + ": " + text)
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
