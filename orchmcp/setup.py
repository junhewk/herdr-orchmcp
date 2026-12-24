"""`orchmcp setup`: what `herdr plugin install` runs after it has fetched this repo.

Puts a link to the launcher in ~/.local/bin and registers the MCP server, through that link, with
the agents that are installed. Herdr puts every update in a new directory, so nothing may point at
the checkout itself. Safe to run again: it only adds what is missing, and moves the link.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import decimal
from pathlib import Path

from . import workers
from .compat import tomllib
from .config import CONFIG_PATH, MAX_WAIT_S, load_config
from .herdr import Herdr
from .machines import known

LAUNCHER = Path(__file__).resolve().parents[1] / "bin" / "orchmcp"

# Codex hides the environment from MCP servers and limits each call, so both are spelled out:
# how to reach herdr, where to open panes, which pane to wake, SSH keys for other
# machines, and that `wait` may take 25 minutes.
CODEX_VARS = ["HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_SOCKET_PATH", "SSH_AUTH_SOCK"]
OLD_CODEX_VARS = CODEX_VARS[:3]  # what we wrote before other machines came in
CALL_TIMEOUT_S = 1860  # more than MAX_WAIT_S; agy and Codex both stop calls at their own limit
AGY_SKILL_MARKER = "<!-- orchmcp-managed -->"
AGY_SKILL = f"""\
---
name: orchmcp
description: Activate whenever handing a job or a review to another agent via orchmcp MCP tools with coding agents (codex, claude, agy, pi, opencode, dsh, hermes) or remote herdr machines.
---
{AGY_SKILL_MARKER}

