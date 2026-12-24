# orchmcp v0.7.6 — one-page spec

## Goal

A main agent (agy, Claude Code or Codex) hands self-contained tasks to other coding agents in visible herdr
panes, as workers, planners or reviewers, from inside its own turn, through MCP tools. Context goes to workers and reports come
back without the main agent spending tokens on transport. That means no relaying of files or
results, no screen reading, and no CLI output to parse.

## Non-goals

- No headless workers: every worker is an interactive session you can watch or take over.
- No scheduler: the main agent decides what runs, or asks a planner. `after` covers ordering between jobs.
- No nesting. The MCP server refuses tool calls from workers marked with `ORCHMCP_JOB`.
- No push to split work. The main agent does the work and calls others for a review or a local model (decided 2026-12-24, see "Why one call").
- No deciding prompts that are the user's (trust, permissions). `answer_prompt` only passes on what the user chose.
- No automatic merging of `isolate` worktrees.
- No copying of files between machines: that is git's job.

## Facts this rests on (herdr 0.9.5, dsh-tui 0.21.3, dsh-core 0.3.0-rc.2)

| Fact | Consequence |
|---|---|
| herdr `agent prompt` refuses self-reported agents (dsh-tui) | Prompts to workers go through dsh-tui's inject socket |
| dsh-tui serves `~/.dsh-tui/inject/<session>.sock` (prompt.append, prompt.submit) and lists pid/session/cwd/socket in `servers.json` | Follow-ups are submitted into the visible session; pane → session via pane pids |
| The inject socket ignores the home screen and runs no slash commands | Each job starts with `dsh-tui -- "<brief>"`; there is no `/new` |
| The session log `session.v4.jsonl.zstd` is written per event and readable live | Completion = `turn/end`; final answer = the last assistant text of the turn; files = edit/write/apply_patch calls |
| Questions are `ask_user_question` tool calls with structured options; herdr shows `blocked` | Questions reach the main agent with their options. Answers are keys in the dialog: arrows for an option, the custom row for free text. Typed text on an option row is recorded as that option plus the text, so it isn't used |
| agy (1.6.1) marks the selected option with a plain `>` and wraps long options back to the first column | `>` counts only above agy's `↑/↓ Navigate` line, and its numbered options must count up from 1; `same` keeps every other `>`, as in `cat a > b`. It compares the whole screen, as agy wraps a long `───` line of a command to the first column, where it looks like the edge of the prompt. Only what agents animate is ignored: agy's status bar, a blinking `●`, counters above the prompt |
| agy names itself `antigravity-client` and sends `antigravity.google/root_conversation_id` or `antigravity.google/conversation_id` in `_meta` | The conversation ID locates the transcript. A dedicated MCP process gets the pane from its environment |
| `agy --server` can start MCP outside the requesting pane | orchmcp takes the folder from `cwd` or the transcript when available, then resolves the pane and workspace through `herdr agent list` by session ID, folder or the sole agy pane |
| agy stops an MCP call after 180 s unless the server's entry has `timeoutSeconds`, which `agy mcp add` can't write | Setup edits `~/.gemini/config/mcp_config.json` itself |
| agy's `--mode plan` can edit files. `permissions.deny` `write_file(*)` blocks its edit tools | Planner and reviewer get that rule through `--settings`. The shell stays on |
| agy's `--mode accept-edits` asks before every command | Workers default to `--mode auto --no-server` |
| In a narrow pane agy's prompts wrap, and herdr's rules for them no longer match: it reports agy as idle | When herdr calls agy idle, orchmcp looks for agy's `↑/↓ Navigate` line itself, and a worker showing it is `blocked`. Text goes into an agy pane (wake-up, follow-up) only while its input box is on the screen, as Enter in a prompt would answer it |
| Claude Code and Codex mark the selected option with `❯` or `›`. Claude Code's folder prompt has no numbers and starts on "No, exit"; Codex's have numbers | `answer_prompt` takes an option's whole text, or the number shown. It moves the cursor, and presses Enter only once the screen shows it there. If the screen isn't the one the requester was shown, nothing is sent |
| dsh keeps the default model in a profile. The `dsh-tui` launcher only opens its own; `dsh --profile <name>` opens any | For dsh, `model` is a profile that has dsh-tui's bundle. A job with one starts as `dsh --profile <name> -- "<brief>"` |
| dsh-tui's "never ask for approval" policy line makes small models think questions are banned | The brief states that questions are still allowed |
| herdr `agent prompt` works on Claude/Codex panes; Claude Code exports `CLAUDE_CODE_SESSION_ID` and `HERDR_PANE_ID` to MCP servers | Wake by prompt; the conversation digest comes from `~/.claude/projects/*/<session>.jsonl` |
| Codex (0.177.4) strips `HERDR_*` from MCP servers unless `env_vars` lists them, names itself in `initialize`, and sends its session id as `_meta.threadId` with each tool call | The session id arrives late: it is used for the digest (`~/.codex/sessions/**/rollout-*-<id>.jsonl`), never for the state file, which is named after the pane |

