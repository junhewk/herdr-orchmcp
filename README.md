# orchmcp

Local worker agents for Claude Code and Codex. Each worker is a real dsh-tui session in a
visible herdr pane, running a local model. Your main agent hands work out and gets reports back
through MCP tools. It does that itself, inside its own turn: no CLI to drive, no
screens to read.

```
Claude Code / Codex ──MCP──▶ orchmcp mcp ──herdr CLI──▶ worker panes (dsh-tui)
        ▲                       │  ├─ inject socket ──▶ prompts into the live session
        └── herdr agent prompt ─┘  └─ session log  ◀── turns, final answers, questions
            ("w1 done, call wait")
```

## What the main agent sees

| Tool | Does |
|---|---|
| `delegate(task, context?, files?, after?, cwd?, isolate?, diff?, share_conversation?, name?)` | Opens a worker pane, starts it on a brief, and returns a handle (`w1`) at once. Several calls run in parallel. |
| `wait(handles?, all?, timeout_s?)` | Blocks until jobs finish or ask a question. Returns the worker's exact final message, the files it changed, the model and the time. |
| `reply(handle, text, answers?)` | Answers a worker's question, or starts a follow-up turn in the same worker session. |
| `status()`, `result(handle, part)`, `cancel(handle)`, `close(handles?)` | List jobs, get the full final message, turn steps or screen, interrupt a turn, close panes. |

If the main agent ends its turn while workers run, orchmcp types
`[orchmcp] w1 done. Call the orchmcp wait tool to collect.` into its pane once results are ready and
it is idle. The agent then collects the results without you doing anything.

## Context sharing and result passing (the token side)

- **Into the worker:** orchmcp builds the brief, not the main agent. The brief holds:
  - the task and the main agent's notes;
  - the files listed (by path and line count; the worker reads them itself);
  - the final reports of the jobs named in `after`, handed over directly;
  - optionally `git diff <ref>`;
  - by default, a digest of the main agent's recent conversation, taken from its Claude Code transcript. It holds what was said, with no tool output and no thinking.

  The brief becomes the worker's first prompt, so it's visible in the pane.
- **Back to the main agent:** only the worker's final message, read exactly from the dsh session log, plus a line of metadata. Long messages are cut (default 4000 chars). `result` has the rest, the turn's steps, or the screen, if the main agent asks.

## How the worker side works

dsh-tui 0.21 already has nearly everything required (verified live):

| Need | Used |
|---|---|
| Start on a task | `dsh-tui -- "$(cat brief.md)"` in a new herdr pane |
| Pane → session | `herdr pane process-info` pids ∩ `~/.dsh-tui/inject/servers.json` |
| Follow-ups | the session's inject socket (`prompt.append` + `prompt.submit`): the message appears in the TUI as if you'd typed it |
| Done, final answer, files | `~/.dsh/sessions/…/<session>/session.v4.jsonl.zstd`, written per event: `turn/end`, the last assistant text, `edit`/`write`/`apply_patch` calls |
| Questions | `ask_user_question` calls in the log, with their options; answered through the optional [dsh-orchmcp](https://github.com/junhewk/dsh-orchmcp) plugin, or with keys in the dialog (arrows for an option, the custom row for free text), and read back from the log |
| Busy / blocked | dsh-tui's own herdr status reports |

The inject socket can't reach the question dialog. With the plugin, answers go over a socket of its
own, the dialog stays open for you too, and the first answer wins. Without it, orchmcp types the answer.

## Install

Requires Python 3.11+, herdr 0.9.5+, dsh-tui, and `zstd` on PATH.

```sh
ln -s "$PWD/bin/orchmcp" ~/.local/bin/orchmcp
claude mcp add --scope user orchmcp -- ~/.local/bin/orchmcp mcp     # Claude Code
codex mcp add orchmcp -- ~/.local/bin/orchmcp mcp                    # Codex
herdr plugin link "$PWD"                                         # optional: job list pane
git clone https://github.com/junhewk/dsh-orchmcp.git ../dsh-orchmcp   # optional: answer questions without typing
```

Run your agent inside herdr, so that `HERDR_PANE_ID` is set and orchmcp can open panes next to it
and wake it. `orchmcp status` lists every session's jobs. `orchmcp watch` (or the herdr action
"orchmcp: job list") keeps the list on screen.

Settings are in `~/.config/orchmcp/config.toml`; see `examples/config.toml`. Session state is kept in
`~/.local/state/orchmcp/` (one file per requester session, so a restarted MCP server picks its jobs
back up).

## Limits

- **Without dsh-orchmcp, answering a question types into its dialog.** It's a narrow, verified key sequence, but it is still typing, and several options of a multi-select question are recorded as free text.
- **Slash commands can't be injected.** Every job gets a fresh pane and session instead of `/new`, and follow-ups continue that session.
- **Waking the main agent submits a prompt to its pane.** If you're typing in that pane at that moment, the two can mix. Set `[wake] enabled = false` to rely on `wait` only.
- **The conversation digest reads Claude Code transcripts only.** Codex parents get no digest yet.
- **`files` lists only changes made through dsh's edit tools.** Files changed by shell commands aren't included.

## Layout

```
orchmcp/mcp.py       MCP server: tools, descriptions, compact output
orchmcp/jobs.py      job lifecycle, panes, briefs, wait, wake, state
orchmcp/dsh.py       dsh-tui adapter: inject socket, session log, question keys
orchmcp/plugin.py    dsh-orchmcp client: load the plugin into workers, answer over its socket
orchmcp/context.py   conversation digest, git diff, worktrees
orchmcp/herdr.py     herdr CLI wrapper
orchmcp/cli.py       orchmcp mcp | status | watch
bin/orchmcp          launcher (symlink it into ~/.local/bin)
herdr-plugin.toml    herdr plugin: the job-list pane
```

The earlier Orca-style coordinator CLI (v0.1, then named orchd) is the first commit in the git history.

Tests: `python3 -m unittest tests.test_jobs`

## License

MIT
