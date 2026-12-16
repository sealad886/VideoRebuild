"""The latest case operation, written by the process that holds the case lock."""
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import shlex
import stat
import sys
import sysconfig
import threading
import time

from .storage import SafetyError, write_json


STATUS_NAME = 'run-status.json'
STARTUP_DIAGNOSTICS = '_VIDEOREBUILD_STARTUP_DIAGNOSTICS'
ACTIVE_PHASES = {'started', 'running'}


def command_prefix() -> list[str]:
    archive = getattr(__loader__, 'archive', None)
    if archive:
        return [sys.executable, str(Path(archive).absolute())]
    command = [sys.executable, '-P', '-m', 'videorebuild']
    package_root = Path(__file__).resolve().parents[1]
    installed_roots = {Path(sysconfig.get_path(name)).resolve() for name in ('purelib', 'platlib')}
    if package_root in installed_roots:
        return command
    # A checkout may have been imported through an invocation-only PYTHONPATH.
    return ['/usr/bin/env', f'PYTHONPATH={package_root}', *command]


def resume_command(run: dict) -> str:
    return shlex.join(['cd', '--', run['cwd']]) + ' && ' + shlex.join([*command_prefix(), *run['argv']])


def watch_command(root: str | Path, *, no_progress: bool = False) -> str:
    arguments = ['tui', '--case', str(root), '--watch']
    if no_progress:
        arguments.append('--no-progress')
    return shlex.join([*command_prefix(), *arguments])


class RunStatus:
    def __init__(self, root: Path, argv: list[str], plan: list[str]):
        self.path = root / STATUS_NAME
        self.value = dict(argv=argv, cwd=str(Path.cwd()), pid=os.getpid(), plan=plan,
                          stage=0, state='running', batches=[], message='')
        self.value.update(resume_command=resume_command(self.value), watch_command=watch_command(root))
        self.batches = {}
        self.warned = False
        self.lock = threading.RLock()

    def save(self, **changes) -> None:
        with self.lock:
            self.value.update(changes, updated=time.time())
            try:
                write_json(self.path, self.value)
            except (OSError, SafetyError) as error:
                if not self.warned:
                    logging.getLogger(__name__).warning('Could not save case run status: %s', error)
                    self.warned = True

    def step(self, index: int) -> None:
        with self.lock:
            self.batches.clear()
            self.save(stage=index, batches=[])

    def observe_batch(self, label: str, status: str, message: str) -> None:
        with self.lock:
            self.batches = {name: entry for name, entry in self.batches.items()
                            if name != label and entry[0] in ACTIVE_PHASES}
            stamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S,%f')[:-3]
            self.batches[label] = status, f'{stamp} INFO {message}'
            self.save(batches=[line for _, line in self.batches.values()])


def read_run_status(root: Path) -> dict | None:
    """Read one bounded, atomically replaced record from an existing case."""
    try:
        fd = os.open(root / STATUS_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Run status must be a regular file')
        data = stream.read(256 * 1024 + 1)
    if len(data) > 256 * 1024:
        raise ValueError('Run status exceeds its size limit')
    try:
        run = json.loads(data)
        for key in ('argv', 'plan', 'batches'):
            if not isinstance(run[key], list) or any(not isinstance(item, str) for item in run[key]):
                raise ValueError('Invalid run status fields')
        if (run['state'] not in {'running', 'completed', 'failed', 'interrupted'} or
                type(run['stage']) is not int or not 0 <= run['stage'] < len(run['plan']) or
                type(run['pid']) is not int or not 0 < run['updated'] < float('inf') or
                not isinstance(run['cwd'], str) or not isinstance(run['message'], str)):
            raise ValueError('Invalid run status fields')
        return run
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise ValueError('Could not read saved run status') from error
