"""Tests that run real local processes; nothing is mocked."""

import json
import os
import pwd
import subprocess
import sys
import time
import uuid
from dataclasses import asdict
from pathlib import Path

import psutil
import pytest

from recovery import Registry, RunConfig, _is_own_control_invocation, process_identity, service_spec


def register(tmp_path: Path, script: str = "print('fixture completed')") -> tuple[Registry, str]:
    registry = Registry(tmp_path / 'state')
    task_id = str(uuid.uuid4())
    transcript = tmp_path / f'{task_id}.jsonl'
    transcript.write_text('made-up progress line\n')
    os.utime(transcript, (time.time() - 300, time.time() - 300))
    registry.register(RunConfig(task_id, str(tmp_path), 'process',
        [sys.executable, '-c', script, task_id], str(transcript),
        [sys.executable, '-c', 'import sys; sys.exit(0)'], 0.05, 0.1, 0.1))
    registry.set_state(task_id, 'armed')
    return registry, task_id


def edit_record(registry: Registry, task_id: str, **changes: object) -> None:
    path = registry.path(task_id)
    record = registry.load(task_id)
    record.update(changes)
    path.write_text(json.dumps(record))


def edit_config(registry: Registry, task_id: str, **changes: object) -> None:
    config = RunConfig(**(registry.load(task_id)['config'] | changes))
    config.validate()
    edit_record(registry, task_id, config=asdict(config))


def claude_config(registry: Registry, task_id: str, *tail: str) -> RunConfig:
    config = registry.load(task_id)['config']
    return RunConfig(**(config | {
        'harness': 'claude',
        'argv': [sys.executable, '-p', '--resume', task_id, *tail],
        'auth_argv': [sys.executable, 'auth', 'status', '--json'],
    }))


def test_registered_task_starts_paused(tmp_path: Path) -> None:
    registry, armed_id = register(tmp_path)
    task_id = str(uuid.uuid4())
    config = registry.load(armed_id)['config']
    registry.register(RunConfig(**(config | {
        'task_id': task_id, 'argv': [sys.executable, '-c', 'pass', task_id]})))
    assert registry.check(task_id)['reason'] == 'paused'
    assert not list((registry.root / 'runs').glob('*'))


