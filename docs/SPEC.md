# orchmcp v0.7 — one-page spec

## Goal

A main agent (Claude Code or Codex) hands self-contained tasks to other coding agents in visible herdr
panes, as workers, planners or reviewers, from inside its own turn, through MCP tools. Context goes to workers and reports come
back without the main agent spending tokens on transport. That means no relaying of files or
results, no screen reading, and no CLI output to parse.

## Non-goals

- No headless workers: every worker is an interactive session you can watch or take over.
- No scheduler: the main agent decides what runs, or asks a planner. `after` covers ordering between jobs.
- No nesting: orchmcp has no tools inside its own workers (`ORCHMCP_JOB`; for Codex passed with `-c`, as it hides the environment).
- No answering prompts that are the user's (trust, permissions).
- No automatic merging of `isolate` worktrees.
- No copying of files between machines: that is git's job.

## Facts this rests on (verified 2026-12-19, herdr 0.9.5, dsh-tui 0.21.3, dsh-core 0.3.0-rc.2)

| Fact | Consequence |
|---|---|
| herdr `agent prompt` refuses self-reported agents (dsh-tui) | Prompts to workers go through dsh-tui's inject socket |
| dsh-tui serves `~/.dsh-tui/inject/<session>.sock` (prompt.append, prompt.submit) and lists pid/session/cwd/socket in `servers.json` | Follow-ups are submitted into the visible session; pane → session via pane pids |
| The inject socket ignores the home screen and runs no slash commands | Each job starts with `dsh-tui -- "<brief>"`; there is no `/new` |
| The session log `session.v4.jsonl.zstd` is written per event and readable live | Completion = `turn/end`; final answer = the last assistant text of the turn; files = edit/write/apply_patch calls |
| Questions are `ask_user_question` tool calls with structured options; herdr shows `blocked` | Questions reach the main agent with their options. Answers are keys in the dialog: arrows for an option, the custom row for free text. Typed text on an option row is recorded as that option plus the text, so it isn't used |
| dsh asks listeners of `user-questions/request` in turn, all with the same request object | The dsh-orchmcp plugin adds an abort signal, lets the dialog open, and races it against its socket. When orchmcp wins, the dialog closes and the answer is recorded natively |
| dsh-tui's "never ask for approval" policy line makes small models think questions are banned | The brief states that questions are still allowed |
| herdr `agent prompt` works on Claude/Codex panes; Claude Code exports `CLAUDE_CODE_SESSION_ID` and `HERDR_PANE_ID` to MCP servers | Wake by prompt; the conversation digest comes from `~/.claude/projects/*/<session>.jsonl` |
| Codex (0.177.4) strips `HERDR_*` from MCP servers unless `env_vars` lists them, names itself in `initialize`, and sends its session id as `_meta.threadId` with each tool call | The session id arrives late: it is used for the digest (`~/.codex/sessions/**/rollout-*-<id>.jsonl`), never for the state file, which is named after the pane |

## Agents (`workers.py`; checked live 2026-12-19)

| Agent | Session found by | End of turn | Interrupt |
|---|---|---|---|
| Claude Code 2.1.353 | `--session-id` we choose | `turn_duration` row; an answer row counts once herdr shows it idle | esc |
| Codex 0.177.4 | job marker in the rollout's first user message | `task_complete`, `turn_aborted` | esc |
| pi 1.10.0 | `--session-id` we choose | `stopReason` other than `toolUse` | esc |
| OpenCode 1.19.6 | marker in `opencode.db`, top-level session | `finish` other than `tool-calls`, or an error | esc twice |
| Hermes 1.0.4 | marker in `state.db` | `finish_reason` other than `tool_calls` | ctrl+c |
| any other herdr kind | none: `herdr agent start`, then a prompt | its report file exists and herdr shows it idle | esc |