## Agents (`workers.py`; checked live 2026-12-19, agy 2026-12-20)

| Agent | Session found by | End of turn | Interrupt |
|---|---|---|---|
| agy 1.6.1 | marker in the first row of `brain/<id>/.system_generated/logs/transcript_full.jsonl` | an answer row without tool calls counts once herdr shows it idle; `ERROR_MESSAGE`, `CANCELED` | esc |
| Claude Code 2.1.353 | `--session-id` we choose | `turn_duration` row; an answer row counts once herdr shows it idle | esc |
| Codex 0.177.4 | job marker in the rollout's first user message | `task_complete`, `turn_aborted` | esc |
| pi 1.10.0 | `--session-id` we choose | `stopReason` other than `toolUse` | esc |
| OpenCode 1.19.6 | marker in `opencode.db`, top-level session | `finish` other than `tool-calls`, or an error | esc twice |
| Hermes 1.0.4 | marker in `state.db` | `finish_reason` other than `tool_calls` | ctrl+c |
| any other herdr kind | none: `herdr agent start`, then a prompt | its report file exists and herdr shows it idle | esc |

- Follow-ups go through `herdr agent prompt`.
- The marker is `orchmcp job <id> <uuid>`, in the first line of the brief.
- agy can end its turn while a command still runs in the background, and goes on by itself when that ends. Such an answer doesn't count until the next one, or until nothing was written for 10 minutes. The record shows it: a `RUNNING` row with a task id, then `Task id "…" finished` (agy answers again) or `was canceled` (it doesn't).
- Herdr shows Hermes idle while it works, so its state never ends a turn there. An interrupted turn that nobody recorded ends after 8 s of idle.
- A report-file agent that is idle with an unchanged screen for 45 s and no report fails the job.
- A turn that ended in an error while herdr still shows the agent working is being retried: keep waiting.
- agy workers get a private `0600` settings file next to the brief by default. It merges permission rules and denies `mcp(orchmcp/*)`, `ask_question(*)`, `invoke_subagent(*)`, `run_workflow(*)` and `swarm(*)`.
- Claude Code workers disallow `AskUserQuestion`, `EnterPlanMode` and `Agent` by default. Codex workers disable the registered `orchmcp` MCP server with `-c mcp_servers.orchmcp.enabled=false`.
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

## Tools

MCP schemas and briefs are compact. With `[worker]` `lean = true`, the brief asks for targeted reads and
checks and a report without preambles. `files` accepts `path:start-end` hints. A cut patch gets a `git diff --stat`
header. Conversation digests are opt-in (`share_conversation = false`).