def test_completed_task_never_restarts(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    registry.set_state(task_id, 'completed')
    assert registry.check(task_id)['reason'] == 'completed'
    for state in ('paused', 'armed'):
        with pytest.raises(ValueError, match='terminal'):
            registry.set_state(task_id, state)


@pytest.mark.parametrize('flag', ['', '--resume=', '--session-id='])
def test_live_exact_task_is_not_duplicated(tmp_path: Path, flag: str) -> None:
    registry, task_id = register(tmp_path)
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)', flag + task_id])
    try:
        assert registry.check(task_id)['reason'] == 'active-owner'
        assert not list((registry.root / 'runs').glob('*'))
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_advancing_transcript_defers_recovery(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    edit_config(registry, task_id, quiet_seconds=30)
    Path(registry.load(task_id)['config']['transcript']).touch()
    assert registry.check(task_id)['reason'] == 'recent-progress'


def test_real_worker_receipt_and_retry_after_exit(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    edit_config(registry, task_id, success_interval_seconds=1)
    assert registry.check(task_id)['reason'] == 'worker-exited'
    receipt = registry.load(task_id)['last_run']
    assert receipt['exit_code'] == 0
    assert 'fixture completed' in Path(receipt['stdout']).read_text()
    assert registry.load(task_id)['state'] == 'armed'
    assert registry.check(task_id)['reason'] == 'cooldown'
    time.sleep(1.1)
    assert registry.check(task_id)['reason'] == 'worker-exited'
    assert len(list((registry.root / 'runs').glob('*.json'))) == 2


def test_stale_pid_reuse_is_not_a_live_lease(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    edit_record(registry, task_id, lease={'pid': os.getpid(), 'created_at': 1.0})
    assert registry.check(task_id)['reason'] == 'worker-exited'


def test_live_foreign_lease_blocks(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    edit_record(registry, task_id, lease=process_identity(os.getpid()))
    assert registry.check(task_id)['reason'] == 'active-lease'


def test_auth_failure_never_starts_worker(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    edit_config(registry, task_id, auth_argv=[sys.executable, '-c', 'import sys; sys.exit(9)'])
    registry.heartbeat(task_id, 'active-owner')
    with pytest.raises(RuntimeError, match='credential probe failed'):
        registry.check(task_id)
    assert not registry.health(task_id)['healthy']
    assert not list((registry.root / 'runs').glob('*'))


def test_missing_transcript_fails_closed(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    Path(registry.load(task_id)['config']['transcript']).unlink()
    with pytest.raises(ValueError, match='transcript must be'):
        registry.check(task_id)


def test_second_supervisor_cannot_claim(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    with registry.lock():
        result = subprocess.run([sys.executable, 'recovery.py', '--root', str(registry.root),
            'check', task_id], capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 1
    assert 'another supervisor' in result.stderr


def test_exact_claude_command_is_accepted(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    claude_config(registry, task_id, 'Continue the task').validate()
    claude_config(registry, task_id, '--dangerously-skip-permissions', 'Continue the task').validate()


def test_crashed_supervisor_leaves_worker_lock_and_recovers(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path, "import time; time.sleep(2); print('survived parent')")
    watcher = subprocess.Popen([sys.executable, 'recovery.py', '--root', str(registry.root),
        'watch', '--poll-seconds', '0.1'], stdout=subprocess.DEVNULL)
    deadline = time.time() + 10
    while not registry.load(task_id)['lease'] and time.time() < deadline:
        time.sleep(0.05)
    lease = registry.load(task_id)['lease']
    assert lease is not None
    watcher.kill()
    watcher.wait(timeout=5)
    assert not registry.health(task_id)['healthy']
    with pytest.raises(RuntimeError, match='another supervisor'):
        registry.check(task_id)
    time.sleep(2.2)
    registry.set_state(task_id, 'paused')
    assert registry.check(task_id)['reason'] == 'paused'
    assert registry.health(task_id)['healthy']


def test_failure_receipt_is_unhealthy(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path, 'import sys; sys.exit(7)')
    result = registry.check(task_id)
    assert result['exit_code'] == 7
    assert registry.load(task_id)['last_run']['exit_code'] == 7
    assert not registry.health(task_id)['healthy']


def test_pause_while_worker_running_survives_receipt_write(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path, 'import time; time.sleep(1)')
    checker = subprocess.Popen([sys.executable, 'recovery.py', '--root', str(registry.root),
        'check', task_id], stdout=subprocess.DEVNULL)
    deadline = time.time() + 10
    while not registry.load(task_id)['lease'] and time.time() < deadline:
        time.sleep(0.05)
    assert registry.load(task_id)['lease'] is not None
    registry.set_state(task_id, 'paused')
    assert checker.wait(timeout=5) == 0
    assert registry.load(task_id)['state'] == 'paused'
    assert registry.check(task_id)['reason'] == 'paused'


def test_task_owner_parent_is_not_hidden(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    code = "import subprocess,sys; sys.exit(subprocess.call(sys.argv[2:]))"
    driver = subprocess.run([sys.executable, '-c', code, task_id, sys.executable,
        str(Path('recovery.py').resolve()), '--root', str(registry.root), 'check', task_id],
        capture_output=True, text=True, timeout=10, check=False)
    assert driver.returncode == 0, driver.stderr
    assert 'active-owner' in driver.stdout


def test_system_service_runs_as_explicit_nonroot_user(tmp_path: Path) -> None:
    registry, _ = register(tmp_path)
    account = pwd.getpwnam('nobody')  # Not the caller: container runners run tests as root.
    spec, path, domain = service_spec(registry, account.pw_name)
    assert domain == 'system'
    assert path.parent == Path('/Library/LaunchDaemons')
    assert spec['UserName'] == account.pw_name
    assert spec['ProgramArguments'][0] == str(registry.root / '.venv/bin/python')
    assert spec['EnvironmentVariables']['HOME'] == account.pw_dir


def test_system_service_refuses_root(tmp_path: Path) -> None:
    registry, _ = register(tmp_path)
    with pytest.raises(ValueError, match='non-root'):
        service_spec(registry, 'root')


def test_nonfinite_timing_rejected(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    with pytest.raises(ValueError, match='finite'):
        edit_config(registry, task_id, success_interval_seconds=float('nan'))


@pytest.mark.parametrize(('field', 'value'), [
    ('task_id', 5), ('cwd', 5), ('transcript', None), ('quiet_seconds', '300'),
])
def test_wrong_value_type_rejected(tmp_path: Path, field: str, value: object) -> None:
    registry, task_id = register(tmp_path)
    with pytest.raises(ValueError, match='must be (strings|numbers)'):
        RunConfig(**(registry.load(task_id)['config'] | {field: value})).validate()


@pytest.mark.parametrize('tail', [
    ['--continue'], ['--resume', 'other', 'Continue the task'],
    ['--resume=other', 'Continue the task'], ['-r', 'other', 'Continue the task'],
])
def test_conflicting_claude_resume_arguments_rejected(tmp_path: Path, tail: list[str]) -> None:
    registry, task_id = register(tmp_path)
    with pytest.raises(ValueError, match='exactly'):
        claude_config(registry, task_id, *tail).validate()


def test_cli_failed_worker_returns_nonzero(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path, 'import sys; sys.exit(7)')
    result = subprocess.run([sys.executable, 'recovery.py', '--root', str(registry.root),
        'check', task_id], capture_output=True, text=True, check=False, timeout=10)
    assert result.returncode == 1
    assert json.loads(result.stdout)['exit_code'] == 7


def test_concurrent_health_does_not_flash_red_during_repeated_checks(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    edit_config(registry, task_id, auth_argv=[sys.executable, '-c', 'import time; time.sleep(.25)'])
    watcher = subprocess.Popen([sys.executable, 'recovery.py', '--root', str(registry.root),
        'watch', '--poll-seconds', '.05'], stdout=subprocess.DEVNULL)
    try:
        deadline = time.time() + 10
        while not registry.load(task_id)['last_run'] and time.time() < deadline:
            time.sleep(.01)
        assert registry.load(task_id)['last_run'] is not None
        readings = []
        deadline = time.time() + 2
        while time.time() < deadline:
            readings.append(registry.health(task_id))
            time.sleep(.01)
        assert all(reading['healthy'] for reading in readings), readings
        assert len(list((registry.root / 'runs').glob('*.json'))) >= 2
    finally:
        registry.set_state(task_id, 'paused')
        time.sleep(.5)
        watcher.terminate()
        watcher.wait(timeout=5)


def test_previous_success_still_expires(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    registry.heartbeat(task_id, 'active-owner')
    receipt = registry.root / 'health' / f'{task_id}.json'
    evidence = json.loads(receipt.read_text())
    evidence['checked_at'] -= 121
    receipt.write_text(json.dumps(evidence))
    assert not registry.health(task_id)['healthy']


def test_immediate_real_exit_always_retains_receipt(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    edit_config(registry, task_id, argv=['/usr/bin/true', task_id], auth_argv=['/usr/bin/true'],
                success_interval_seconds=.001)
    for _ in range(6):
        result = registry.check(task_id)
        assert result['reason'] == 'worker-exited'
        assert registry.load(task_id)['last_run']['succeeded']
    assert len(list((registry.root / 'runs').glob('*.json'))) == 6


def test_unrelated_same_basename_worker_is_not_hidden(tmp_path: Path) -> None:
    registry, task_id = register(tmp_path)
    foreign = tmp_path / 'recovery.py'
    foreign.write_text('import time\ntime.sleep(30)\n')
    worker = subprocess.Popen([sys.executable, str(foreign), task_id])
    try:
        assert registry.check(task_id)['reason'] == 'active-owner'
        assert not list((registry.root / 'runs').glob('*.json'))
    finally:
        worker.terminate()
        worker.wait(timeout=5)


@pytest.mark.parametrize('root_form', ['separate', 'joined'])
def test_running_control_command_is_not_an_owner(tmp_path: Path, root_form: str) -> None:
    registry, task_id = register(tmp_path)
    probing = tmp_path / 'probing'
    edit_config(registry, task_id, auth_argv=[sys.executable, '-c',
        'import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(2)', str(probing)])
    root = ['--root', str(registry.root)] if root_form == 'separate' else [f'--root={registry.root}']
    script = str(Path('recovery.py').resolve())
    # A second process carrying the task ID: this tool's own `check`, held in its pre-flight.
    checker = subprocess.Popen([sys.executable, script, *root, 'check', task_id], stdout=subprocess.DEVNULL)
    deadline = time.time() + 10
    while not probing.exists() and time.time() < deadline:
        time.sleep(0.01)
    assert probing.exists()
    assert registry.status(task_id)['owners'] == []
    assert checker.wait(timeout=10) == 0
    waiting = tmp_path / 'other' / 'recovery.py'
    waiting.parent.mkdir()
    waiting.write_text('import time\ntime.sleep(30)\n')
    # The same words after a different script are an ordinary owner.
    worker = subprocess.Popen([sys.executable, str(waiting), *root, 'status', task_id])
    try:
        assert registry.status(task_id)['owners'] == [process_identity(worker.pid)]
    finally:
        worker.terminate()
        worker.wait(timeout=5)


@pytest.mark.parametrize('options', [[], ['--no-project'], ['-q', '--no-project'], ['--python', '3.12', '-q']])
def test_own_command_is_recognised_whatever_options_uv_gets(options: list[str]) -> None:
    script = str(Path('recovery.py').resolve())
    here = psutil.Process()
    assert _is_own_control_invocation(here, ['uv', 'run', *options, script, 'check', 'some-id'])
    assert not _is_own_control_invocation(here, ['uv', 'run', *options, 'other.py', 'check', 'some-id'])


@pytest.mark.parametrize('linked', ['state', 'state/tasks'])
def test_symlinked_registry_directory_is_refused(tmp_path: Path, linked: str) -> None:
    target = tmp_path / 'elsewhere'
    target.mkdir(mode=0o755)
    (tmp_path / linked).parent.mkdir(exist_ok=True)
    (tmp_path / linked).symlink_to(target)
    with pytest.raises(ValueError, match='symlink'):
        Registry(tmp_path / 'state')
    assert target.stat().st_mode & 0o777 == 0o755


def test_cli_reports_incomplete_config(tmp_path: Path) -> None:
    config = tmp_path / 'task.json'
    config.write_text('{"task_id": "00000000-0000-4000-8000-000000000001"}')
    result = subprocess.run([sys.executable, 'recovery.py', '--root', str(tmp_path / 'state'),
        'register', str(config)], capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 1
    assert 'missing or unknown' in json.loads(result.stderr)['error']


@pytest.mark.parametrize('field', ['argv', 'auth_argv'])
@pytest.mark.parametrize('shape', ['string', 'directory'])
def test_malformed_command_rejected(tmp_path: Path, field: str, shape: str) -> None:
    registry, task_id = register(tmp_path)
    value = f'/bin/echo {task_id}' if shape == 'string' else [str(tmp_path), task_id]
    with pytest.raises(ValueError, match='string arrays|executables'):
        edit_config(registry, task_id, **{field: value})


def test_bad_task_id_writes_nothing_outside_registry(tmp_path: Path) -> None:
    registry = Registry(tmp_path / 'state')
    with pytest.raises(ValueError):
        registry.check('../../escaped')
    assert not (tmp_path / 'escaped.json').exists()
