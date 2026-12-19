"""Worker-facing text: the dispatch brief (Orca's worker preamble, adapted) and the short prompts."""

from __future__ import annotations


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 20].rstrip() + "\n… (truncated)"


def render_brief(run: dict, task: dict, dispatch: dict, worker: dict, cli: str, dep_chars: int = 2500) -> str:
    d = dispatch["id"]
    t = task["id"]
    out: list[str] = []
    out.append(f"# orchd dispatch {d} — task {t}: {task['title']}\n")
    out.append(
        f"You are a dispatched worker in an orchd run. Your worker name is {worker['name']}.\n"
        f"Your task ID is: {t}\nYour dispatch ID is: {d}\n"
        f"Your working directory is: {worker['cwd']}\n"
    )
    out.append(
        "The coordinator cannot see this terminal. Reach it only with the `orchd` commands at the\n"
        "end of this brief: ask a question, report a blocker, and finish with exactly one `orchd done`.\n"
        "It needs no progress messages.\n\n"
        "Rules:\n"
        "- Do only this task, yourself. Do not start other tasks or helper agents.\n"
        "- Never use your own question tool and never ask in chat: nobody answers there.\n"
        "  Use `orchd ask` instead, then end your turn.\n"
        "- Do not commit, push, or switch branches unless the task says so.\n"
        "- Do not edit anything under .orchd/.\n"
        "- Verify your work (run the code or the tests) when you can.\n"
    )
    out.append(f"\n=== RUN OBJECTIVE ===\n{run.get('objective') or '(none given)'}\n")
    out.append(f"\n=== TASK {t}: {task['title']} ===\n{task.get('spec') or task['title']}\n")

    deps = [run["tasks"][x] for x in task.get("deps", []) if x in run["tasks"]]
    if deps:
        out.append("\n=== RESULTS OF TASKS THIS ONE DEPENDS ON ===\n")
        for dep in deps:
            r = dep.get("result") or {}
            out.append(f"\n--- {dep['id']}: {dep['title']} ({r.get('outcome', dep['status'])}) ---\n")
            if r.get("subject"):
                out.append(f"{r['subject']}\n")
            if r.get("body"):
                out.append(_clip(r["body"], dep_chars) + "\n")
            if r.get("files"):
                out.append(f"Files: {', '.join(r['files'])}\n")

    gates = [g for g in run.get("gates", {}).values() if g["task"] == t and g.get("resolution") is not None]
    if gates:
        out.append("\n=== DECISIONS MADE BY THE COORDINATOR ===\n")
        for g in gates:
            out.append(f"- {g['question']} → {g['resolution']}\n")

    earlier = [run["dispatches"][x] for x in task.get("dispatches", []) if x != d and x in run["dispatches"]]
    if earlier:
        out.append("\n=== EARLIER ATTEMPTS AT THIS TASK ===\n")
        for e in earlier:
            line = f"- {e['id']} by {e['worker']}: {e['status']}"
            if e.get("stop_reason"):
                line += f" ({e['stop_reason']})"
            out.append(line + "\n")
            if e.get("summary"):
                out.append("  " + _clip(e["summary"], 600).replace("\n", "\n  ") + "\n")
    if task.get("retry_note"):
        out.append(f"\nCoordinator's note for this attempt: {task['retry_note']}\n")

    out.append(
        f"""
=== COMMANDS ===

```sh
# Ask the coordinator a question, then END YOUR TURN. The answer arrives as your next prompt.
{cli} ask --dispatch {d} --question '<your question>'

# Blocked, and the coordinator must act before you can continue. Then END YOUR TURN.
{cli} escalate --dispatch {d} --subject 'Blocked: <reason>' --body '<details>'

# Optional progress note for long work (does not interrupt the coordinator):
{cli} note --dispatch {d} '<status>'

# FINISH: run exactly once, as your last action.
{cli} done --dispatch {d} --outcome succeeded --subject '<short status>' --body '<what you did. what you found. what is left.>' --files '<changed files, comma separated>'
```

--body is three sentences: what you did, what you found, what is left.
--outcome failed means only that you could not finish (for example, no access to a file).
Finished work is succeeded even when results are bad (for example, tests found bugs); list
the problems in --body. Leave out --files if you changed nothing. Do not put single quotes
inside the quoted values. You are done when the command confirms; if it prints an error,
follow what it says.

=== AFTER orchd done ===

Stop and return to the idle prompt. Do NOT start other work and do NOT poll.
More work may arrive here later as a new dispatch with new IDs; follow that one.
"""
    )
    return "".join(out)


def dispatch_prompt(dispatch: dict, task: dict, brief_path: str, cli: str) -> str:
    return (
        f"orchd dispatch {dispatch['id']} (task {task['id']}): read {brief_path} and follow it exactly. "
        f"Your last action is the `{cli} done --dispatch {dispatch['id']} ...` command it gives."
    )


def nudge_prompt(dispatch: dict, cli: str) -> str:
    d = dispatch["id"]
    return (
        f"orchd: your turn ended but dispatch {d} has no report yet. If the task is finished, run "
        f"`{cli} done --dispatch {d} --outcome succeeded --subject '<short status>' --body '<what you did. what you found. what is left.>'`. "
        f"If you need an answer, run `{cli} ask --dispatch {d} --question '<question>'`. "
        f"If you are blocked, run `{cli} escalate --dispatch {d} --subject 'Blocked: <reason>'`. Then end your turn."
    )


def answer_prompt(msg: dict, body: str, cli: str) -> str:
    d = msg.get("dispatch")
    return (
        f"orchd: the coordinator answered your question {msg['id']} (task {msg.get('task')}, dispatch {d}): "
        f"{flatten(body)} — Continue the task. Finish with `{cli} done --dispatch {d} ...` as your brief says."
    )


def mail_prompt(body: str, dispatch: dict | None, cli: str) -> str:
    tail = f" (re dispatch {dispatch['id']}; finish with `{cli} done --dispatch {dispatch['id']} ...` as your brief says)" if dispatch else ""
    return f"orchd: message from the coordinator{tail}: {flatten(body)}"


def flatten(text: str) -> str:
    """Prompts are typed as one line: newlines would submit early."""
    return " / ".join(line.strip() for line in (text or "").splitlines() if line.strip())