- Follow-ups go through `herdr agent prompt`.
- The marker is `orchmcp job <id> <uuid>`, in the first line of the brief.
- Herdr shows Hermes idle while it works, so its state never ends a turn there. An interrupted turn that nobody recorded ends after 8 s of idle.
- A report-file agent that is idle with an unchanged screen for 45 s and no report fails the job.
- A turn that ended in an error while herdr still shows the agent working is being retried: keep waiting.
- No agent is the default unless the user sets one (`[worker]` `agent`) or only one is installed; otherwise `delegate` without `agent` fails and lists the installed ones.
- `agent`, `model` and `effort` come from the call, then the role, then `[agents.<name>]`. A role's model is not used when the call names another agent.

## Other machines (`machines.py`, `host.py`)

The requester's Manager keeps the job list, the order (`after`) and the wake-up. A job with `machine` runs in a second
Manager on that machine, started as `ssh <target> orchmcp host`; here it is only a copy.

- **Why a second Manager, not `herdr --machine`:** herdr forwards pane commands, but session records, inject sockets and worktrees are files there, and the worker has to be followed while the connection is down.
- **Which machines:** those saved in herdr (`herdr machine list --json`: label, target, session), plus `[machines.*]`. The model can't reach any other host.
- **Protocol:** one JSON line per request, one per answer, strictly in turn: `hello` (protocol number, session key), `check`, `delegate`, `poll`, `reply`, `cancel`, `close`, `result`. Lines that aren't answers (login messages) are skipped.
- **`check` before anything is created:** unreachable, no such folder, agent not installed: `delegate` fails at once and says why.
- **Same handle on both sides.** The session there is `<requester session>@<id of this machine>`, so requesters can't see each other's jobs. The id is stored, as macOS changes its hostname.
- **`delegate` can be repeated:** a job has a uuid, so if only the answer got lost it isn't started twice. A job that may have arrived is never given up: once there is contact it is adopted, or closed there if it was cancelled here meanwhile.
- **`reply` can be repeated:** a token marks the same reply sent again after a lost answer.
- **Reports are counted** (`news`), and a collected one is acknowledged by its number: two questions in one turn look alike otherwise.
- **A worker is written down before it is started,** and a host finishes that step before it ends.
- **One host per session:** it holds a file lock. A new connection ends a host left over from a broken one. A host that hears nothing for 120 s ends itself.
- **Pace:** `poll` every 1.5 s while a job runs there, else every 10 s, and no connection at all when nothing is open. It carries only jobs that changed, and which results were collected, so that panes there can be reused.
- **PATH:** SSH gives a bare one, so the host asks the user's shell for the one it has in a pane.
- **Roles** (instructions, read-only, which agent) come from the requester's settings; agents, their arguments and `max_live` from the machine that runs the job.
- **Locks:** a Link's before a Manager's, never the other way round.

## Data model

One Manager per MCP server process (= one requester session). Its state is saved in
`~/.local/state/orchmcp/sessions/<session>.json`, and a restarted server reloads it.

Job: `id` (w1…), `uid`, `agent`, `role`, `read_only`, `model`, `effort`, `task`, `context`, `files`, `after`, `cwd`, `branch?`, `status`, `pane`, `tab`,
`session`, `machine?`, `via?`, `offered`, `sent`, `away?`, `drop`, `news`, `unseen`, `record?`, `socket?`, `answer_socket?`, `reports?`, `target` (the turn being awaited), `result` {turn, final, reason, model, files,
tool_calls, seconds}, `question` {call, questions}, `delivered`, `error`, `brief`.

Status: `queued → starting → working ⇄ question → done → (reply) working … → closed`. `starting` and
`working` become `blocked` while the agent shows a prompt for the user. A job can also end `failed`
(start timeout, pane closed, worker exited, dependency failed, or its turn ended in an error or with
`FAILED:`, after which `reply`, or the user in the pane, can continue it) or `cancelled`. Cancelling a
job that is still starting closes its pane.

## The worker plugin

