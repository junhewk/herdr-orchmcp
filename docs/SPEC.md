# orchmcp v0.4 — one-page spec

## Goal

A main agent (Claude Code or Codex) hands self-contained tasks to local dsh-tui workers in visible
herdr panes, from inside its own turn, through MCP tools. Context goes to workers and reports come
back without the main agent spending tokens on transport. That means no relaying of files or
results, no screen reading, and no CLI output to parse.

## Non-goals

- No headless workers: every worker is an interactive dsh-tui you can watch or take over.
- No task planner: the main agent plans. `after` covers ordering between jobs.
- No automatic merging of `isolate` worktrees.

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

## Data model

One Manager per MCP server process (= one requester session). Its state is saved in
`~/.local/state/orchmcp/sessions/<session>.json`, and a restarted server reloads it.

Job: `id` (w1…), `task`, `context`, `files`, `after`, `cwd`, `branch?`, `status`, `pane`, `tab`,
`session`, `socket`, `answer_socket?`, `target` (the turn being awaited), `result` {turn, final, reason, model, files,
tool_calls, seconds}, `question` {call, questions}, `delivered`, `error`, `brief`.

Status: `queued → starting → working ⇄ question → done → (reply) working … → closed`. A job can
also end `failed` (start timeout, pane closed, worker exited, dependency failed) or `cancelled`.

## The worker plugin

If dsh-orchmcp is installed in the dsh-tui profile, dsh-tui loads it by itself. Otherwise, with a checkout
(`worker.plugin`), a worker starts as `dsh-tui --patch ~/.local/state/orchmcp/dsh-orchmcp.yml -- …`. Either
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

1. **starting:** match pane pids to an inject record, giving the session and socket. Rename the pane `orchmcp-<id>`. Fail after `start_timeout_s`.
2. **pane or agent gone for more than 6 s:** the job fails, with the screen tail when the worker exited.
3. **Fold the session events (plugin, or log file) into turns:**
   - a pending question becomes `question`;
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
- 52 unit tests: `python3 -m unittest tests.test_jobs`.
