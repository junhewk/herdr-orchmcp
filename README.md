# herdr-orchmcp

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![herdr 0.9.5+](https://img.shields.io/badge/herdr-0.9.5%2B-8a2be2)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776ab.svg)
![platforms: linux • macOS](https://img.shields.io/badge/platforms-linux%20%E2%80%A2%20macOS-informational)

<p align="center">
  <a href="#install">install</a> · <a href="#quick-start">quick start</a> · <a href="#agents">agents</a> · <a href="#roles">roles</a> · <a href="#other-machines">other machines</a> · <a href="#tools">tools</a> · <a href="#configuration">configuration</a> · <a href="#limitations">limitations</a>
</p>

**Let agy, Claude Code or Codex hand work to other coding agents, in [herdr](https://herdr.dev) panes you can watch.**
agy, Claude Code, Codex, pi, OpenCode, Hermes, dsh-tui and others work as its workers, planners and
reviewers, on this machine or on your other ones.

```
agy / Claude Code / Codex ──MCP──▶ orchmcp ──herdr──▶ worker panes (agy, claude, codex, opencode, pi, ...)
        ▲                             │  └─ session records ◀── turns, final answers, changed files
        └───── herdr agent prompt ────┘
            ("w1 done, call wait")
```

- **Just ask.** *"Have Codex plan this, let OpenCode do the steps, then get a review from Claude."* Your main agent does the rest through MCP tools.
- **Nothing hidden.** Every worker is a real session in a visible pane that you can watch or take over.
- **Any agent, any role.** No agent is special: say who plans, who works and who reviews, or let your main agent choose from those you have.
- **Other machines too.** Use the agents of every machine linked to herdr, over SSH.
- **Few tokens.** The main agent gets each worker's final message, word for word, and nothing else.
- **In parallel or in order.** Jobs run side by side, or one gets the reports of those before it.
- **It comes back to you.** Workers can ask questions, and a main agent that has stopped is woken when results are ready.

A prompt that is yours (trust a folder, allow a command) waits for you; orchmcp only passes on what you choose. Workers can't start workers.

## Requirements

- **herdr ≥ 0.9.5**
- **Python ≥ 3.9.** The one that comes with macOS is fine, and there are no packages to install.
- **agy (Antigravity CLI), Claude Code or Codex** as the main agent, running in a herdr pane.
- At least one [agent](#agents) to do the work. It can be the same one.

## Install

```sh
herdr plugin install junhewk/herdr-orchmcp
```

This links the `orchmcp` command into `~/.local/bin` and registers its MCP server with agy, Claude Code and
Codex, whichever you have. Start a new session of your main agent and it has the tools.

It uses the agents you already have, so there is nothing else to set up.

- **Check or repeat the setup:** `~/.local/bin/orchmcp setup`. Run it again after installing another agent. It adds what is missing and leaves your own settings alone.
- **Update:** `herdr plugin update orchmcp`
- **Remove:** `herdr plugin uninstall orchmcp`, then `agy mcp remove orchmcp`, `claude mcp remove orchmcp -s user`, `codex mcp remove orchmcp` and `rm ~/.local/bin/orchmcp`

## Quick start

1. Open agy, Claude Code or Codex in a herdr pane.
2. Ask it, in your own words:
   - *"Let a worker write the tests while you go on."*
   - *"Have Codex plan this, then give the steps to pi."*
   - *"Get a review of my changes from Claude."*
   - *"Have Codex on workbox run the benchmarks."*
3. Watch the workers in the `orchmcp` tab. `orchmcp watch`, or the herdr action "orchmcp: job list", shows all jobs.

If your main agent ends its turn while workers run, orchmcp types
`[orchmcp] w1 done. Call the orchmcp wait tool to collect.` into its pane once results are ready and
it is idle.

## Agents

| `agent` | Result comes from | Changed files | `model` / `effort` | Planner and reviewer can't edit because |
|---|---|---|---|---|
| `agy` | its transcript | yes | both | file edits are denied (shell stays on) |
| `claude` | its transcript | yes | both | edit tools are off (shell stays on) |
| `codex` | its rollout file | yes | both | read-only sandbox |
| `dsh` ([dsh-tui](#dsh-tui)) | its log | yes | model, as a [profile](#dsh-tui) | they are told not to |
| `hermes` | its database | yes | both | they are told not to |
| `opencode` | its database | yes | model | its `plan` agent |
| `pi` | its session file | yes | both | edit tools are off (shell stays on) |
| `cursor`, `copilot`, `grok`, or any other [agent herdr can start](https://herdr.dev/docs/agents/) | a report file the agent writes in `.orchmcp/` | no | no | they are told not to |

The first seven were tested live, as was the report-file way.

- **Who gets a job:** the agent you name, or else the one your main agent picks. To settle it, set a default for all jobs or one per [role](#roles):

  ```toml
  [worker]
  agent = "opencode"
  ```
- **Cost:** each agent uses the model it is set up with: your own plan, your API key, or a local model.
- **Permissions:** agents run with your own settings. The exceptions are Claude Code, which gets `--permission-mode auto`, and `agy`, which gets `--mode auto`: both judge commands themselves and stop only at risky ones. Change either in `args`. If your `--settings` for agy hold a key, name a file there instead of writing the JSON into `args`: a command line is visible in the pane, and so in a prompt shown to your main agent.
- **Prompts that are yours to answer** (trust this folder, allow this command): the job becomes `blocked` and the main agent shows you the prompt. Answer it in the pane, or tell the main agent what to choose (*"yes, trust it"*) and it passes that on, also to another machine (both need orchmcp 0.7.2 or later). Nothing is sent if the worker's screen has changed in the meantime; you are shown the new one instead. If your main agent asks before it uses `answer_prompt`, keep it that way: orchmcp can't tell whether the choice was really yours. agy, Claude Code and Codex ask about a folder the first time they run in it; for agy, trust in a folder doesn't cover the ones below it.
- **Hermes** doesn't tell MCP servers that they run inside a worker, so don't add orchmcp to Hermes.

### dsh-tui

dsh keeps its default model in a profile, so for `dsh` the `model` is the name of a profile that opens dsh-tui. Ask
for it (*"use dsh with glimmer on workbox"*), or make it your default:

```toml
[agents.dsh]
model = "glimmer"     # starts `dsh --profile glimmer`; without it, `dsh-tui`
```

Your main agent sees the profiles of each machine. orchmcp reads results from dsh's session log, which needs `zstd`,
and types its answers into dsh-tui's question dialog.

## Roles

| `role` | Gets | Returns |
|---|---|---|
| `worker` (default) | the task, and permission to change files | a short report |
| `planner` | no edits | the approach, and steps written so that each can be delegated as it is |
| `reviewer` | no edits, and not your conversation, so it judges the work for itself | findings with file and line, then `VERDICT: approve` or `VERDICT: changes needed` |

Jobs are chained with `after`: each gets the final reports of the ones before it. Choose who plays what
in the [configuration](#configuration), and add roles of your own the same way:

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
laptop:   agy / Claude Code / Codex ─▶ orchmcp ─▶ panes on the laptop
                                          └─ ssh workbox orchmcp host ─▶ panes on workbox
```

1. On each other machine, install the plugin: `herdr plugin install junhewk/herdr-orchmcp --yes`. herdr has to be running there.
2. On the machine you work on, link them: `herdr machine add workbox`. Machines you linked already need nothing more.
3. Check them: `orchmcp machines`

   ```
   workbox: ready; orchmcp 0.7.3; agents: claude, codex, opencode
   ```

Then ask for it (*"on workbox"*), or give a role a home of its own: `[roles.reviewer]` `machine = "workbox"`.
Everything works as it does locally: `after` across machines, questions, follow-ups, `cancel`, the panes
you can watch, and waking your main agent.

- **Files stay where they are.** A worker changes that machine's copy of the project, and your main agent can't see those files. Use git to move work between machines. The brief, and with `diff` your uncommitted changes as text, go there; the report comes back.
- **Folder:** the same one under that machine's home (`~/code/app` for `~/code/app`), or the `cwd` your agent names.
- **Agent settings** (`[agents.*]`, the default agent, `max_live`) are that machine's own. Roles are yours.
- **Lost connections:** the workers go on. orchmcp reconnects and picks up their results, also after a restart of your main agent. Jobs queued there for a free pane wait for the connection. A job you close while the machine is away is closed there once it is back.
- **SSH has to work without a password prompt** (a key, or an agent that holds it), and the machine's host key must be known: connect once with `ssh workbox`.
- A machine that isn't in herdr can go in the configuration: `[machines.workbox]` `ssh = "me@workbox.lan"`.

## Tools

What your main agent sees:

| Tool | Does |
|---|---|
| `delegate(task, agent?, machine?, role?, model?, effort?, context?, files?, after?, cwd?, isolate?, diff?, share_conversation?, name?)` | Opens a pane, starts the agent on a brief, and returns a handle (`w1`) at once. Several calls run in parallel. |
| `wait(handles?, all?, timeout_s?)` | Blocks until jobs finish, ask a question, or stop at a prompt. Returns the worker's exact final message, the files it changed, the model and the time. |
| `reply(handle, text, answers?)` | Answers a worker's question, or starts a follow-up turn in the same session. |
| `answer_prompt(handle, choice)` | Passes on the option you chose in a prompt of the worker's agent, such as trusting a folder. |
| `status()`, `result(handle, part)`, `cancel(handle)`, `close(handles?)` | List jobs, get the full final message, turn steps or screen, interrupt a turn, close panes. |

And for you, in a terminal:

| Command | Does |
|---|---|
| `orchmcp status` | lists every session's jobs |
| `orchmcp watch` | keeps that list on screen |
| `orchmcp machines` | checks your other machines |
| `orchmcp setup` | checks or repeats the setup |

## Configuration

Settings are in `~/.config/orchmcp/config.toml`. Every key is optional;
[`examples/config.toml`](examples/config.toml) shows them with their defaults.

| Section | Sets |
|---|---|
| `[worker]` | the default agent, how many panes may be open at once, the start timeout |
| `[agents.<name>]` | an agent's command, arguments, model and effort, or an agent of your own |
| `[roles.<name>]` | who plays a role, where, on which model, and its instructions |
| `[machines.<name>]` | machines that aren't saved in herdr |
| `[context]`, `[result]` | how much of the conversation, a diff or a report is passed on |
| `[wake]` | whether and when your main agent is woken |

## How it works

**Into the worker.** orchmcp builds the brief, not the main agent, so passing context costs it no tokens. The brief
becomes the worker's first prompt, so it's visible in the pane. It holds:

- the task and the main agent's notes;
- the files listed (by path and line count; the worker reads them itself);
- the final reports of the jobs named in `after`, handed over directly;
- optionally `git diff <ref>`;
- by default, a digest of the main agent's recent conversation, taken from its agy, Claude Code or Codex transcript. It holds what was said, with no tool output and no thinking.

**Back to the main agent.** Only the worker's final message, plus a line of metadata. One that starts with
`QUESTION:` comes back as a question, and one that starts with `FAILED:` as a failed job, which also stops the jobs
waiting for it. A turn that ends in an error, such as a usage limit, counts as failed too. `reply` can continue
either. Long messages are cut (default 4000 characters); `result` has the rest, the turn's steps, or the screen.

**In between.** Each agent already keeps a record of its session: a transcript, a log or a database. orchmcp follows
that, not the screen, to know when a turn ends, what the final message is and which files changed. Follow-ups are typed
into the same session, so a worker keeps what it knows.

The design, and the facts about each agent it rests on, are in [docs/SPEC.md](docs/SPEC.md).

## Troubleshooting

- **`stream did not contain valid UTF-8` at "Install this plugin?"** A half-deleted non-Latin letter does that. Add `--yes`.
- **agy asks before each orchmcp tool.** Choose "always allow" in its prompt, or put `"permissions": {"allow": ["mcp(orchmcp/*)"], "ask": ["mcp(orchmcp/answer_prompt)"]}` in `~/.gemini/antigravity-cli/settings.json`. That keeps `answer_prompt` asking, as it should.
- **`wait` ends after 3 minutes in agy.** Its entry in `~/.gemini/config/mcp_config.json` needs the `timeoutSeconds` that `orchmcp setup` writes; `agy mcp add` leaves it out.
- **The main agent has no orchmcp tools.** Start a new session, or reconnect with `/mcp` in Claude Code. `~/.local/bin/orchmcp setup` says what is registered; herdr only shows that output when an install fails.
- **`orchmcp: command not found`.** `~/.local/bin` isn't on your PATH, as on a new Mac. The agents don't need it; type the full path yourself.
- **A job is `blocked`.** Its agent asks something only you should answer. Answer it in the pane, or tell your main agent what to choose. It can do that for the menus of agy, Claude Code and Codex; others need you in the pane.
- **Workers open in the wrong place, or the main agent isn't woken.** It has to run inside herdr, so that `HERDR_PANE_ID` is set.
- **Codex ends `wait` early, or can't reach herdr or other machines.** Its entry in `~/.codex/config.toml` needs the `env_vars` and the 31-minute limit that `orchmcp setup` writes. Setup names any variables that are missing from an entry you changed.

## Limitations

- **Less tested on a Mac.** It is developed on Linux. On macOS 27, the tests of 0.7.2 pass with the Python that comes with it, and Claude Code, Codex and Hermes have run as workers, as has dsh-tui on a Linux machine from there. agy and the other agents haven't been tried on a Mac.
- **Answering a question from dsh-tui types into its dialog.** It's a narrow, verified key sequence, but it is still typing, and several options of a multi-select question are recorded as free text.
- **`agy --server` can't be the main agent.** A shared agy server starts its MCP servers once, outside your pane, so orchmcp can't tell which pane is yours. Plain `agy` is fine, also while such a server runs.
- **agy takes a model name it doesn't know without a word** and uses its default. `wait` shows the model that did the work.
- **Slash commands can't be injected.** Every job gets a fresh pane and session instead of `/new`, and follow-ups continue that session.
- **Waking the main agent submits a prompt to its pane.** If you're typing there at that moment, the two can mix. Set `[wake]` `enabled = false` to rely on `wait` only.
- **The list of changed files holds only changes made through an agent's edit tools,** not those made by shell commands.
- **Session records are the agents' own formats** and can change with a new version. If one does, set `record = false` under `[agents.<name>]` to have it report through a file instead.

## Development

```sh
git clone https://github.com/junhewk/herdr-orchmcp && cd herdr-orchmcp
bin/orchmcp setup && herdr plugin link .
python3 -m unittest tests.test_jobs tests.test_workers tests.test_machines
```

To release, set the same version in `herdr-plugin.toml` and `orchmcp/__init__.py` (a test compares them) and push to
`main`. `herdr plugin update` and the [herdr marketplace](https://herdr.dev/plugins/) both follow that branch.

Session state is kept in
`~/.local/state/orchmcp/`, one file per main-agent session, so a restarted server picks its jobs back up.

```
orchmcp/mcp.py       MCP server: tools, descriptions, compact output
orchmcp/jobs.py      job lifecycle, panes, briefs, wait, wake, state
orchmcp/workers.py   agy, Codex, Claude Code, pi, OpenCode, Hermes, and any other herdr agent as workers
orchmcp/prompt.py    reads the options of a prompt off the screen
orchmcp/machines.py  other machines: the SSH connection, and keeping our copies of their jobs current
orchmcp/host.py      `orchmcp host`: the other end of it
orchmcp/dsh.py       dsh-tui adapter: inject socket, session log, question keys
orchmcp/context.py   conversation digest, git diff, worktrees
orchmcp/herdr.py     herdr CLI wrapper
orchmcp/cli.py       orchmcp mcp | setup | machines | status | watch
orchmcp/setup.py     what `herdr plugin install` runs: the link, agy, Claude Code, Codex
orchmcp/_vendor/     tomli (MIT), to read TOML on Python 3.9 and 3.10
bin/orchmcp          launcher
herdr-plugin.toml    herdr plugin: the job-list pane
```

## License

[MIT](LICENSE)
