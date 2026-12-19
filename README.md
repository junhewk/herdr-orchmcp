# orchmcp

Lets Claude Code or Codex hand work to other coding agents: Codex, Claude Code, pi, OpenCode, Hermes,
dsh-tui on a local model, and others. Each one is a real session in a visible herdr pane that you can
watch or take over. Your main agent does this itself, inside its own turn, through MCP tools: no CLI
to drive, no screens to read.

```
Claude Code / Codex ──MCP──▶ orchmcp mcp ──herdr──▶ worker panes (dsh-tui, codex, claude, pi, ...)
        ▲                       │  └─ session records ◀── turns, final answers, changed files
        └── herdr agent prompt ─┘
            ("w1 done, call wait")
```

Just ask your main agent, for example: *"have Codex plan this, let dsh do the steps, then get a review
from Claude"*. The agents can also be on [your other machines](#other-machines): *"have Codex on workbox run the tests"*.

## What the main agent sees

| Tool | Does |
|---|---|
| `delegate(task, agent?, machine?, role?, model?, effort?, context?, files?, after?, cwd?, isolate?, diff?, share_conversation?, name?)` | Opens a pane, starts the agent on a brief, and returns a handle (`w1`) at once. Several calls run in parallel. |
| `wait(handles?, all?, timeout_s?)` | Blocks until jobs finish, ask a question, or stop at a prompt. Returns the worker's exact final message, the files it changed, the model and the time. |
| `reply(handle, text, answers?)` | Answers a worker's question, or starts a follow-up turn in the same session. |
| `status()`, `result(handle, part)`, `cancel(handle)`, `close(handles?)` | List jobs, get the full final message, turn steps or screen, interrupt a turn, close panes. |

If the main agent ends its turn while workers run, orchmcp types
`[orchmcp] w1 done. Call the orchmcp wait tool to collect.` into its pane once results are ready and
it is idle. The agent then collects the results without you doing anything.

## Agents

