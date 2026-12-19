# orchd

Orca-style orchestration for herdr. A coordinator (you, or an agent such as Claude Code) defines a
run and a task DAG; dsh-tui workers in visible herdr panes carry out the tasks and report back
through a small CLI. The protocol lives in the tool and in a brief written for each dispatch, so
the coordinator's prompt stays short.

- Python 3.11+ standard library only. No daemon, no database: one JSON file per run.
- Workers are interactive dsh-tui sessions you can watch, type into, or take over.
- Event-driven: a herdr plugin hook advances the run whenever a worker or the coordinator changes
  state.

## Install (on the machine that runs the herdr server)

```sh
ln -s "$PWD/bin/orchd" ~/.local/bin/orchd          # workers call `orchd` by name
herdr plugin link "$PWD"                            # event hook + board pane + actions
ln -s "$PWD/skills/orchd" ~/.claude/skills/orchd    # optional: coordinator skill for Claude Code
cp examples/config.toml ~/.config/orchd/config.toml # optional
```

Optional key binding for the board, in `~/.config/herdr/config.toml`:

```toml
[[keys.command]]
key = "prefix+o"
type = "plugin_action"
command = "orchd.board"
description = "orchd board"
```

From a Mac, attach to the workstation's herdr (`herdr --remote <workstation>`); the plugin, the
workers and the model all run there.

## Use

```sh
cd ~/code/project
orchd run-create --objective "Make calc.py a correct, tested module" --workers 2
orchd task-create --title "Fix add()" --spec "add(a, b) returns a - b; make it a + b."
orchd task-create --title "Add mul()" --spec "Add mul(a, b) returning a * b."
orchd task-create --title "Unit tests" --deps T1,T2 --spec-file tests-spec.md
orchd check --wait          # or end your turn: orchd types a wake line into your pane
```

With `--workers N`, orchd opens up to N dsh-tui panes in an `orchd <run>` tab as ready tasks
appear, and gives each worker its next task with a fresh session (`/new`). Without it, start
tasks yourself with `orchd worker-start --task T1` or `orchd dispatch --task T1 --to w1`.

The board (`orchd board`, or the `orchd: open board` herdr action) shows tasks, workers, gates and
the inbox. Keys: `⏎` focus the worker, `v` view task, result, messages and screen, `r` reply,
`s` send, `R` retry, `x` stop, `c` cancel, `g` gate, `a` auto-dispatch, `m` mark read.

## How a dispatch works

1. orchd writes a brief to `<worker cwd>/.orchd/dispatches/D3.md`. It holds the run objective,
   the task spec, the reports of the tasks it depends on, gate decisions, earlier attempts and the
   reporting commands. This is Orca's worker preamble, adapted.
2. orchd types one line into the worker: read the brief and follow it.
3. The worker reports with `orchd done --dispatch D3 --outcome succeeded --subject … --body …`,
   asks with `orchd ask`, or reports a blocker with `orchd escalate`. orchd checks each call
   against the dispatch ID and the caller's pane, so a stale attempt cannot settle the wrong task.
4. If the worker ends its turn without reporting, orchd reminds it once, then marks the dispatch
   `stalled` and tells the coordinator. If the worker exits, the dispatch fails and the task
   returns to ready. After 3 failed dispatches the task fails for good (circuit breaker).

`.orchd/` is added to the repository's `info/exclude`, so run state never shows in `git status`.

## Orca → orchd

| Orca | orchd |
|---|---|
| `run-create --objective` | `run-create --objective` |
| `task-create --spec --deps` | `task-create --spec/--spec-file --deps T1,T2` |
| `task-list --ready`, `task-update` | same |
| `worker-start --task --worktree current\|new-child` | `worker-start --task --worktree current\|new` |
| `worker-start --retry-of <dispatch>` | same (reuses the failed worker's workspace) |
| `dispatch --task --to <terminal>` | `dispatch --task --to w1` |
| worker `send --type worker_done --outcome` | worker `done --dispatch --outcome` |
| worker `ask`, coordinator `reply` | same |
| worker `send --type escalation` | worker `escalate` |
| worker `task-update --note` | worker `note` |
| `check [--wait] [--peek] [--all]` | same |
| `send --to @all/@idle/<handle>` | `send --to @all/@idle/w1/D3` |
| `gate-create`, `gate-resolve` (first answer kept) | same |
| `worker-stop`, `worker-read`, `worker-release` | same |
| coordinator woken on report/ask/stop | wake line typed into the coordinator pane when its agent is idle |
| — | `--workers N`: auto-dispatch ready tasks to a worker pool |
| — | reminder nudge before a silent dispatch is marked stalled |

## Configuration

See [examples/config.toml](examples/config.toml). The worker command defaults to `dsh-tui`; its
model comes from `~/.dsh-tui/model.json` (`gateway/qwen4-35b-a3b` here), and orchd warns if a
worker's screen never shows the expected model.

## Known limits

- Workers that share a checkout can edit the same file at once. Order such tasks with `--deps`,
  or use `--worktree new` and merge the `orchd/<run>/<worker>` branches yourself.
- The wake line is typed into the coordinator pane while its agent is idle. If you are typing
  there at that moment, the texts mix; use `--wake notify` if that bothers you.
- Timers (re-pressing Enter, treating a vanished worker as exited) run on the next event, or while
  the board or `orchd check --wait` is open.
- Built on herdr 0.9.x (protocol 22). A move to herdr-core (`hc`) would need a port of `orchd/herdr.py`.

## Develop

```sh
python3 -m unittest discover -s tests   # state machine against a fake herdr
```

Layout: `orchd/herdr.py` (CLI wrapper), `orchd/store.py` (run file, lock, registry, config),
`orchd/engine.py` (model and tick), `orchd/brief.py` (worker texts), `orchd/cli.py`,
`orchd/board.py`, `herdr-plugin.toml`, `skills/orchd/SKILL.md`, `docs/SPEC.md`.
