"""Small, dependency-free terminal menus over the canonical recovery CLI."""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import textwrap
import time

from .progress import progress_bar, remaining_time
from .run_status import STARTUP_DIAGNOSTICS, STATUS_NAME, command_prefix, resume_command, watch_command
from .tui_model import Settings, build_arguments, snapshot


def clean_text(value: object) -> str:
    """Display paths and logs as text, never as terminal control sequences."""
    return ''.join(c if c.isprintable() else ' ' for c in str(value))


def shorten_path(path: str, width: int) -> str:
    return '...' + path[-max(1, width - 3):] if len(path) > width else path


def phase_lines(progress: dict, width: int) -> list[str]:
    completed, total = progress['completed'], progress['total']
    fraction = progress['fraction']
    counts = f'{completed:,}' + (f'/{total:,}' if total is not None else '')
    counts += ' ' + clean_text(progress['unit'])
    if fraction is not None:
        percentage = min(99.9, fraction * 100) if fraction < 1 else 100.0
        counts += f'  {percentage:.1f}%'
    bar = progress_bar(fraction, max(3, min(22, width // 3)))
    state = clean_text(progress['status']).replace('_', ' ')
    if progress.get('historical'):
        state = 'saved' if state == 'finished' else 'saved ' + state
    label = clean_text(progress['label'])
    label_width = width - len(state) - 5
    if 3 < label_width < len(label):
        label = label[:label_width - 3].rstrip() + '...'
    lines = [f'{label}  /  {state}']
    lines.extend(textwrap.wrap(f'{bar}  {counts}', width))
    eta = progress.get('eta_seconds')
    if eta is not None and not (progress.get('historical') or progress.get('stale')):
        lines.append(f'ETA ~{remaining_time(eta)} for this batch')
    elif total is None:
        lines.append('Batch total unknown')
    elif total == 0:
        lines.append('No work queued')
    elif not progress.get('historical') and state in ('started', 'running') and fraction != 1:
        lines.append('Waiting for fresh progress' if progress.get('stale') else 'Measuring batch rate')
    return lines


def message_lines(message: object, width: int, max_lines: int = 3) -> list[str]:
    text = clean_text(message)
    limit = max(1, width - 3)
    lines = textwrap.wrap(text, limit, break_on_hyphens=False) or ['']
    if len(lines) <= max_lines:
        return lines
    lines = lines[:max_lines]
    suffix = ' ...'
    lines[-1] = lines[-1][:max(1, limit - len(suffix))].rstrip() + suffix
    return lines


class Application:
    def __init__(self, screen, terminal, settings: Settings, *, watch: bool = False,
                 no_progress: bool = False):
        self.screen, self.terminal, self.settings = screen, terminal, settings
        self.watching = False
        self.no_progress = no_progress
        self.selected = len(self.menu_rows()) - 2 if settings.case else 0
        self.message = ''
        self.workers = {}
        self.launch_errors = {}
        self.handoffs = {}
        self.command_scroll = None
        if watch:
            self.attach_watch()

    def write(self, y: int, text: object, *, selected: bool = False, strong: bool = False) -> None:
        height, width = self.screen.getmaxyx()
        if 0 <= y < height - 1 and width > 2:
            try:
                attributes = getattr(self.terminal, 'A_BOLD', 0) if strong else 0
                if selected:
                    attributes |= self.terminal.A_REVERSE
                self.screen.addnstr(y, 2, clean_text(text), width - 3, attributes)
            except self.terminal.error:
                # A resize can invalidate coordinates between getmaxyx and draw.
                pass

    def frame(self, title: str, footer: str) -> tuple[int, int]:
        self.screen.erase()
        height, width = self.screen.getmaxyx()
        self.write(1, f'VideoRebuild  /  {title}', strong=True)
        self.write(height - 3, '-' * max(0, width - 4))
        self.write(height - 2, footer)
        return height, width

    def menu_rows(self) -> list[str]:
        s = self.settings
        return [
            f'Case folder            : {s.case or "Choose a folder"}',
            f'Recovered files        : {s.input or "Optional file or folder"}',
            f'Raw image              : {s.image or "Optional image file"}',
            f'Unallocated policy     : {s.allocation_map or "All indexed ranges"}',
            f'Deep sample search     : {"On" if s.deep else "Off"}',
            f'Codec validation       : {"Off (structural export)" if s.reconstruct_only else "On (FFmpeg/ffprobe)"}',
            f'Second-tier fallback   : {"On" if s.include_recovered else "Off"}',
            f'Retry unresolved jobs  : {"On" if s.retry else "Off"}',
            f'Search workers         : {s.search_workers} (Enter cycles 1-8)',
            'Recover existing index',
            'Scan inputs only',
            'Scan + recover',
            'Watch existing case',
            'Quit',
        ]

    def draw_menu(self) -> None:
        height, width = self.frame('Recovery setup', 'Up/Down Move   Enter Select   Q Quit')
        rows = []
        headings = {0: 'Paths', 4: 'Recovery options', 9: 'Actions'}
        for index, label in enumerate(self.menu_rows()):
            if index in headings:
                rows.append((None, headings[index]))
            rows.append((index, label))
        cursor = next(i for i, (index, _) in enumerate(rows) if index == self.selected)
        available = max(1, height - 7)
        first = max(0, cursor - available + 1)
        for row, (index, label) in enumerate(rows[first:first + available], 3):
            if index is None:
                self.write(row, label, strong=True)
            else:
                selected = index == self.selected
                if index < 4:
                    name, value = label.split(': ', 1)
                    if width < 60:
                        name = name.rstrip()
                    label = f'{name}: {shorten_path(value, width - len(name) - 7)}'
                self.write(row, ('> ' if selected else '  ') + label, selected=selected)
        self.write(height - 4, self.message or 'Run in the background. Inputs stay read-only.')
        self.screen.refresh()

    def prompt(self, label: str, value: str = '') -> str | None:
        """Optional text entry for a path jump or new case name."""
        self.screen.timeout(-1)
        try:
            while True:
                height, width = self.frame(label, 'Enter: save  Esc: cancel  Ctrl-U: clear')
                self.write(4, 'Type a value without surrounding quotes.')
                self.write(6, '> ' + clean_text(value)[-max(1, width - 8):])
                self.screen.refresh()
                key = self.screen.get_wch()
                if key in ('\n', '\r', self.terminal.KEY_ENTER):
                    return value
                if key == '\x1b':
                    return None
                if key == '\x15':
                    value = ''
                elif key in ('\b', '\x7f', self.terminal.KEY_BACKSPACE):
                    value = value[:-1]
                elif isinstance(key, str) and key.isprintable():
                    value += key
        finally:
            self.screen.timeout(250)

    def edit(self, field: str, label: str) -> None:
        """PhotoRec-style selection: Enter navigates, C chooses a directory."""
        from .tui_browser import Browser
        browser = Browser(getattr(self.settings, field))
        directory_allowed = field in {'case', 'input'}
        message = ''
        self.screen.timeout(-1)
        try:
            while True:
                height, _ = self.frame(label + ' - filesystem browser',
                    'Up/Down: move  Enter/Right: open  Left: parent  Q/Esc: cancel')
                self.write(4, f'Directory: {browser.current}')
                choices = 'C: choose directory  ' if directory_allowed else 'Enter: choose file  '
                choices += 'G: go to path  R: refresh'
                if field == 'case':
                    choices += '  N: new case name'
                else:
                    choices += '  D: clear'
                self.write(5, choices)
                available = max(1, height - 12)
                first = max(0, browser.selected - available + 1)
                for row, entry in enumerate(browser.entries[first:first + available], 7):
                    kind = '[dir]' if entry.directory else '[file]' if entry.regular_file else '[other]'
                    self.write(row, f'{kind:<7} {entry.name}', selected=row - 7 + first == browser.selected)
                self.write(height - 5, f'Selected: {browser.entries[browser.selected].path}')
                self.write(height - 4, message or browser.error or 'Browsing changes no files. Selection returns to the menu.')
                self.screen.refresh()
                key = self.screen.get_wch()
                message = ''
                if key in ('q', 'Q', '\x1b'):
                    return
                if key in (self.terminal.KEY_UP, 'k'):
                    browser.selected = max(0, browser.selected - 1)
                elif key in (self.terminal.KEY_DOWN, 'j'):
                    browser.selected = min(len(browser.entries) - 1, browser.selected + 1)
                elif key in (getattr(self.terminal, 'KEY_NPAGE', -100),):
                    browser.selected = min(len(browser.entries) - 1, browser.selected + available)
                elif key in (getattr(self.terminal, 'KEY_PPAGE', -101),):
                    browser.selected = max(0, browser.selected - available)
                elif key in (self.terminal.KEY_LEFT, self.terminal.KEY_BACKSPACE, '\b', '\x7f'):
                    browser.enter(browser.current.parent)
                elif key in ('r', 'R'):
                    browser.refresh()
                elif key in ('g', 'G'):
                    value = self.prompt('Go to directory or file', str(browser.current))
                    self.screen.timeout(-1)
                    if value:
                        browser.jump(value)
                elif key in ('n', 'N') and field == 'case':
                    value = self.prompt('New case folder name (created when recovery starts)')
                    self.screen.timeout(-1)
                    if value is not None:
                        if not value or value in {'.', '..'} or Path(value).name != value or '/' in value:
                            message = 'Enter a single new folder name; do not include a path.'
                        else:
                            target = browser.current / value
                            if target.exists() or target.is_symlink():
                                message = 'That name already exists. Choose it in the list or use another name.'
                            else:
                                setattr(self.settings, field, str(target))
                                self.message = 'New case path selected; it will be created only when an operation starts.'
                                return
                elif key in ('d', 'D') and field != 'case':
                    setattr(self.settings, field, '')
                    self.message = ''
                    return
                elif key in ('c', 'C'):
                    if directory_allowed:
                        setattr(self.settings, field, str(browser.current))
                        self.message = ''
                        return
                    message = 'Choose a regular file with Enter; this field does not accept directories.'
                elif key in ('\n', '\r', self.terminal.KEY_ENTER, self.terminal.KEY_RIGHT):
                    entry = browser.entries[browser.selected]
                    if entry.directory:
                        browser.enter(entry.path)
                    elif key == self.terminal.KEY_RIGHT:
                        message = 'Right opens directories. Press Enter to choose a file.'
                    elif entry.regular_file and field != 'case':
                        try:
                            target = entry.path.resolve(strict=True)
                            if not target.is_file():
                                raise ValueError('Selection is no longer a regular file')
                            setattr(self.settings, field, str(target))
                            self.message = ''
                            return
                        except (OSError, RuntimeError, ValueError) as error:
                            message = f'Cannot select file: {error}. Refresh or choose another entry.'
                    else:
                        message = ('Choose a directory for the case.' if field == 'case' else
                                   'Choose a regular file or directory.' if field == 'input' else
                                   'Choose a regular file.')
        finally:
            self.screen.timeout(250)

    def review(self, arguments: list[str]) -> bool:
        """Require deliberate selection of Start; Enter initially cancels."""
        start = False
        offset = 0
        self.screen.timeout(-1)
        try:
            while True:
                height, width = self.frame('Review background job',
                                           'Left/Right Choose   Enter Confirm   Esc Cancel')
                command = shlex.join([*command_prefix(), *arguments])
                wrapped = textwrap.wrap(clean_text(command), max(10, width - 3), break_on_hyphens=False)
                available = max(1, height - 12)
                offset = min(offset, max(0, len(wrapped) - available))
                for row, line in enumerate(wrapped[offset:offset + available], 4):
                    self.write(row, line)
                can_start = height >= 18 and width >= 50
                if not can_start:
                    self.write(max(3, height - 8), 'Enlarge terminal to at least 50 x 18.')
                elif len(wrapped) > available:
                    self.write(height - 8, 'Up/Down Scroll command')
                self.write(height - 7, 'You can close the watch while the job runs.')
                self.write(height - 5, '  Cancel     > Start in background' if start else
                           '> Cancel       Start in background', selected=True)
                self.screen.refresh()
                key = self.screen.get_wch()
                if key in ('\x1b', 'q', 'Q'):
                    return False
                if key in (self.terminal.KEY_LEFT, self.terminal.KEY_RIGHT, '\t'):
                    start = not start
                elif key == self.terminal.KEY_UP:
                    offset = max(0, offset - 1)
                elif key == self.terminal.KEY_DOWN:
                    offset += 1
                elif key in ('\n', '\r', self.terminal.KEY_ENTER):
                    return start and can_start
        finally:
            self.screen.timeout(250)

    def execute(self, arguments: list[str]) -> None:
        """Start the same CLI runtime in its own session."""
        command = [*command_prefix(), *arguments]
        errors = tempfile.TemporaryFile()
        try:
            worker = subprocess.Popen(command, start_new_session=True, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=errors,
                                      env={**os.environ, STARTUP_DIAGNOSTICS: '1'})
        except BaseException:
            errors.close()
            raise
        self.attach_watch()
        case = self.settings.case
        self.workers[case] = worker, errors
        self.handoffs[case] = shlex.join(command)

    def attach_watch(self) -> None:
        self.settings.case = str(Path(self.settings.case).expanduser().absolute())
        self.handoffs.setdefault(self.settings.case, None)
        self.launch_errors.pop(self.settings.case, None)
        self.watching = True
        self.command_scroll = None

    def reap_workers(self) -> None:
        for case, (worker, errors) in list(self.workers.items()):
            code = worker.poll()
            if code is None:
                continue
            if code:
                errors.seek(0, os.SEEK_END)
                end = errors.tell()
                errors.seek(max(0, end - 4096), os.SEEK_SET)
                lines = errors.read().decode(errors='replace').splitlines()
                reason = lines[-1] if lines else f'Worker exited with code {code}'
                self.launch_errors[case] = worker.pid, clean_text(reason)
            errors.close()
            del self.workers[case]

    def handoff_lines(self, case: str) -> list[str]:
        lines = ['Watch again', watch_command(case, no_progress=self.no_progress)]
        if command := self.handoffs.get(case):
            lines.extend(['', 'Resume work if interrupted', command])
        return lines

    def finish(self) -> None:
        self.reap_workers()
        for _, errors in self.workers.values():
            errors.close()
        for case in self.handoffs:
            lines = self.handoff_lines(case)
            status_path = Path(case) / STATUS_NAME
            if status_path.is_file() or case in self.workers:
                lines[:0] = ['Case run status', str(status_path), '']
            print('\n' + '\n'.join(map(clean_text, lines)), flush=True)

    def launch(self, action: str) -> None:
        try:
            arguments = build_arguments(self.settings, action)
            if self.no_progress:
                arguments.insert(0, '--no-progress')
            observed = snapshot(self.settings.case)
            if observed['busy'] or str(Path(self.settings.case).expanduser().absolute()) in self.workers:
                self.message = 'Another process owns this case. Choose Watch existing case to observe it.'
                return
            if self.review(arguments):
                self.execute(arguments)
        except (OSError, ValueError) as error:
            self.message = clean_text(error)

    def draw_watch(self, observed: dict) -> None:
        case = observed['case']
        run = observed.get('run')
        worker = self.workers.get(self.settings.case)
        failure = self.launch_errors.get(self.settings.case)
        pid = run['pid'] if run else None
        starting = worker is not None and worker[0].pid != pid
        rejected = failure is not None and failure[0] != pid
        if run and not starting and not self.handoffs.get(case):
            self.handoffs[case] = resume_command(run)
        if self.command_scroll is not None:
            height, width = self.frame('Reconnect commands', 'Q Detach   C Back   Up/Down Scroll')
            lines = [part for line in self.handoff_lines(case)
                     for part in textwrap.wrap(clean_text(line), max(1, width - 3), break_on_hyphens=False) or ['']]
            capacity = max(1, height - 6)
            self.command_scroll = min(self.command_scroll, max(0, len(lines) - capacity))
            for row, line in enumerate(lines[self.command_scroll:self.command_scroll + capacity], 3):
                self.write(row, line)
            self.screen.refresh()
            return

        height, width = self.frame('Run monitor', 'Q Detach   R Refresh   C Commands')
        capacity = max(0, height - 6)
        busy = observed['busy']
        message = saved = ''
        if starting:
            state = 'Starting background job'
        elif rejected and not run:
            state, message = 'Launch failed', failure[1]
        elif not run:
            state = ('Case in use' if busy is True else 'Idle / outcome unknown' if busy is False else 'Waiting for case')
        else:
            running = 'Running in background' if run.get('detached') else 'Running'
            state = {'running': (running if busy else 'Interrupted / last saved state' if busy is False else
                                 'Writer state unavailable'),
                     'completed': 'Finished',
                     'failed': 'Failed', 'interrupted': 'Interrupted'}[run['state']]
            age = max(0, time.time() - run['updated'])
            saved = f'Saved {remaining_time(age)} ago' if age >= 1 else 'Saved just now'
            if len(state) + len(saved) + 2 <= width - 3:
                state = f'{state}  {saved}'
                saved = ''
            message = f'Launch failed / {failure[1]}' if rejected else run['message']
        self.write(3, state, strong=True)
        self.write(4, shorten_path(case, width - 3))
        content = []
        if message or observed['error'] and not starting:
            content.extend(message_lines(message or observed['error'], width))
        if run and not starting:
            content.append('')
            content.append('Run plan')
            for index, label in enumerate(run['plan']):
                if index < run['stage'] or run['state'] == 'completed':
                    mark = '[x]'
                elif index == run['stage']:
                    mark = ' > ' if run['state'] == 'running' and busy else ' ! '
                else:
                    mark = '[ ]'
                content.append(f'{mark} {label}')

        if not self.no_progress and not starting:
            progress = observed.get('progress', [])
            for item in progress[:2]:
                lines = phase_lines(item, max(1, width - 3))
                if len(content) + len(lines) + 3 > capacity:
                    break
                content.extend(['', *lines])
            if not progress:
                content.extend(['', 'Waiting for batch progress' if busy else 'No batch progress saved'])

        if run and run['state'] == 'completed' and not starting:
            content.extend(['', 'Reports  reports/index.html'])
        if saved:
            content.append(saved)
        free = observed['free_bytes']
        storage = f'{free / 1024**3:.1f} GiB free' if free is not None else 'free space unavailable'
        sources = observed['sources']
        content.extend(['', f'{sources if sources is not None else "Unknown"} indexed sources  |  {storage}'])
        counts = ', '.join(f'{clean_text(status)}={count:,}' for status, count in observed['jobs'].items())
        if counts:
            content.append(f'Case jobs  {counts}')
        if observed['log_mtime'] is not None:
            age = max(0, time.time() - observed['log_mtime'])
            content.append(f'run.log updated {remaining_time(age)} ago')
        for line in reversed(observed['log_lines']):
            if 'Progress: ' not in line and '"event": "startup"' not in line:
                content.append(line.split(' INFO ', 1)[-1])
                break
        for row, line in enumerate(content[:max(0, height - 8)], 5):
            self.write(row, line, strong=line == 'Run plan' or line.startswith(' > '))
        self.screen.refresh()

    def loop(self) -> int:
        self.screen.keypad(True)
        self.screen.timeout(250)
        try:
            self.terminal.curs_set(0)
        except self.terminal.error:
            pass
        if self.terminal.has_colors():
            try:
                self.terminal.use_default_colors()
            except self.terminal.error:
                pass
        observed, refreshed = None, 0.0
        while True:
            self.reap_workers()
            if self.watching:
                if observed is None or time.monotonic() - refreshed >= 2:
                    observed = snapshot(self.settings.case)
                    refreshed = time.monotonic()
                self.draw_watch(observed)
            else:
                self.draw_menu()
            try:
                key = self.screen.get_wch()
            except self.terminal.error:
                continue
            if self.watching:
                if key in ('q', 'Q', '\x1b'):
                    self.watching, observed = False, None
                    self.selected = len(self.menu_rows()) - 2
                    self.message = 'Watch detached. Select Watch existing case to reconnect.'
                elif key in ('r', 'R'):
                    observed = None
                elif key in ('c', 'C'):
                    self.command_scroll = 0 if self.command_scroll is None else None
                elif self.command_scroll is not None:
                    if key == self.terminal.KEY_DOWN:
                        self.command_scroll += 1
                    elif key == self.terminal.KEY_UP:
                        self.command_scroll = max(0, self.command_scroll - 1)
                continue
            if key in ('q', 'Q', '\x1b'):
                return 0
            if key in (self.terminal.KEY_UP, 'k'):
                self.selected = (self.selected - 1) % len(self.menu_rows())
            elif key in (self.terminal.KEY_DOWN, 'j', '\t'):
                self.selected = (self.selected + 1) % len(self.menu_rows())
            elif key in ('\n', '\r', self.terminal.KEY_ENTER, ' '):
                if self.selected < 4:
                    field = ('case', 'input', 'image', 'allocation_map')[self.selected]
                    self.edit(field, self.menu_rows()[self.selected].split(':')[0].strip())
                elif self.selected < 8:
                    field = ('deep', 'reconstruct_only', 'include_recovered', 'retry')[self.selected - 4]
                    setattr(self.settings, field, not getattr(self.settings, field))
                elif self.selected == 8:
                    self.settings.search_workers = self.settings.search_workers % 8 + 1
                elif self.selected < 12:
                    self.launch(('recover', 'scan', 'run')[self.selected - 9])
                elif self.selected == 12:
                    if self.settings.case:
                        self.attach_watch()
                    else:
                        self.message = 'Choose a case folder first.'
                else:
                    return 0


def run(case: Path | None = None, *, watch: bool = False, no_progress: bool = False) -> int:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print('ERROR: The TUI needs an interactive terminal. Use run/recover --help for scriptable commands.', file=sys.stderr)
        return 2
    if watch and case is None:
        print('ERROR: Watch mode needs --case PATH. Choose an existing case folder.', file=sys.stderr)
        return 2
    try:
        import curses
    except ImportError:
        print('ERROR: Python curses support is unavailable. Use the regular run/recover commands.', file=sys.stderr)
        return 2
    application = None

    def start(screen):
        nonlocal application
        application = Application(screen, curses, Settings(case=str(case) if case else ''),
                                  watch=watch, no_progress=no_progress)
        return application.loop()

    try:
        return curses.wrapper(start)
    except curses.error as error:
        print(f'ERROR: Could not use this terminal: {clean_text(error)}. Check TERM or use the regular CLI.', file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    finally:
        if application is not None:
            application.finish()