| `agent` | Result comes from | Changed files | `model` / `effort` | Planner and reviewer can't edit because |
|---|---|---|---|---|
| `dsh` (default) | dsh-orchmcp plugin, or dsh's log | yes | set in dsh-tui | they are told not to |
| `codex` | its rollout file | yes | both | read-only sandbox |
| `claude` | its transcript | yes | both | edit tools are off (shell stays on) |
| `pi` | its session file | yes | both | edit tools are off (shell stays on) |
| `opencode` | its database | yes | model | its `plan` agent |
| `hermes` | its database | yes | both | they are told not to |
| `agy`, `cursor`, `copilot`, `grok`, or any other [agent herdr can start](https://herdr.dev/docs/agents/) | a report file the agent writes in `.orchmcp/` | no | `agy` only | they are told not to |

The first six were tested live, as was the report-file way, but `agy` itself hasn't been run yet.

- **Cost:** dsh uses your local model. The others use your own plan or API key for that agent.
- **Permissions:** agents run with your own settings. The exceptions are Claude Code, which gets `--permission-mode auto`, and `agy`, which gets `--mode accept-edits`. Change either in `args`.
- **Prompts that are yours to answer** (trust this folder, allow this command): the job becomes `blocked` and the main agent tells you which pane. orchmcp never answers them. Codex and Claude Code ask about a folder the first time they run in it.
- **Workers can't start workers.** orchmcp offers no tools inside its own workers. (Hermes doesn't tell MCP servers that they run inside one, so don't add orchmcp to Hermes.)

## Roles

| `role` | Gets | Returns |
|---|---|---|
| `worker` (default) | the task, and permission to change files | a short report |
| `planner` | no edits | the approach, and steps written so that each can be delegated as it is |
| `reviewer` | no edits, and not your conversation, so it judges the work for itself | findings with file and line, then `VERDICT: approve` or `VERDICT: changes needed` |

Chain them with `after`: each job gets the final reports of the ones before it. Pick who plays what in
`~/.config/orchmcp/config.toml`, and add roles of your own the same way:

```toml
[roles.planner]
agent = "claude"

[roles.reviewer]
agent = "codex"
effort = "high"

[roles.tester]
instructions = "You are the tester. Write and run tests for the change; don't touch other code."
```

## Other machines

Your main agent can use the agents of every machine linked to herdr on the one it runs on. Each machine
runs its own orchmcp, and yours talks to it over SSH:

```
laptop:   Claude Code / Codex ─▶ orchmcp ─▶ panes on the laptop
                                    └─ ssh workbox orchmcp host ─▶ panes on workbox
```

1. On each other machine, install orchmcp: `herdr plugin install junhewk/herdr-orchmcp --yes`. herdr has to be running there.
2. On the machine you work on, link them: `herdr machine add workbox`. Machines you linked already need nothing more.
3. Check them: `orchmcp machines`

   ```
   workbox: ready; orchmcp 0.6.0; agents: dsh, codex, claude; default: dsh
   ```

Then ask for it (*"on workbox"*), or give a role a home of its own: `[roles.reviewer]` `machine = "workbox"`.
Everything works as it does locally: `after` across machines, questions, follow-ups, `cancel`, the panes
you can watch, and waking your main agent.

- **Files stay where they are.** A worker changes that machine's copy of the project, and your main agent can't see those files. Use git to move work between machines. The brief, and with `diff` your uncommitted changes as text, go there; the report comes back.
- **Folder:** the same one under that machine's home (`~/code/app` for `~/code/app`), or the `cwd` your agent names.
- **Agent settings** (`[agents.*]`, the default agent, `max_live`) are that machine's own. Roles are yours.
- **Lost connections:** the workers go on. orchmcp reconnects and picks up their results, also after a restart of your main agent. Jobs queued there for a free pane wait for the connection. A job you close while the machine is away is closed there once it is back.
- **SSH has to work without a password prompt** (a key, or an agent that holds it), and the machine's host key must be known: connect once with `ssh workbox`.
- A machine that isn't in herdr can go in the config: `[machines.workbox]` `ssh = "me@workbox.lan"`.

## Context sharing and result passing (the token side)

- **Into the worker:** orchmcp builds the brief, not the main agent. The brief holds:
  - the task and the main agent's notes;
  - the files listed (by path and line count; the worker reads them itself);
  - the final reports of the jobs named in `after`, handed over directly;
  - optionally `git diff <ref>`;
  - by default, a digest of the main agent's recent conversation, taken from its Claude Code or Codex transcript. It holds what was said, with no tool output and no thinking.

  The brief becomes the worker's first prompt, so it's visible in the pane.
- **Back to the main agent:** only the worker's final message, word for word, plus a line of metadata. One that starts with `QUESTION:` comes back as a question, and one that starts with `FAILED:` as a failed job, which also stops the jobs waiting for it. A turn that ends in an error, such as a usage limit, counts as failed too. `reply` can continue either. Long messages are cut (default 4000 chars). `result` has the rest, the turn's steps, or the screen, if the main agent asks.

## How dsh-tui workers work

dsh-tui 0.21 already has nearly everything required (verified live):

| Need | Used |
|---|---|
| Start on a task | `dsh-tui -- "$(cat brief.md)"` in a new herdr pane |
| Pane → session | `herdr pane process-info` pids ∩ `~/.dsh-tui/inject/servers.json` |
| Follow-ups | the session's inject socket (`prompt.append` + `prompt.submit`): the message appears in the TUI as if you'd typed it |
| Done, final answer, files | the session's events, from the plugin when it is there, otherwise from `~/.dsh/sessions/…/<session>/session.v4.jsonl.zstd`, written per event: `turn/end`, the last assistant text, `edit`/`write`/`apply_patch` calls |
| Questions | `ask_user_question` calls in the log, with their options; answered through the optional [dsh-orchmcp](https://github.com/junhewk/dsh-orchmcp) plugin, or with keys in the dialog (arrows for an option, the custom row for free text), and read back from the log |
| Busy / blocked | dsh-tui's own herdr status reports |

The optional plugin gives each worker a socket of its own for the two things dsh-tui has no interface for:

- **Questions.** The inject socket can't reach the question dialog. With the plugin, orchmcp answers directly, the dialog stays open for you too, and the first answer wins. Without it, orchmcp types the answer.
- **Turn results.** The plugin hands over the session's events. Without it, orchmcp reads dsh's log file, whose place and format can change between dsh versions.

## Install

```sh
herdr plugin install junhewk/herdr-orchmcp
```

This links `orchmcp` into `~/.local/bin` and registers it with Claude Code and Codex, whichever you
have. Start your agent in a herdr pane and it has the tools. You need Python 3.9+ (the one that comes with macOS is fine), herdr 0.9.5+ and at
least one of the agents above. Without dsh-tui, set the default: `[worker]` `agent = "codex"`.

For dsh-tui workers, also install the [worker plugin](https://github.com/junhewk/dsh-orchmcp), so that orchmcp answers
their questions and reads their results directly. (Without it you need `zstd`.)

```sh
dsh plugin --profile dsh-tui add github:junhewk/dsh-orchmcp
```

- **Asked "Install this plugin?" and got `stream did not contain valid UTF-8`?** A half-deleted non-Latin letter does that. Add `--yes`.
- **Check or repeat the setup:** `orchmcp setup`, or `~/.local/bin/orchmcp setup` if that folder isn't on your PATH, as on a new Mac. Herdr only shows its output when it fails. Run it again after installing another agent; it adds what is missing and leaves existing settings alone.
- **Update:** `herdr plugin update orchmcp`
- **Remove:** `herdr plugin uninstall orchmcp`, then `claude mcp remove orchmcp -s user`, `codex mcp remove orchmcp` and `rm ~/.local/bin/orchmcp`
- **From a checkout:** `bin/orchmcp setup && herdr plugin link .` A dsh-orchmcp checkout next to it is used if the plugin isn't installed in dsh-tui.

Codex hides most of the environment from MCP servers and limits how long a call may take, so its
entry in `~/.codex/config.toml` also lists the herdr variables, `SSH_AUTH_SOCK` for other machines, and a 31-minute limit for `wait`.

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
- **`files` lists only changes made through an agent's edit tools.** Files changed by shell commands aren't included.
- **Session records are the agents' own formats** and can change with a new version. If one does, set `record = false` under `[agents.<name>]` to have it report through a file instead.

## Layout

```
orchmcp/mcp.py       MCP server: tools, descriptions, compact output
orchmcp/jobs.py      job lifecycle, panes, briefs, wait, wake, state
orchmcp/workers.py   Codex, Claude Code, pi, OpenCode, Hermes, and any other herdr agent as workers
orchmcp/machines.py  other machines: the SSH connection, and keeping our copies of their jobs current
orchmcp/host.py      `orchmcp host`: the other end of it
orchmcp/dsh.py       dsh-tui adapter: inject socket, session log, question keys
orchmcp/plugin.py    dsh-orchmcp client: load the plugin into workers, answers and events over its socket
orchmcp/context.py   conversation digest, git diff, worktrees
orchmcp/herdr.py     herdr CLI wrapper
orchmcp/cli.py       orchmcp mcp | setup | machines | status | watch
orchmcp/setup.py     what `herdr plugin install` runs: the link, Claude Code, Codex
orchmcp/_vendor/     tomli (MIT), to read TOML on Python 3.9 and 3.10
bin/orchmcp          launcher (symlink it into ~/.local/bin)
herdr-plugin.toml    herdr plugin: the job-list pane
```

The earlier Orca-style coordinator CLI (v0.1, then named orchd) is the first commit in the git history.

Tests: `python3 -m unittest tests.test_jobs tests.test_workers tests.test_machines`

## License

MIT
