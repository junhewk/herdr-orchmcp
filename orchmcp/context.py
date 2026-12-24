"""Context packs: what a worker gets besides its task, built here so the requester spends no tokens on it."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
CODEX_SESSIONS = Path.home() / ".codex" / "sessions"
AGY_BRAIN = Path.home() / ".gemini" / "antigravity-cli" / "brain"

# Harness-injected user turns that are not the user's words.
_NOISE = re.compile(r"^\s*<(system-reminder|command-|local-command|task-notification|user-prompt-submit-hook|bash-)", re.I)
# session ids go into glob patterns; anything else could escape the search tree.
_SESSION_OK = re.compile(r"^[A-Za-z0-9_-]+$")


def _rows(path: Path):
    """JSON objects from a .jsonl transcript, in order, skipping broken lines and non-objects."""
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            yield e


def _claude_messages(path: Path) -> list[tuple[str, str]]:
    """(role, text) pairs from a Claude Code transcript, in file order. Tool use, tool results,
    thinking and sidechain/meta turns are left out."""
    msgs: list[tuple[str, str]] = []
    for e in _rows(path):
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
    for e in _rows(path):
        if e.get("type") != "event_msg":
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


def agy_request(text: str) -> str:
    """What was typed, from a USER_INPUT row of an agy transcript: agy adds the time and changed settings after it."""
    m = re.match(r"\s*<USER_REQUEST>\n?(.*)\n?</USER_REQUEST>", text or "", re.S)  # greedy: the request may name the tag itself
    return (m.group(1) if m else text or "").strip()


def _agy_messages(path: Path) -> list[tuple[str, str]]:
    """(role, text) pairs from an agy transcript, in file order. Only explicit user input and planner
    responses count; tool results, thinking and system/error rows are left out."""
    msgs: list[tuple[str, str]] = []
    for e in _rows(path):
        if e.get("type") == "USER_INPUT" and e.get("source") == "USER_EXPLICIT":
            if isinstance(e.get("content"), str):
                msgs.append(("User", agy_request(e["content"])))
        elif e.get("type") == "PLANNER_RESPONSE" and isinstance(e.get("content"), str) and e["content"]:
            msgs.append(("Assistant", e["content"]))
    return msgs


def agy_workspace_cwd(session_id: str | None) -> str | None:
    """Look for a workspace directory in an agy transcript when the server shares a process across workspaces."""
    if not isinstance(session_id, str) or not _SESSION_OK.fullmatch(session_id):
        return None
    path = AGY_BRAIN / session_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    tool_cwd = None
    try:
        for row in _rows(path):
            metadata = [row.get("metadata"), row.get("additional_metadata")]
            content = row.get("content")
            if row.get("type") == "USER_INPUT" and isinstance(content, str):
                tail = content.rpartition("</USER_REQUEST>")[2]
                if m := re.search(r"<ADDITIONAL_METADATA>(.*?)</ADDITIONAL_METADATA>", tail, re.S):
                    metadata.extend((line.partition(": ")[2] or line).strip().strip("`\"'") for line in m[1].splitlines())
            if cwd := _agy_directory(metadata):
                return cwd
            if tool_cwd is None:
                tool_cwd = _agy_directory(row.get("tool_calls"))
    except (OSError, ValueError, RecursionError):
        pass
    return tool_cwd


def _agy_directory(value) -> str | None:
    if isinstance(value, str):
        return value if os.path.isabs(value) and os.path.isdir(value) else None
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        for child in value:
            if cwd := _agy_directory(child):
                return cwd
    return None


def conversation_digest(session_id: str | None, limit: int) -> str:
    """Recent user and assistant text from a Claude Code, Codex or agy transcript, newest last, going back about `limit` chars.

    Messages are whole; older ones that don't fit are left out, which the digest says.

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
    elif (path := next(CODEX_SESSIONS.glob(f"*/*/*/rollout-*-{session_id}.jsonl"), None)):
        pairs = _codex_messages(path, session_id)
    else:
        agy = AGY_BRAIN / session_id / ".system_generated" / "logs" / "transcript_full.jsonl"
        pairs = _agy_messages(agy) if agy.is_file() else []
    msgs: list[str] = []
    for role, text in pairs:
        text = text.strip()
        if not text or _NOISE.match(text):
            continue
        msgs.append(role + ": " + text)
    out: list[str] = []
    used = 0
    for m in reversed(msgs):
        if used + len(m) > limit and out:
            break
        out.append(m)
        used += len(m) + 2
    if len(out) < len(msgs):
        out.append(f"[{len(msgs) - len(out)} earlier messages left out]")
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


def diff(cwd: str, ref: str, limit: int = 0) -> str:
    try:
        text = git(cwd, "diff", ref)
        untracked = git(cwd, "ls-files", "--others", "--exclude-standard").split()
    except (RuntimeError, OSError) as e:
        return f"(git diff unavailable: {e})"
    if 0 < limit < len(text):
        text = text[:limit] + f"\n[… diff cut at {limit} chars; run `git diff {ref}` for the rest]"
        try:
            stat = git(cwd, "diff", "--stat", ref).strip()
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            stat = ""
        if stat:
            text = f"{stat}\n\n{text}"
    if untracked:
        text += "\nUntracked files: " + ", ".join(untracked)
    return text.strip() or "(no changes)"


def describe_files(cwd: str, files: list[str]) -> list[str]:
    out = []
    for f in files:
        p = Path(cwd) / os.path.expanduser(f)
        if (m := re.fullmatch(r"(.+):\d+(?:-\d+)?", f)) and not p.exists():
            base = Path(cwd) / os.path.expanduser(m[1])
            if base.is_file():
                p = base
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
    # In the repository's main folder even if `cwd` is a worktree itself: removing that one must not take this one along.
    home = git(root, "worktree", "list", "--porcelain").splitlines()[0][len("worktree "):]
    path = Path(home) / ".orchmcp" / "worktrees" / f"{tag}-{job_id}"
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
