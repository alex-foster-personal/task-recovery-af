# task-recovery-af

Started Sun 6 Sep 2026 as a private tool. This public copy was cleaned up and published, with a fresh history, on Wed 23 Dec 2026.

A small supervisor that restarts a Claude Code session, or another local command, that you have registered by exact ID when its process is gone and its progress file has gone quiet.
It is for people who run long unattended tasks on their own machine and want them continued after a crash or a finished turn, without ever starting a second copy on purpose.

![A task whose process has gone is started again and makes progress, a task that is still alive is left alone, and a finished task stays finished.](docs/demo.svg)

It does not discover tasks, guess that a task is complete, edit transcripts or kill processes. Registration leaves a task paused; only `resume` arms it.

## Requirements

- macOS or Linux. `install` and `uninstall` (the background service) are macOS only.
- Python 3.11 or newer.
- [psutil](https://github.com/giampaolo/psutil) 7.2.2, fetched for you by [uv](https://docs.astral.sh/uv/). `install` needs uv.
- For Claude tasks, the Claude Code CLI, already signed in.

## Install

```bash
git clone https://github.com/alex-foster-personal/task-recovery-af
cd task-recovery-af
uv run --no-project recovery.py --help
```

Without uv: `python3 -m venv .venv && .venv/bin/pip install psutil==7.2.2`, then use `.venv/bin/python recovery.py`.

## Try it

This registers a made-up task whose "worker" only prints a line. Run it in the cloned folder.

```bash
export DEMO="$(mktemp -d)"
export TASK="$(python3 -c 'import uuid; print(uuid.uuid4())')"
python3 - <<'PY'
import json, os
demo, task = os.environ['DEMO'], os.environ['TASK']
open(f'{demo}/progress.log', 'w').write('started\n')
json.dump({
    'task_id': task, 'cwd': demo, 'harness': 'process',
    'argv': ['/bin/sh', '-c', 'echo did some work', task],
    'transcript': f'{demo}/progress.log',
    'auth_argv': ['/usr/bin/true'],
    'quiet_seconds': 1, 'success_interval_seconds': 60, 'failure_interval_seconds': 60,
}, open(f'{demo}/task.json', 'w'))
PY
run() { uv run --no-project recovery.py --root "$DEMO/state" "$@"; }
run register "$DEMO/task.json"
run check "$TASK"
run resume "$TASK"
sleep 2
run check "$TASK"
run check "$TASK"
run status "$TASK"
run complete "$TASK"
```

In order: `register` leaves the task paused, so the first `check` reports `paused`. After `resume`, the next `check` runs the worker and reports `worker-exited` with `succeeded: true`, and the one after reports `cooldown`. `complete` is permanent.

## Use it with Claude Code

Write `task.local.json` (ignored by git). Every field is required; paths must be absolute and exist. Set `cwd` to the folder the session was started in. The ID below is made up: use your session's ID. Its transcript is the `<ID>.jsonl` file that Claude Code keeps under `~/.claude/projects/`.

```json
{
  "task_id": "00000000-0000-4000-8000-000000000001",
  "cwd": "/absolute/project",
  "harness": "claude",
  "argv": ["/absolute/claude", "-p", "--resume", "00000000-0000-4000-8000-000000000001", "Continue the unfinished work. When the objective is met, run: /absolute/uv run --no-project /absolute/task-recovery-af/recovery.py complete 00000000-0000-4000-8000-000000000001"],
  "transcript": "/absolute/00000000-0000-4000-8000-000000000001.jsonl",
  "auth_argv": ["/absolute/claude", "auth", "status", "--json"],
  "quiet_seconds": 300,
  "success_interval_seconds": 1800,
  "failure_interval_seconds": 600
}
```

```bash
uv run --no-project recovery.py register task.local.json
uv run --no-project recovery.py resume 00000000-0000-4000-8000-000000000001
uv run --no-project recovery.py watch
```

For `claude`, the command must be exactly `claude -p --resume <ID> <one prompt>`. The one optional addition is `--dangerously-skip-permissions` before the prompt; read [SECURITY.md](SECURITY.md) first. The resumed session needs permission to run the `complete` command, or it cannot mark itself done.

For `process`, `argv` can be any command that has the task ID as one of its arguments. `auth_argv` is any pre-flight command; exit 0 allows the launch.

## Commands

| Command | What it does |
|:--|:--|
| `register CONFIG` | Add a task, paused |
| `resume ID` / `pause ID` | Arm or disarm. Pausing lets a running turn finish |
| `complete ID` | Stop for good; cannot be undone |
| `status ID` | State, matching processes, last run |
| `health ID` | JSON with `healthy`; exit 0 healthy, 1 not. For a monitor to poll |
| `check ID` | One pass for one task |
| `watch [--poll-seconds N]` | Check all tasks, every 30 seconds by default |
| `install` / `uninstall` | macOS background service |

Commands print JSON. Errors go to stderr with exit code 1 (2 for a mistyped command line). `--root DIR` (before the command) chooses the registry; the default is `~/.local/state/task-recovery-af`.

There is no edit command. To change a task, pause it, wait for any running turn to finish, delete `tasks/<ID>.json` in the registry and register it again.

## How it works

Before a launch, the task must be armed, with no live lease, no process of the same user carrying its ID, a transcript older than `quiet_seconds`, the cooldown elapsed and the pre-flight command passing. State, processes and transcript are then checked again.

- A file lock allows one supervisor per registry. The worker inherits it, so killing the supervisor does not allow a second worker while the first lives.
- A lease stores the process ID and its start time, so a reused ID is not mistaken for the worker.
- A run succeeds when it exits 0 and, for Claude, the transcript grew. A successful run means one turn finished, not the whole task: an armed task runs again after `success_interval_seconds` until it is paused or completed.
- A failed run is retried after `failure_interval_seconds`.
- Registry directories are mode 0700, and a registry directory that is a symlink is refused. Records, receipts and worker output stay there; nothing is deleted automatically.

`health` calls paused and completed tasks healthy. An armed task is healthy only if a live supervisor reported on it in the last 120 seconds, and neither its last check nor its last run failed.

## Background service (macOS)

```bash
uv run --no-project recovery.py install
```

This copies the script into the registry, creates a virtual environment there with psutil, and loads the LaunchAgent `io.github.alex-foster-personal.task-recovery-af`. It runs while you are logged in.

To keep running after logout, install a LaunchDaemon that runs as your user instead:

```bash
sudo -H /absolute/uv run --no-project /absolute/task-recovery-af/recovery.py --root "$HOME/.local/state/task-recovery-af" install --system --user "$(id -un)" --uv /absolute/uv
```

Use one or the other, not both. The service gets a minimal environment: `HOME`, `USER`, `LOGNAME` and a standard `PATH`. Its output is in `service.stdout` and `service.stderr` in the registry.

## Uninstall

```bash
uv run --no-project recovery.py uninstall
```

For the system service:

```bash
sudo -H /absolute/uv run --no-project /absolute/task-recovery-af/recovery.py --root "$HOME/.local/state/task-recovery-af" uninstall --system --user "$(id -un)"
```

This stops the service and removes its plist. Tasks and receipts are kept, and armed tasks stay armed, so pause them first. To remove everything, delete the registry directory and the clone.

## Test

```bash
uv run --no-project --with pytest --with psutil==7.2.2 python -m pytest -q -p no:cacheprovider tests
```

The tests start real local processes. They do not call Claude Code or load anything into launchd.

## Known gaps

- Not covered by tests: resuming a real Claude Code session, `install` and `uninstall`, running as a system daemon, and behaviour across logout or reboot.
- A session that is open without its ID on the command line (for example started as plain `claude`) is not seen as an owner. Only the quiet period protects it. Pause the task before working on it by hand.
- Something else can start the same session just after the final check. The lock only coordinates this tool.
- Tasks are checked one at a time. While one worker runs, the others wait and their `health` turns unhealthy after 120 seconds.
- An error in one task's check (missing transcript, failed pre-flight) stops `watch`. Under the service it restarts after about 30 seconds and hits the same error, so tasks sorted after it are not checked until you fix or pause it.
- There is no time limit on a worker. A hung worker keeps the lock. A background process that a worker leaves behind can keep it too.
- If `install` fails after writing the plist, or the service is already unloaded, `uninstall` fails too. Delete the plist by hand.
- A crash part way through can lead to an action being repeated. Write prompts so the task checks what is already done.
- If a process of yours cannot be inspected, nothing is launched.
- No log rotation or cleanup. One machine only: do not share a registry between hosts.

## Licence

Apache-2.0. Copyright 2026 Alex Foster. See [LICENSE](LICENSE).
