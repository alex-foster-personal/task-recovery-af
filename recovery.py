# /// script
# requires-python = ">=3.11"
# dependencies = ["psutil==7.2.2"]
# ///
"""Restart explicitly registered local tasks, with exact identities and run receipts.

Only armed tasks may restart; live owners and recent progress block a launch; PID
plus process birth time guards stale leases; private receipts survive restarts.
"""

from __future__ import annotations

import argparse
import fcntl
import grp
import json
import math
import os
import plistlib
import pwd
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import psutil


@dataclass(frozen=True)
class Settings:
    ROOT: Path = Path.home() / '.local/state/task-recovery-af'
    LABEL: str = 'io.github.alex-foster-personal.task-recovery-af'
    POLL_SECONDS: float = 30
    AUTH_TIMEOUT_SECONDS: float = 30
    HEALTH_MAX_AGE_SECONDS: float = 120


CFG = Settings()


@dataclass(frozen=True)
class RunConfig:
    task_id: str
    cwd: str
    harness: str
    argv: list[str]
    transcript: str
    auth_argv: list[str]
    quiet_seconds: float
    success_interval_seconds: float
    failure_interval_seconds: float

    def validate(self) -> None:
        if not all(isinstance(x, str) for x in (self.task_id, self.cwd, self.harness, self.transcript)):
            raise ValueError('task_id, cwd, harness and transcript must be strings')
        timings = (self.quiet_seconds, self.success_interval_seconds, self.failure_interval_seconds)
        if not all(isinstance(x, (int, float)) for x in timings):
            raise ValueError('all timing values must be numbers')
        if str(uuid.UUID(self.task_id)) != self.task_id:
            raise ValueError('task_id must be a canonical UUID')
        if self.harness not in ('claude', 'process'):
            raise ValueError('harness must be claude or process')
        if not Path(self.cwd).is_absolute() or not Path(self.cwd).is_dir():
            raise ValueError('cwd must be an existing absolute directory')
        transcript = Path(self.transcript)
        if not transcript.is_absolute() or not transcript.is_file():
            raise ValueError('transcript must be an existing absolute file')
        for command in (self.argv, self.auth_argv):
            if not isinstance(command, list) or not command or not all(
                    isinstance(x, str) and x for x in command):
                raise ValueError('argv and auth_argv must be nonempty string arrays')
            program = Path(command[0])
            if not program.is_absolute() or not program.is_file() or not os.access(program, os.X_OK):
                raise ValueError('executables must be absolute and executable')
        if any(not math.isfinite(value) or value <= 0 for value in timings):
            raise ValueError('all timing values must be finite and positive')
        if self.harness == 'claude':
            tail = self.argv[4:]
            prompt_only = len(tail) == 1
            permission_and_prompt = len(tail) == 2 and tail[0] == '--dangerously-skip-permissions'
            if (self.argv[1:4] != ['-p', '--resume', self.task_id] or
                not (prompt_only or permission_and_prompt) or tail[-1].startswith('-')):
                raise ValueError('Claude requires exactly -p --resume UUID, optional explicit permission bypass, and one prompt')
            if transcript.stem != self.task_id:
                raise ValueError('Claude transcript filename must match exact UUID')
            if self.auth_argv != [self.argv[0], 'auth', 'status', '--json']:
                raise ValueError('Claude credential probe must be same executable auth status --json')
        elif self.task_id not in self.argv:
            raise ValueError('process argv must include exact task UUID as a token')


#----- Durable private state and process evidence --------------------------------