- `delegate` waits up to 1500 s, returns the report and closes the finished pane. `auto_close=false` keeps it open. `wait=false` returns a handle at once, for jobs side by side; the pane then stays open unless `auto_close=true`.
- **Reviews happen once.** The `reviewer` role is told so, and to report only what breaks. Its report ends with a `next:` line: fix it yourself, no second review unless the fix is large.
- `delegate`, `reply` and a `wait` with jobs still open end with a `next:` line (after Orca's receipts): go on with your own work, then end the turn, or `wait` if nothing can wake the requester. `timeout_s=0` only looks.
- `reuse="auto"` sends a short follow-up brief to the latest eligible worker or starts one if none
  qualifies. A handle selects a specific worker. Reuse needs an open, collected worker with matching
  agent, role, model, effort, folder and machine. Workers in `isolate` worktrees or with open `after`
  dependents are ineligible. Reviewer jobs and calls with `isolate` or `after` need fresh workers.
  `[worker]` `max_reuses` defaults to 3.
- `wait(close=true)` closes finished panes as it collects them. The default timeout is 600 s, capped at 1500 s: Claude Code aborts a call after 1800 s without an answer or progress. If the client sends a `progressToken`, a waiting call reports progress every 30 s. A cancelled wait ends without marking reports as delivered. Reports, `after` results, diffs and blocked screens are passed on whole. `chars`, `result_chars`, `dependency_chars` and `diff_chars` are caps only if the user sets them.

- `wait(all=true)` returns early if the rest is queued and finished, uncollected workers hold every pane.
- `isolate` worktrees are put in the repository's main folder even if `cwd` is a worktree itself, and start from the commit of `cwd`.

## Why one call

Measured on 2026-12-24 in one real project (35 hours, 117 jobs): 36 jobs built something, 43 reviewed and 36 fixed what reviews found. On average 1.6
workers ran at once, and the main agent waited about 6 hours. One feature took 37 minutes to build and about 90 more in review rounds. A role
that coordinated workers (`lead`) was built and dropped the same day: with six workers it used 2.2 times the tokens of one worker on the same task.

## Short sessions

Every model request carries the whole session, so its cost grows with the steps before it. A job is therefore not one session.

- **Lean start:** `lean_args` are added unless the job has `full_tools`. In an empty folder, Claude Code 2.1.357 starts with 7.0k tokens instead of 27.8k.
- **Steps:** requests to the model, counted by message id in Claude's transcript (a message is one row per block). At every multiple of `max_steps`, `HAND_OVER` is typed into the working pane. Claude Code takes it between two tool calls, in the same turn (verified).
- **Handover:** a turn that ends with `HANDOVER:` closes the pane. A new session (`sid`) starts in the same `cwd`, with the first brief plus only the latest handover (`<job>-s<n>.md`). Handle, `uid`, branch and `after` stay; files, calls, seconds and tokens add up. Earlier handovers aren't passed on: each has to be complete.
- **Brake:** after `[worker]` `max_sessions` the job ends `failed` with the last handover as its message.
- **Follow-ups:** `reply` to a `done` job whose session has reached `max_steps` starts a fresh session with the brief, the last report and the message. Such a worker isn't eligible for `reuse`. Questions are always answered in the session that asked.
- Only agents with `counts_steps` (Claude) do this. Another needs a record that tells steps apart, and has to take a message mid-turn.

## Reports

A report is never cut unless the user sets a cap. The worker itself writes the short part, so it is complete. `split_report` takes what is below a
`DETAILS:` line to `<job>-details-<session>.<turn>.md` next to the briefs. The requester, and jobs that name it in `after` on this machine, get the short part and the path;
`result` has all of it. Without the line, or without text above it, the report is passed on whole.

## Panes

`[worker]` `place = "here"`: the first worker splits the requester's pane, later ones the largest pane of a worker, to the right if both halves keep 70
columns, else down if they keep 16 rows. Without room, or beyond `per_tab`, they go to a `<label> workers` tab. The label is the requester's folder. Herdr's agent
name is `<label>-<job>`, with the session's tag in between if another requester in the same folder has taken it.

## Data model

An MCP server normally has one Manager. An agy MCP process without a pane ID has one Manager per
conversation, keyed by the root conversation ID when available. Each Manager saves state in
`~/.local/state/orchmcp/sessions/<session>.json`, and a restarted server reloads it.

Job fields include `id` (w1…), `uid`, `agent`, `role`, `read_only`, `model`, `effort`, `task`, `context`,
`files`, `after`, `cwd`, `isolate`, `branch?`, `diff?`, `share_conversation`, `auto_close`, `reuses`,
`status`, `pane`, `tab`, `session`, `machine?`, `via?`, `offered`, `sent`, `away?`, `drop`, `news`,
`unseen`, `record?`, `socket?`, `reports?`, `target` (the turn being awaited), `result` {turn, final,
reason, model, files, tool_calls, seconds, tokens?}, `question` {call, questions}, `delivered`, `error`, `brief`.

When session records report usage, `result.tokens` holds `input`, `cached`, `output` and `total`
(input plus output) for the reported turn range. `wait` shows the job's token total. `orchmcp status`
and `watch` show token counts per job and sum the latest results for each requester session,
including a cached subtotal when recorded.

Status follows `queued → starting → working ⇄ question → done → (reply or reuse) working … → closed`. `starting` and
`working` become `blocked` while the agent shows a prompt for the user. A job can also end `failed`
(start timeout, pane closed, worker exited, dependency failed, or its turn ended in an error or with
`FAILED:`, after which `reply`, or the user in the pane, can continue it) or `cancelled`. Cancelling a
job that is still starting closes its pane.

## Install

`herdr plugin install` runs `orchmcp setup` as its build step. Herdr builds every update in a new
directory and later deletes the old one, so agy, Claude Code and Codex are registered with `~/.local/bin/orchmcp`, a
link that setup moves.

Setup installs the managed `~/.gemini/config/skills/orchmcp/SKILL.md` for agy to load the short tool
reference when needed. In `~/.gemini/antigravity-cli/settings.json` it adds `mcp(orchmcp/*)` to `allow`
and `mcp(orchmcp/answer_prompt)` to `ask`. Existing orchmcp deny rules take precedence.

## Monitor (every 1.5 s, while any job is open)

1. **starting:** find the worker's session (dsh-tui: match pane pids to an inject record, giving the session and socket). Rename the pane `orchmcp-<id>`. Fail after `start_timeout_s`.
2. **pane or agent gone for more than 6 s:** the job fails, with the screen tail when the worker exited.
3. **Fold the session record into turns:**
   - a pending question, or a final message that starts with `QUESTION:`, becomes `question`;
   - an ended turn at or after `target` becomes `done` with its result (`cancelled` if an interrupt was requested);
   - a new turn started by hand in a done pane becomes `working` again.
4. **queued:** start the job once its dependencies are done and fewer than `max_live` panes are open. If no slot is free, first close the oldest collected job's pane.
5. **wake:** wait `delay_s` after the first new result. Then, if the requester pane is idle, `agent prompt` it once per set of results. Jobs that an open `wait` will report are left out; the others are not held back by it. A requester that isn't an agent gets a herdr notification instead.

## Done when (met 2026-12-19)

- From a real Claude Code session in herdr: `delegate` → the agent ends its turn → the worker finishes → orchmcp wakes it → `wait` → a correct one-line summary.
- Scripted MCP client: parallel jobs, `after` handoff of a report into the next brief, a follow-up turn in the same session, `result part=turn`, and two questions in one dialog (an option and free text) recorded correctly.
- v0.4: a `codex exec` session delegates, and the worker answers from the conversation digest.
- Install: the real `herdr plugin install`, and `update` in empty homes.
- v0.5, per agent (Claude Code, Codex, pi, OpenCode, Hermes, report file): task, follow-up, question, answer, cancel, continue. Reviewers of four agents could not write. An OpenCode planner, pi worker and Codex reviewer ran in a row through `after`.
- v0.5: a Claude Code reviewer, started through orchmcp, reviewed the change itself; its ten findings are fixed and tested. In v0.6 another one found eight; the same.
- v0.5.1: the same on Python 3.9, which macOS ships.
- v0.6, from one Linux machine to another over real SSH: a Codex job there, its report used by a local dsh job, a follow-up through a killed connection, a result collected by a restarted requester, cancel, close, and Claude Code stopping at its trust prompt there.
- v0.7: no built-in default agent.
- v0.7.1: for dsh, `model` chooses the profile; machines tell each other which they have. The dsh plugin of v0.3 (dsh-orchmcp) is gone: typed answers and the session log do. Run on a Mac (macOS 27, Python 3.9.6): the unit tests, jobs there with Claude Code, Codex and Hermes, and dsh jobs on a Linux machine with a profile, a question answered by typing, and a follow-up.
- v0.7.2: `answer_prompt`. Claude Code's folder prompt accepted on Linux, on a Mac, and from the Mac on the Linux machine, and declined on Linux; a command allowed in Claude Code and in Codex.
- v0.7.3 (2026-12-20): agy 1.6.1. As main agent: it delegates, is woken, collects, its digest reaches the worker, one `wait` lasts 3 min 20 s, and a wake-up leaves a permission prompt it shows untouched. As worker: task with a background command, follow-up, question, answer, cancel, continue, a declined command. Planner and reviewer could not edit. Folder prompt declined in a wide and in a narrow pane. Setup registers it in an empty config file, and agy keeps the entry. With it, `answer_prompt` again in Claude Code, whose hint line changes with the option, and in Codex: a command declined in each.
- v0.7.4 (2026-12-20): token-efficient MCP schemas, briefs and caps, single-call `delegate(wait, auto_close, reuse)` and `wait(close)`, per-job/session token accounting, worker guardrails (Codex disables `orchmcp` MCP; agy runs `--no-server` with private 0600 settings; Claude disallows `Agent`), and full agy orchestration (`agy --server` per-conversation isolation + `herdr agent list` pane/workspace resolution, managed agy skill, safe permission setup).
- v0.7.5 (2026-12-22): messages between agents are passed on whole: reports, `after` results, diffs, blocked and failure screens, digest messages. Caps apply only if the user sets them. A follow-up over 100 kB is handed over as a file. Unit tests only.
- v0.7.6 (2026-12-23): `wait` is capped at 1500 s, reports progress and can be cancelled without losing a report. Live with Claude Code 2.1.357 at a 10 s idle limit and a stand-in for the wait: a silent 30 s wait is aborted, a 50 s wait with progress returns. Cancellation: unit tests only.
- v0.7.7 (2026-12-23): faster delegation. In a 33-hour session, 1.8 workers ran on average while any did, though 4 fit: the requester started one, then sat in `wait`. New: `next:` lines, instructions to run work in parallel, wake-ups not silenced by a `wait` for another job, and `timeout_s=0` (it waited 600 s). Unit tests only; the speed-up is not measured yet.
- v0.7.8 (2026-12-24): one call instead of orchestration (see "Why one call"). `delegate` waits and closes the pane, reviews happen once, workers open in the requester's tab, `DETAILS:` files, short sessions for Claude workers, `effort` per model. Live: a local dsh model wrote tests in 72 s and compared a config in 48 s, its details went to a file and its panes closed; a Codex review of this change took 489 s and made 11 findings, 8 of them fixed (unit tests only). A handover to a fresh Claude session ran live with a limit of 4 steps.
- 285 unit tests: `python3 -m unittest tests.test_jobs tests.test_workers tests.test_machines tests.test_herdr`.
