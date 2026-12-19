# orchd — one-page spec

## Goal

Let one coordinator (you, or a coding agent such as Claude Code) split a goal into tasks and have
**dsh-tui workers in visible herdr panes** carry them out, without typing a long orchestration
prompt each time. The protocol lives in the tool and in the per-dispatch brief, not in the prompt.
The model is Orca's orchestration (Run, Task, Dispatch, Message, Decision gate), ported to herdr.

## Non-goals (v1)

- No web UI, no daemon, no database. State is one JSON file per run.
- No headless workers. Every worker is an interactive dsh-tui you can watch or take over.
- No automatic merging of worker branches. Integration stays with the coordinator.
- No multi-machine scheduling. Workers run where the herdr server runs (jkworkstation);
  Macs attach as thin clients.

## Facts this design rests on (verified on herdr 0.9.5 + dsh-tui 0.21.3)

| Fact | Consequence |
|---|---|
| dsh-tui reports its own lifecycle to herdr (`agent: dsh-tui`, idle/working/blocked/done, `completion_seq`) | worker state and turn ends come from `herdr agent list`; no screen scraping |
| `herdr agent prompt` refuses reported agents (`not an active named agent`) | input goes in with `pane send-text` + `send-keys enter` |
| `agent rename` works on reported agents | workers get stable names (`<run>-w1`) |
| `/new` over send-text starts a fresh session; the name is kept | each task after the first starts with a clean context |
| herdr env (`HERDR_PANE_ID`, pane `--env`) reaches dsh-tui's bash tool | `orchd done/ask` know the caller's pane and run |
| dsh-tui's question tool shows as `blocked`; typed text + Enter answers it | a local prompt becomes an escalation the coordinator can answer |
| `~/.dsh-tui/model.json` (`gateway/qwen4-35b-a3b`) outranks the profile | plain `dsh-tui` runs qwen4; orchd only checks the screen |
| dsh-tui draws on the alternate screen | screen reads use `visible`, not scrollback |
| plugin `[[events]] on = "pane.agent_status_changed"` fires with `pane_id` + `agent_status` | the run advances on events |

## Data model (`<repo>/.orchd/run.json`)

- **Run**: name, objective, root, herdr workspace, coordinator pane and wake mode, auto-dispatch.
- **Task** `T1…`: title, spec, deps, optional pinned worker, status
  `pending | ready | dispatched | completed | failed | blocked | cancelled`, result, note.
- **Dispatch** `D1…`: one attempt of a task on one worker. Status
  `queued → sent → active → (asked | escalated | stalled) → succeeded | failed | stopped`.
  The dispatch ID fences completion authority.
- **Worker** `w1…`: pane, cwd (the checkout or its own worktree), state
  `starting | idle | busy | gone | released`, current dispatch, outbox.
- **Message** `M1…`: coordinator inbox. `worker_done`, `question`, `escalation`, `stalled`,
  `dispatch_failed`, `worker_failed`, `run_complete` (these wake the coordinator), `warning`.
- **Gate** `G1…`: a coordinator decision that blocks a task until resolved; first answer kept.

## Worker protocol

The dispatch prompt is one line pointing at `<cwd>/.orchd/dispatches/D3.md`. The brief holds the
objective, the task, the reports of its dependencies, gate decisions, earlier attempts and the
commands: `orchd ask` (then end the turn), `orchd escalate` (then end the turn), `orchd note`,
and exactly one `orchd done --dispatch D3 --outcome succeeded|failed --subject … --body …`.

## Engine (`tick`, idempotent, under a file lock)

1. Workers: `starting` → `idle` when herdr shows the agent ready (rename, model check);
   vanished agent → `gone`.
2. Dispatches: working → `active`; blocked at a local prompt → escalation; turn ended without a
   report → one nudge, then `stalled`; no activity after the prompt → press Enter once;
   worker gone → `failed`, task back to ready until 3 failures trip the breaker.
3. Tasks: ready when all deps are completed and no gate is open.
4. Deliver queued replies and messages to idle workers.
5. Auto-dispatch (if on): give ready tasks to idle workers, spawning up to N.
6. Send queued dispatches to idle workers (`/new` first for a reused worker).
7. Announce `run_complete` once per settled state.
8. Wake the coordinator (typed line when its agent is idle, or a notification).

`tick` runs from the herdr event hook, the board, `check --wait`, and after every CLI call.

## Done when (met on 2026-12-19)

- A 3-task DAG (two parallel tasks, one dependent) ran on two qwen4 workers with auto-dispatch;
  every task reported through `orchd done`; the dependent task's brief carried both reports;
  the resulting tests passed. A woken dsh-tui coordinator ran `check` and closed out the run.
- A hook-driven run (no polling loop) handled a worker question → coordinator reply → worker
  implemented the answer, and a gate that held a task until it was resolved.