def _write_json(path: Path, value: dict) -> None:
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    with temporary.open('w') as stream:
        os.chmod(temporary, 0o600)
        json.dump(value, stream, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def process_identity(pid: int) -> dict:
    process = psutil.Process(pid)
    return {'pid': pid, 'created_at': process.create_time()}


def _lease_alive(lease: dict) -> bool:
    try:
        return psutil.Process(lease['pid']).status() != psutil.STATUS_ZOMBIE and process_identity(lease['pid']) == lease
    except psutil.NoSuchProcess:
        return False


def _owners(task_id: str) -> list[dict]:
    found = []
    # Construct and inspect each snapshot PID within one exit-race boundary.
    # Do not traverse a changing ancestor tree or use cached process_iter metadata.
    for pid in psutil.pids():
        if pid == os.getpid():
            continue
        try:
            process = psutil.Process(pid)
            if process.uids().effective != os.geteuid():
                continue
            if process.status() == psutil.STATUS_ZOMBIE:
                continue
            arguments = _command_arguments(process)
            if _is_own_control_invocation(process, arguments):
                continue  # Recovery control invocations are not task executors.
            if task_id in arguments or any(
                x in (f'--resume={task_id}', f'--session-id={task_id}')
                for x in arguments
            ):
                found.append(process_identity(process.pid))
        except psutil.NoSuchProcess:
            continue  # A process exited during enumeration; it cannot own a task.
        except psutil.AccessDenied as error:
            # Darwin reports EINVAL as AccessDenied if exit races proc_cmdline.
            # Skip only a positively observed exited/zombie process, never an unreadable live one.
            try:
                current = psutil.Process(pid)
                if _has_exited(current) or current.uids().effective != os.geteuid():
                    continue
            except psutil.NoSuchProcess:
                continue
            raise RuntimeError(f'cannot inspect live same-user ownership for PID {pid}') from error
    return found


def _is_own_control_invocation(process: psutil.Process, arguments: list[str]) -> bool:
    if len(arguments) < 3:
        return False
    script_index = 1
    if Path(arguments[0]).name == 'uv':
        if arguments[1] != 'run':
            return False
        # uv takes its own options before the script, such as -q or --no-project.
        script_index = next((i for i, a in enumerate(arguments[2:], 2) if Path(a).name == Path(__file__).name), len(arguments))
    if script_index >= len(arguments):
        return False
    script = Path(arguments[script_index])
    if script.name != Path(__file__).name:
        return False
    if not script.is_absolute():
        script = Path(process.cwd()) / script
    if script.resolve() != Path(__file__).resolve():
        return False
    control = arguments[script_index + 1:]
    if control[:1] == ['--root']:
        control = control[2:]
    elif control and control[0].startswith('--root='):
        control = control[1:]
    return bool(control and control[0] in {
        'register', 'status', 'health', 'pause', 'resume', 'complete',
        'check', 'watch', 'install', 'uninstall',
    })


def _command_arguments(process: psutil.Process) -> list[str]:
    # A Darwin process in exec/exit may briefly return EINVAL for KERN_PROCARGS2.
    # Re-observe the same PID; persistent access failure still blocks recovery.
    for attempt in range(3):
        try:
            return process.cmdline()
        except psutil.AccessDenied:
            if attempt == 2:
                raise
            time.sleep(0.02)
    raise AssertionError('unreachable command observation')


def _has_exited(process: psutil.Process) -> bool:
    try:
        return not process.is_running() or process.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


class Registry:
    def __init__(self, root: Path):
        given = root.expanduser()
        self.root = given.resolve()
        # The root is tested as given: resolving it would hide that it is a link.
        for path in (given, self.root / 'tasks', self.root / 'runs', self.root / 'health'):
            # A system install runs as root, so never create or chmod through a link.
            if path.is_symlink():
                raise ValueError(f'registry directory must not be a symlink: {path}')
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(path, 0o700)

    def path(self, task_id: str) -> Path:
        if str(uuid.UUID(task_id)) != task_id:
            raise ValueError('invalid task UUID')
        return self.root / 'tasks' / f'{task_id}.json'

    def load(self, task_id: str) -> dict:
        return json.loads(self.path(task_id).read_text())

    def register(self, config: RunConfig) -> None:
        config.validate()
        with self.control_lock():
            if self.path(config.task_id).exists():
                raise ValueError('task already registered; see the README to change it')
            _write_json(self.path(config.task_id), {
                'version': 1, 'config': asdict(config), 'state': 'paused',
                'registered_at': time.time(), 'last_run': None, 'lease': None,
            })

    def set_state(self, task_id: str, state: str) -> None:
        if state not in ('armed', 'paused', 'completed'):
            raise ValueError('invalid desired state')
        with self.control_lock():
            record = self.load(task_id)
            if record['state'] == 'completed' and state != 'completed':
                raise ValueError('completed task is terminal')
            record['state'] = state
            _write_json(self.path(task_id), record)

    @contextmanager
    def control_lock(self) -> Iterator[int]:
        with (self.root / 'control.lock').open('a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield stream.fileno()

    @contextmanager
    def lock(self) -> Iterator[int]:
        with (self.root / 'supervisor.lock').open('a') as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError('another supervisor or its worker owns the registry') from error
            yield stream.fileno()

    def status(self, task_id: str) -> dict:
        record = self.load(task_id)
        return {'task_id': task_id, 'state': record['state'],
                'owners': _owners(task_id), 'lease': record['lease'],
                'last_run': record['last_run']}

    def heartbeat(self, task_id: str, reason: str) -> None:
        _write_json(self.root / 'health' / f'{task_id}.json', {
            'checked_at': time.time(), 'reason': reason,
            'supervisor': process_identity(os.getpid()),
        })

    def health(self, task_id: str) -> dict:
        record = self.load(task_id)
        path = self.root / 'health' / f'{task_id}.json'
        beat = json.loads(path.read_text()) if path.exists() else None
        intentional = record['state'] in ('paused', 'completed')
        healthy = intentional or bool(beat and
            0 <= time.time() - beat['checked_at'] < CFG.HEALTH_MAX_AGE_SECONDS and
            _lease_alive(beat['supervisor']) and beat['reason'] != 'check-failed')
        if not intentional and record['last_run'] and not record['last_run']['succeeded']:
            healthy = False
        transcript = Path(record['config']['transcript'])
        return {'task_id': task_id, 'healthy': healthy, 'state': record['state'],
            'checked_at': beat['checked_at'] if beat else None,
            'reason': record['state'] if intentional else beat['reason'] if beat else 'never-checked',
            'last_progress_at': transcript.stat().st_mtime if transcript.exists() else None}

    def run_checked(self, task_id: str, descriptor: int) -> dict:
        self.path(task_id)  # Reject a bad ID before it can name a heartbeat file.
        # A normal scan must not erase fresh successful evidence. If it hangs,
        # the unchanged receipt expires; if it fails, publish failure and re-raise.
        try:
            result = self._check(task_id, descriptor)
        except Exception:
            self.heartbeat(task_id, 'check-failed')
            raise
        self.heartbeat(task_id, result['reason'])
        return result

    def check(self, task_id: str) -> dict:
        with self.lock() as descriptor:
            return self.run_checked(task_id, descriptor)

    def _check(self, task_id: str, descriptor: int) -> dict:
        record = self.load(task_id)
        if record['state'] != 'armed':
            return {'task_id': task_id, 'reason': record['state']}
        config = RunConfig(**record['config'])
        config.validate()
        if record['lease'] and _lease_alive(record['lease']):
            return {'task_id': task_id, 'reason': 'active-lease'}
        if _owners(task_id):
            return {'task_id': task_id, 'reason': 'active-owner'}
        if time.time() - Path(config.transcript).stat().st_mtime < config.quiet_seconds:
            return {'task_id': task_id, 'reason': 'recent-progress'}
        if record['last_run']:
            last = record['last_run']
            interval = config.success_interval_seconds if last['succeeded'] else config.failure_interval_seconds
            if time.time() - last['finished_at'] < interval:
                return {'task_id': task_id, 'reason': 'cooldown'}
        probe = subprocess.run(config.auth_argv, cwd=config.cwd, capture_output=True,
                               timeout=CFG.AUTH_TIMEOUT_SECONDS, check=False)
        authenticated = probe.returncode == 0
        if authenticated and config.harness == 'claude':
            authenticated = json.loads(probe.stdout).get('loggedIn') is True
        if not authenticated:
            raise RuntimeError('credential probe failed; no worker launched')
        # Recheck after potentially slow auth. Control lock serializes pause vs launch.
        with self.control_lock():
            record = self.load(task_id)
            if record['state'] != 'armed':
                return {'task_id': task_id, 'reason': record['state']}
            if _owners(task_id):
                return {'task_id': task_id, 'reason': 'active-owner'}
            if time.time() - Path(config.transcript).stat().st_mtime < config.quiet_seconds:
                return {'task_id': task_id, 'reason': 'recent-progress'}
            run_id = str(uuid.uuid4())
            output = self.root / 'runs' / f'{run_id}.stdout'
            error = self.root / 'runs' / f'{run_id}.stderr'
            started_at = time.time()
            before = Path(config.transcript).stat().st_size
            with output.open('wb') as stdout, error.open('wb') as stderr:
                os.chmod(output, 0o600)
                os.chmod(error, 0o600)
                child = subprocess.Popen(config.argv, cwd=config.cwd, stdin=subprocess.DEVNULL,
                    stdout=stdout, stderr=stderr, pass_fds=(descriptor,), start_new_session=True)
            try:
                record['lease'] = process_identity(child.pid)
            except psutil.NoSuchProcess:
                if child.poll() is None:
                    raise
                # A positively observed exit requires no live lease, but still gets
                # its actual exit/output receipt. Never invent a process birth time.
                record['lease'] = None
            _write_json(self.path(task_id), record)
        while True:
            self.heartbeat(task_id, 'worker-running')
            try:
                code = child.wait(timeout=5)
                break
            except subprocess.TimeoutExpired:
                continue  # The worker is still running; refresh the health lease.
        after = Path(config.transcript).stat().st_size
        delivered = config.harness != 'claude' or after > before
        receipt = {'run_id': run_id, 'task_id': task_id, 'started_at': started_at,
                   'worker': record['lease'],
                   'finished_at': time.time(), 'exit_code': code,
                   'delivery_verified': delivered, 'succeeded': code == 0 and delivered,
                   'stdout': str(output), 'stderr': str(error),
                   'transcript_bytes_before': before,
                   'transcript_bytes_after': after}
        _write_json(self.root / 'runs' / f'{run_id}.json', receipt)
        with self.control_lock():
            record = self.load(task_id)
            record['lease'] = None
            record['last_run'] = receipt
            _write_json(self.path(task_id), record)
        return {'task_id': task_id, 'reason': 'worker-exited', 'exit_code': code,
                'succeeded': receipt['succeeded'], 'run_id': run_id}


#----- Supported CLI and launchd installation -----------------------------------

def service_spec(registry: Registry, user: str | None) -> tuple[dict, Path, str]:
    account = pwd.getpwnam(user) if user else pwd.getpwuid(os.getuid())
    home = Path(account.pw_dir)
    domain = 'system' if user else f'gui/{account.pw_uid}'
    folder = Path('/Library/LaunchDaemons') if user else home / 'Library/LaunchAgents'
    plist = folder / f'{CFG.LABEL}.plist'
    spec = {'Label': CFG.LABEL, 'ProgramArguments': [
        str(registry.root / '.venv/bin/python'), str(registry.root / 'recovery.py'),
        '--root', str(registry.root), 'watch'], 'RunAtLoad': True,
        'KeepAlive': True, 'ThrottleInterval': 30, 'WorkingDirectory': str(home),
        'EnvironmentVariables': {'HOME': str(home), 'USER': account.pw_name,
            'LOGNAME': account.pw_name, 'PATH': str(home / '.local/bin') +
            ':/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'},
        'StandardOutPath': str(registry.root / 'service.stdout'),
        'StandardErrorPath': str(registry.root / 'service.stderr')}
    if user:
        if account.pw_uid == 0:
            raise ValueError('system service must run as a non-root task owner')
        spec['UserName'] = account.pw_name
        spec['GroupName'] = grp.getgrgid(account.pw_gid).gr_name
    return spec, plist, domain


def _install(registry: Registry, remove: bool, user: str | None, uv_path: str | None) -> dict:
    if sys.platform != 'darwin':
        raise ValueError('install/uninstall currently supports macOS launchd only')
    if user and os.geteuid() != 0:
        raise ValueError('system installation requires administrator authorization')
    spec, plist, domain = service_spec(registry, user)
    if remove:
        subprocess.run(['launchctl', 'bootout', f'{domain}/{CFG.LABEL}'], check=True)
        plist.unlink()
        return {'uninstalled': str(plist), 'state_retained': str(registry.root)}
    if plist.exists():
        raise ValueError('service already installed; uninstall before reinstall')
    uv = uv_path or shutil.which('uv')
    if not uv:
        raise ValueError('uv executable required')
    installed = registry.root / 'recovery.py'
    if Path(__file__).resolve() != installed:
        # Replace rather than overwrite, so a planted link is never written through.
        installed.unlink(missing_ok=True)
        with installed.open('xb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(Path(__file__).read_bytes())
    if user:
        account = pwd.getpwnam(user)
        for path in (registry.root, registry.root / 'tasks', registry.root / 'runs',
                     registry.root / 'health', installed):
            os.chown(path, account.pw_uid, account.pw_gid, follow_symlinks=False)
    runner = ['sudo', '-H', '-u', user, '--'] if user else []
    subprocess.run([*runner, uv, 'venv', '--allow-existing', '--python', '>=3.11',
                    str(registry.root / '.venv')], check=True)
    python = str(registry.root / '.venv/bin/python')
    subprocess.run([*runner, uv, 'pip', 'install', '--python', python, 'psutil==7.2.2'], check=True)
    subprocess.run([*runner, python, str(installed), '--help'], check=True, stdout=subprocess.DEVNULL)
    plist.parent.mkdir(parents=True, exist_ok=True)
    with plist.open('wb') as stream:
        plistlib.dump(spec, stream)
    os.chmod(plist, 0o644)
    subprocess.run(['launchctl', 'enable', f'{domain}/{CFG.LABEL}'], check=True)
    subprocess.run(['launchctl', 'bootstrap', domain, str(plist)], check=True)
    subprocess.run(['launchctl', 'print', f'{domain}/{CFG.LABEL}'],
                   check=True, stdout=subprocess.DEVNULL)
    return {'installed': str(plist), 'state': str(registry.root)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=CFG.ROOT)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('register').add_argument('config', type=Path)
    for name in ('status', 'health', 'pause', 'resume', 'complete', 'check'):
        sub.add_parser(name).add_argument('task_id')
    watch = sub.add_parser('watch')
    watch.add_argument('--poll-seconds', type=float, default=CFG.POLL_SECONDS)
    for name in ('install', 'uninstall'):
        installer = sub.add_parser(name)
        installer.add_argument('--system', action='store_true')
        installer.add_argument('--user')
        installer.add_argument('--uv')
    args = parser.parse_args()
    registry = Registry(args.root)
    if args.command == 'register':
        try:
            config = RunConfig(**json.loads(args.config.read_text()))
        except TypeError as error:
            raise ValueError(f'config fields are missing or unknown: {error}') from error
        registry.register(config)
        result = {'registered': config.task_id, 'state': 'paused'}
    elif args.command in ('pause', 'resume', 'complete'):
        state = {'pause': 'paused', 'resume': 'armed', 'complete': 'completed'}[args.command]
        registry.set_state(args.task_id, state)
        result = {'task_id': args.task_id, 'state': state}
    elif args.command == 'status':
        result = registry.status(args.task_id)
    elif args.command == 'health':
        result = registry.health(args.task_id)
        print(json.dumps(result), flush=True)
        return 0 if result['healthy'] else 1
    elif args.command == 'check':
        result = registry.check(args.task_id)
    elif args.command in ('install', 'uninstall'):
        if args.system != bool(args.user):
            raise ValueError('--system and --user must be specified together')
        result = _install(registry, args.command == 'uninstall', args.user, args.uv)
    elif args.command == 'watch':
        if not math.isfinite(args.poll_seconds) or args.poll_seconds <= 0:
            raise ValueError('poll interval must be positive')
        with registry.lock() as descriptor:
            while True:
                for path in sorted((registry.root / 'tasks').glob('*.json')):
                    print(json.dumps(registry.run_checked(path.stem, descriptor)), flush=True)
                time.sleep(args.poll_seconds)
    else:
        raise AssertionError('unhandled command')
    print(json.dumps(result), flush=True)
    return 1 if result.get('succeeded') is False else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, psutil.Error) as error:
        print(json.dumps({'error': str(error), 'error_type': type(error).__name__,
                          'pid': getattr(error, 'pid', None)}), file=sys.stderr)
        sys.exit(1)