```text
delegate(task, agent?, role?, model?, effort?, files?, after?, cwd?, isolate?, diff?, share_conversation?, wait?, auto_close?, reuse?, machine?)
wait(handles?, all?, timeout_s?, close?)
reply(handle, text?, answers?)
answer_prompt(handle, choice)
status()
result(handle, part?)
cancel(handle)
close(handles?)
```
- Do the work yourself. Delegate when the user asks, for a review by another model once a feature is finished, or a small, clear job for a local model.
- `delegate` waits, returns the report and closes the pane. Fix what a review finds yourself; no second review unless the fix is large.
- Only for independent jobs side by side: `wait=False` for each, then follow the `next:` line.
- Set `close=True` on `wait` to collect and close.
- Use `reuse=True` for sequential tasks.
- Default to `share_conversation=False`.
- Call `answer_prompt` only after the user explicitly confirms the choice for that exact prompt.
"""


def main() -> int:
    link = Path.home() / ".local" / "bin" / "orchmcp"
    try:
        say(put_link(link))
    except OSError as e:
        say(f"could not create {link}: {e}")
        return 1
    say(register_claude(link))
    say(register_codex(link))
    say(register_agy(link))
    if not shutil.which("herdr"):
        say("herdr is not on your PATH; workers get their panes from it")
    cfg = load_config()
    found, default = workers.available(cfg), cfg["worker"]["agent"]
    say(f"agents it can use as workers: {', '.join(found) or 'none found'}" + (f"; default: {default}" if default else ""))
    if default and default not in found:
        say(f'{default} is not on your PATH; it is your default in {CONFIG_PATH}')
    others = known(cfg, Herdr())
    if others:
        say(f"other machines it can use: {', '.join(others)}; check them with: {link} machines")
    if str(link.parent) not in os.environ.get("PATH", "").split(os.pathsep):
        say(f"{link.parent} is not on your PATH; that is fine for the agents, but type {link} to run orchmcp yourself")
    say("done. Start agy, Claude Code or Codex in a herdr pane to use it")
    return 0


def say(text: str) -> None:
    print(f"orchmcp: {text}", flush=True)


def put_link(link: Path) -> str:
    if link.is_symlink():
        old = os.readlink(link)
        if link.resolve() == LAUNCHER:
            return f"{link} is in place"
        if os.path.basename(old) != "orchmcp":
            raise FileExistsError(f"it already links to {old}")
    elif link.exists():
        raise FileExistsError("a file that isn't ours is already there")
    else:
        old = None
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.with_name(f".orchmcp.{os.getpid()}")
    tmp.symlink_to(LAUNCHER)
    os.replace(tmp, link)
    return f"linked {link}" + (f" (was {old})" if old else "")


def register_claude(link: Path) -> str:
    if not shutil.which("claude"):
        return "Claude Code not found, skipped; run `orchmcp setup` again once it is installed"
    known = _run("claude", "mcp", "get", "orchmcp")
    if known.returncode == 0:
        if str(link) in known.stdout:
            return "Claude Code: already registered"
        return "Claude Code: has another orchmcp server, left as it is (see `claude mcp get orchmcp`)"
    added = _run("claude", "mcp", "add", "--scope", "user", "orchmcp", "--", str(link), "mcp")
    if added.returncode:
        return f"Claude Code: could not register: {(added.stderr or added.stdout).strip()[:300]}"
    return "Claude Code: registered for all your projects"


def register_codex(link: Path) -> str:
    if not shutil.which("codex"):
        return "Codex not found, skipped; run `orchmcp setup` again once it is installed"
    path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    try:
        path = path.resolve()  # write through a symlinked dotfile, not over it
        text = path.read_text() if path.exists() else ""
        server = (tomllib.loads(text).get("mcp_servers") or {}).get("orchmcp")
        if server is not None:
            missing = [v for v in CODEX_VARS if v not in (server.get("env_vars") or [])]
            line = "env_vars = " + json.dumps(OLD_CODEX_VARS) + "\n"
            if missing == ["SSH_AUTH_SOCK"] and text.count(line) == 1:
                _write(path, text.replace(line, "env_vars = " + json.dumps(CODEX_VARS) + "\n"), old=text)
                return f"Codex: registered already; added SSH_AUTH_SOCK to its env_vars in {path}"
            if missing:
                return f"Codex: already registered, but its env_vars in {path} lack {', '.join(missing)}"
            return "Codex: already registered"
        new = text.rstrip("\n") + ("\n\n" if text.strip() else "") + codex_section(link)
        _write(path, new, old=text)
    except (OSError, ValueError, AttributeError) as e:
        return f"Codex: could not edit {path}: {e}. Add this to it:\n{codex_section(link)}"
    return f"Codex: registered in {path}"


def register_agy(link: Path) -> str:
    if not shutil.which("agy"):
        return "agy not found, skipped; run `orchmcp setup` again once it is installed"
    # Written by hand, not `agy mcp add`: that has no time-limit option, and agy stops every MCP call
    # after 180 s, while orchmcp's `wait` may take 25 minutes. So timeoutSeconds goes in here.
    path = Path.home() / ".gemini" / "config" / "mcp_config.json"
    try:
        path = path.resolve()  # through a symlinked dotfile
        text = path.read_text() if path.exists() else ""
        data = _load_agy(text) if text.strip() else {}  # a fresh install leaves an empty file
        if not isinstance(data, dict):
            raise ValueError("top level is not an object")
        if "mcpServers" not in data:
            data["mcpServers"] = {}
        servers = data["mcpServers"]
        if not isinstance(servers, dict):
            raise ValueError('"mcpServers" is not an object')
        if "orchmcp" in servers:
            entry = servers["orchmcp"]
            if not isinstance(entry, dict):
                raise ValueError('"mcpServers.orchmcp" is not an object')
            if entry.get("command") != str(link) or entry.get("args") != ["mcp"]:
                return f"agy: has another orchmcp server, left as it is (see {path})"
            timeout = entry.get("timeoutSeconds")
            if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout == 0:
                entry["timeoutSeconds"] = CALL_TIMEOUT_S
                _write(path, _dump_agy(data), _load_agy, old=text)
                message = f"agy: registered already; added timeoutSeconds {CALL_TIMEOUT_S} to its entry in {path}"
            elif timeout < 0 or timeout > MAX_WAIT_S:
                message = "agy: already registered"
            else:
                message = (f"agy: already registered in {path}, but timeoutSeconds is {timeout}: calls stop after {timeout} s "
                           f"while `wait` may take {MAX_WAIT_S} s; raise it in {path}")
        else:
            servers["orchmcp"] = agy_entry(link)
            _write(path, _dump_agy(data), _load_agy, old=text)
            message = f"agy: registered in {path}"
    except (OSError, ValueError, AttributeError, RuntimeError) as e:
        snippet = _dump_agy({"mcpServers": {"orchmcp": agy_entry(link)}})
        return f"agy: could not edit {path}: {e}. Add this to it:\n{snippet}"
    return f"{message}; {install_agy_skill()}; {ensure_agy_permissions()}"


def install_agy_skill() -> str:
    try:
        path = (Path.home() / ".gemini" / "config" / "skills" / "orchmcp" / "SKILL.md").resolve()
        old = ""
        if path.exists():
            old = path.read_text()
            if AGY_SKILL_MARKER not in old.splitlines():
                return "skill kept (custom)"
            if old == AGY_SKILL:
                return "skill up to date"
        _write(path, AGY_SKILL, lambda _: None, old=old)
    except (OSError, ValueError, RuntimeError) as e:
        return f"skill skipped ({e})"
    return "skill updated" if old else "skill installed"


def ensure_agy_permissions() -> str:
    try:
        path = (Path.home() / ".gemini" / "antigravity-cli" / "settings.json").resolve()
        if path.exists():
            text = path.read_text()
            data = _load_agy(text) if text.strip() else {}
        else:
            text, data = "", {}
        if not isinstance(data, dict):
            raise ValueError("top level is not an object")
        permissions = data.setdefault("permissions", {})
        if not isinstance(permissions, dict):
            raise ValueError('"permissions" is not an object')
        for key in ("deny", "allow", "ask"):
            rules = permissions.get(key, [])
            if not isinstance(rules, list) or not all(isinstance(rule, str) for rule in rules):
                raise ValueError(f'"permissions.{key}" must be a list of strings')
        if any(rule.strip().startswith(("mcp(orchmcp/", "mcp(orchmcp)")) for rule in permissions.get("deny", [])):
            return "permissions skipped (orchmcp deny rule)"

        changed = False
        for key, rule in (("allow", "mcp(orchmcp/*)"), ("ask", "mcp(orchmcp/answer_prompt)")):
            rules = permissions.setdefault(key, [])
            if rule not in rules:
                rules.append(rule)
                changed = True
        if not changed:
            return "permissions up to date"
        _write(path, _dump_agy(data), _load_agy, old=text)
    except (OSError, ValueError, RuntimeError) as e:
        return f"permissions skipped ({e})"
    return "permissions updated"


def _load_agy(text: str):
    return json.loads(text, object_pairs_hook=_unique_object, parse_float=_finite_float, parse_constant=_reject_constant)


def _dump_agy(data) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate key {key!r}")
        obj[key] = value
    return obj


def _finite_float(text: str) -> float:
    try:
        value = float(text)
        if decimal.Decimal(repr(value)) != decimal.Decimal(text):  # 1e-400, 9007199254740993.0, infinity: a rewrite would change them
            raise ValueError(f"number would not survive a rewrite: {text!r}")
    except decimal.DecimalException:
        raise ValueError(f"number would not survive a rewrite: {text!r}") from None
    return value


def _reject_constant(name: str):
    raise ValueError(f"non-finite number {name}")


def agy_entry(link: Path) -> dict:
    return {"command": str(link), "args": ["mcp"], "timeoutSeconds": CALL_TIMEOUT_S}


def _write(path: Path, text: str, check=tomllib.loads, old: str | None = None) -> None:
    check(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.orchmcp-{os.getpid()}")
    tmp.touch(mode=0o600)
    tmp.write_text(text)
    if path.exists():
        shutil.copymode(path, tmp)
    if old is not None:
        try:
            if (path.read_text() if path.exists() else "") != old:
                raise ValueError("it was changed at the same moment; run `orchmcp setup` again")
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
    os.replace(tmp, path)


def codex_section(link: Path) -> str:
    q = json.dumps
    return (f"[mcp_servers.orchmcp]\ncommand = {q(str(link))}\nargs = [\"mcp\"]\n"
            f"env_vars = {q(CODEX_VARS)}\ntool_timeout_sec = {CALL_TIMEOUT_S}\n")


def _run(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))