If dsh-orchmcp is installed in the dsh-tui profile, dsh-tui loads it by itself. Otherwise, with a checkout
(`plugin` under `[agents.dsh]`), a worker starts as `dsh-tui --patch ~/.local/state/orchmcp/dsh-orchmcp.yml -- …`. Either
way the worker gets `ORCHMCP_SOCKET`, a path of its own, without which the plugin does nothing. `reply`
sends the answer there, and the monitor reads the session's events from it, each time only what is
new. The protocol is in the plugin's README.

Events: they have the log file's shape, so both sources go through the same parser. If the session
isn't live, read the log this time; if the plugin is unreachable or too old, read the log from then on.

Answers:

- **Plugin unreachable, or it can't help** (no socket, other protocol version, `unsupported`): type the answer into the dialog.
- **Plugin refuses, or doesn't reply:** never type, because the dialog may be gone and the keys would land elsewhere. If the log shows an answer, report that one; otherwise `reply` fails and the question stays.
- The socket file is deleted when the pane closes: that kills dsh before the plugin can do it.

## Install

`herdr plugin install` runs `orchmcp setup` as its build step. Herdr builds every update in a new
directory and later deletes the old one, so the agents are registered with `~/.local/bin/orchmcp`, a
link that setup moves. Setup adds what is missing and changes nothing else: an existing `orchmcp`
registration or a file of that name that isn't ours stays as it is.

## Monitor (every 1.5 s, while any job is open)

1. **starting:** find the worker's session (dsh-tui: match pane pids to an inject record, giving the session and socket). Rename the pane `orchmcp-<id>`. Fail after `start_timeout_s`.
2. **pane or agent gone for more than 6 s:** the job fails, with the screen tail when the worker exited.
3. **Fold the session record into turns:**
   - a pending question, or a final message that starts with `QUESTION:`, becomes `question`;
   - an ended turn at or after `target` becomes `done` with its result (`cancelled` if an interrupt was requested);
   - a new turn started by hand in a done pane becomes `working` again.
4. **queued:** start the job once its dependencies are done and fewer than `max_live` panes are open. If no slot is free, first close the oldest collected job's pane.
5. **wake:** wait `delay_s` after the first new result. Then, if nobody is in `wait` and the requester pane is idle, `agent prompt` it once per set of results. A requester that isn't an agent gets a herdr notification instead.

## Done when (met 2026-12-19)

- From a real Claude Code session in herdr: `delegate` → the agent ends its turn → the worker finishes → orchmcp wakes it → `wait` → a correct one-line summary.
- Scripted MCP client: parallel jobs, `after` handoff of a report into the next brief, a follow-up turn in the same session, `result part=turn`, and two questions in one dialog (an option and free text) recorded correctly.
- v0.3: the same with the plugin: a multi-select answer recorded as options, and a late `reply` after a hand answer reported as such.
- v0.4: a job run from the plugin's events alone folds to the same turns as the log; a `codex exec` session delegates, and the worker answers from the conversation digest.
- Install: the real `herdr plugin install`, `update` and `dsh plugin add` in empty homes, then a live worker on the installed plugin.
- v0.5, per agent (Claude Code, Codex, pi, OpenCode, Hermes, report file): task, follow-up, question, answer, cancel, continue. Reviewers of four agents could not write. An OpenCode planner, pi worker and Codex reviewer ran in a row through `after`.
- v0.5: a Claude Code reviewer, started through orchmcp, reviewed the change itself; its ten findings are fixed and tested. In v0.6 another one found eight; the same.
- v0.5.1: the same on Python 3.9, which macOS ships.
- v0.6, from one Linux machine to another over real SSH: a Codex job there, its report used by a local dsh job, a follow-up through a killed connection, a result collected by a restarted requester, cancel, close, and Claude Code stopping at its trust prompt there. Not yet run from or to a Mac.
- v0.7: no built-in default agent.
- 112 unit tests: `python3 -m unittest tests.test_jobs tests.test_workers tests.test_machines`.
