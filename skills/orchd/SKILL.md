---
name: orchd
description: >-
  Run work in dsh-tui worker agents (qwen4-35b-a3b) in visible herdr panes and get the results
  back, Orca-style: a run with an objective, a task DAG, one dispatch per attempt, a coordinator
  inbox, worker questions and decision gates. Use when the user asks to orchestrate, fan out,
  parallelize or delegate work to orchd, dsh-tui or qwen workers, or invokes /orchd. Requires
  herdr (HERDR_ENV=1) and `orchd` on PATH.
---

# orchd coordinator

You are the coordinator. Workers are dsh-tui agents in herdr panes; the user can watch them and
type into them. Workers report back through `orchd`; you never need to read their screens to know
what happened.

## Loop

1. In the repository root:
   `orchd run-create --objective "<goal>" --workers <N>`
   N = how many workers run in parallel (1–4). Omit `--workers` to start every task yourself.
   Add `--worktree new` when workers would edit the same files at the same time.
2. Split the goal into tasks. One task = one deliverable a small model can finish in one turn.
   Be explicit: name the files and functions, the acceptance criteria, and the command that
   verifies the work. Put each spec in a file and pass `--spec-file`:
   `orchd task-create --title "<title>" --spec-file <file> [--deps T1,T2]`
   A task starts only when every task in `--deps` is completed; their reports are copied into
   its brief, so a dependent task can build on what earlier workers found.
3. A decision that must be made before a task starts:
   `orchd gate-create --task T3 --question "<question>" --options a,b`
   `orchd gate-resolve G1 --resolution a` (the answer is added to the task's brief).
4. End your turn. orchd types a one-line wake into your pane when a worker reports, asks,
   stalls or fails, or when the run settles. Or block instead: `orchd check --wait --timeout 900`.
5. On every wake run the `orchd ... check` command it names. It prints every new message,
   marks it read, and ends with a `Next:` line. Handle every message:
   - `worker_done`: read the summary; verify claims that matter (run the tests, read the diff).
   - `question`: `orchd reply M7 --body "<answer>"`
   - `escalation` or `stalled`: `orchd reply M8 --body "<guidance>"`, or stop and retry:
     `orchd worker-stop D3`, then
     `orchd worker-start --task T3 --retry-of D3 --note "<what to do differently>"`
   - `dispatch_failed`: the worker exited. Retry as above. After 3 failed dispatches the task
     fails for good (circuit breaker): report it to the user instead of retrying.
   - `run_complete`: review the result, then `orchd worker-release --idle`.
6. Without auto-dispatch, start ready tasks yourself:
   `orchd worker-start --task T1` (new worker pane) or
   `orchd dispatch --task T2 --to w1` (reuse an idle worker; it gets a fresh session).

`orchd status` shows tasks, workers, gates and the next step. `orchd worker-read w1` prints a
worker's screen. `orchd send --to w1 --body "..."` messages a worker (`@all`, `@idle` work too).

## Rules

- Do not type into worker panes yourself (no `herdr pane send-text`); use `reply` and `send`.
- `orchd done`, `ask`, `escalate` and `note` are worker commands. Do not run them.
- Do not close panes orchd did not create; `orchd worker-release` closes only orchd's workers.
- Workers sharing a checkout (the default) must not edit the same file at the same time:
  order such tasks with `--deps`, or use `--worktree new` and merge the
  `orchd/<run>/<worker>` branches yourself.
- Keep tasks small. If a worker stalls twice on the same task, split the task.
