# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

"""Turn the events of one colcon invocation into OpenTelemetry signals."""

import atexit
from collections import deque
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time

from colcon_core.event.command import Command
from colcon_core.event.command import CommandEnded
from colcon_core.event.job import JobEnded
from colcon_core.event.job import JobQueued
from colcon_core.event.job import JobSkipped
from colcon_core.event.job import JobStarted
from colcon_core.event.job import JobUnselected
from colcon_core.event.output import StderrLine
from colcon_core.event.output import StdoutLine
from colcon_core.event.test import TestFailure
from colcon_core.event_reactor import EventReactorShutdown
from colcon_core.location import get_log_path
from colcon_core.subprocess import SIGINT_RESULT
from colcon_core.logging import colcon_logger
from colcon_opentelemetry import ccache as ccache_stats
from colcon_opentelemetry import test_results
from colcon_opentelemetry.compat import SeverityNumber
from colcon_opentelemetry.resource import resource_attributes
from colcon_opentelemetry.telemetry import make_resource
from colcon_opentelemetry.telemetry import Telemetry
from opentelemetry import trace
from opentelemetry.metrics import Observation
from opentelemetry.trace import SpanKind
from opentelemetry.trace import Status
from opentelemetry.trace import StatusCode
from opentelemetry.trace.propagation.tracecontext import (
    TraceContextTextMapPropagator)

logger = colcon_logger.getChild(__name__)

# Values of colcon.result, from cicd.pipeline.task.run.result
SUCCESS = 'success'
FAILURE = 'failure'
CANCELLATION = 'cancellation'
SKIP = 'skip'

_ERROR_I = re.compile(r'\b(error|fatal)\b', re.IGNORECASE)
_ERROR = re.compile(
    r'\bFAILED\b|^Traceback \(most recent call last\)|Segmentation fault')
_WARNING = re.compile(r'\bwarning\b', re.IGNORECASE)

_DURATION_BUCKETS = (
    0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200,
    14400)

_FAILED_MODE_BUFFER = 20000
# a CTest result line: '  4/55 Test  #4: name ......***Failed   31.09 sec'
_CTEST_RESULT = re.compile(
    r'^\s*\d+/\d+ Test +#\d+: (\S+) [ .]*'
    r'(Passed|\*\*\*Failed|\*\*\*Timeout|\*\*\*Exception|'
    r'\*\*\*Not Run)')
_FLAKY_NAMES_MAX = 50
_ARGS_MAX = 64
_ARG_LEN_MAX = 512


def _severity(line):
    if _ERROR_I.search(line) or _ERROR.search(line):
        return SeverityNumber.ERROR, 'ERROR'
    if _WARNING.search(line):
        return SeverityNumber.WARN, 'WARN'
    return SeverityNumber.INFO, 'INFO'


def _clean(attributes):
    return {k: v for k, v in attributes.items() if v is not None}


def _args(cmd):
    return [str(a)[:_ARG_LEN_MAX] for a in list(cmd)[:_ARGS_MAX]]


def command_name(cmd):
    """
    Name a command span after the program and its leading short arguments.

    ``cmake --build /ws/build/pkg`` becomes ``cmake --build``.
    """
    if isinstance(cmd, str):
        cmd = cmd.split()
    if not cmd:
        return 'command'
    cmd = [str(c) for c in cmd]
    program = os.path.basename(cmd[0])
    if program.lower().startswith('python'):
        # python [options] -m module | script.py command
        for index, arg in enumerate(cmd[1:], 1):
            if arg == '-m' and index + 1 < len(cmd):
                return f'{program} -m {cmd[index + 1]}'
            if arg.endswith('.py'):
                words = [program, os.path.basename(arg)]
                if index + 1 < len(cmd) and not cmd[index + 1].startswith(
                    '-'
                ):
                    words.append(cmd[index + 1])
                return ' '.join(words)
            if arg in ('-c', '-'):
                return f'{program} {arg}'
    words = [program]
    for arg in cmd[1:3]:
        if '/' in arg or '\\' in arg or len(arg) > 30 or '=' in arg:
            break
        words.append(arg)
    return ' '.join(words)


# pytest's exit code when it collected no tests
_PYTEST_NO_TESTS = 5


def _is_pytest(cmd):
    words = command_name(cmd).split()
    return 'pytest' in words or words[0].startswith('pytest')


def _parent_context():
    """Extract the parent from the TRACEPARENT/TRACESTATE env carriers."""
    carrier = {}
    if os.environ.get('TRACEPARENT'):
        carrier['traceparent'] = os.environ['TRACEPARENT']
        if os.environ.get('TRACESTATE'):
            carrier['tracestate'] = os.environ['TRACESTATE']
    return TraceContextTextMapPropagator().extract(carrier)


def _ccache_stats():
    try:
        out = subprocess.run(
            ['ccache', '--print-stats'], capture_output=True, text=True,
            timeout=10, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    stats = {}
    for line in out.splitlines():
        key, _, value = line.partition('\t')
        if value.strip().isdigit():
            stats[key.strip()] = int(value)
    return stats


def _memory_utilization():
    try:
        with open('/proc/meminfo') as f:
            info = {}
            for line in f:
                key, _, value = line.partition(':')
                info[key] = int(value.split()[0])
        return 1.0 - info['MemAvailable'] / info['MemTotal']
    except (OSError, KeyError, ValueError, ZeroDivisionError, IndexError):
        return None


class _Job:

    __slots__ = (
        'name', 'type', 'path', 'build_path', 'dependencies', 'result_base',
        'start_ns',
        'end_ns', 'rc', 'result', 'span', 'ctx', 'commands', 'test_failures',
        'buffer', 'lines', 'ctest_outcomes', 'queue_wait', 'tests')

    def __init__(self, name):
        self.name = name
        self.type = None
        self.path = None
        self.build_path = None
        self.dependencies = set()
        self.result_base = None
        self.start_ns = None
        self.end_ns = None
        self.rc = None
        self.result = None
        self.span = None
        self.ctx = None
        self.commands = []
        self.test_failures = False
        self.buffer = None
        self.lines = {'stdout': 0, 'stderr': 0, 'WARN': 0, 'ERROR': 0}
        # CTest test name -> outcomes in order, across retries
        self.ctest_outcomes = {}
        self.queue_wait = None
        self.tests = None

    @property
    def duration(self):
        if self.start_ns is None or self.end_ns is None:
            return None
        return (self.end_ns - self.start_ns) / 1e9

    def attributes(self, verb):
        return _clean({
            'colcon.verb': verb,
            'colcon.package.name': self.name,
            'colcon.package.type': self.type,
            'colcon.package.path': self.path,
        })


class _ColconLogHandler(logging.Handler):
    """Forward colcon's own warnings and errors as log records."""

    def __init__(self, run):
        super().__init__(level=logging.WARNING)
        self._run = run

    def emit(self, record):
        if record.levelno >= logging.ERROR:
            severity = (SeverityNumber.ERROR, 'ERROR')
        else:
            severity = (SeverityNumber.WARN, 'WARN')
        try:
            message = record.getMessage()
        except Exception:  # noqa: B902
            return
        self._run.emit_log(
            int(record.created * 1e9), message, severity, self._run.root_ctx,
            {'colcon.logger': record.name})


class Run:
    """The telemetry of one colcon invocation, from start to shutdown."""

    def __init__(self, context, config):
        """
        Start the run: create the providers and the root span.

        Call from the main thread, before any job starts, so child
        processes inherit TRACEPARENT and the SIGTERM handler can be set.
        """
        self.config = config
        args = context.args
        self.verb = getattr(args, 'verb_name', None) or 'colcon'
        self.start_ns = time.time_ns()
        self.finished = False
        self._lock = threading.RLock()
        self._jobs = {}
        self._unselected = 0
        self._shutdown_seen = False
        self._event_errors = 0

        self.files_dir = self._files_dir(config)
        self.telemetry = Telemetry(
            config, make_resource(resource_attributes()), self.files_dir)
        self._instruments()

        self.root = self.telemetry.tracer.start_span(
            f'colcon {self.verb}', context=_parent_context(),
            kind=SpanKind.INTERNAL, start_time=self.start_ns,
            attributes=_clean({
                'colcon.verb': self.verb,
                'colcon.workspace': os.getcwd(),
                'colcon.build_base': getattr(args, 'build_base', None),
                'colcon.install_base': getattr(args, 'install_base', None),
                'colcon.executor': getattr(args, 'executor', None),
                'colcon.parallel_workers': getattr(
                    args, 'parallel_workers', None),
                'process.command_args': _args(sys.argv),
                'process.pid': os.getpid(),
            }))
        self.root_ctx = trace.set_span_in_context(self.root)
        self.trace_id = format(self.root.get_span_context().trace_id, '032x')

        # Child processes (tests instrumented with OpenTelemetry) nest
        # under this run through the same environment carrier
        self._saved_env = {
            k: os.environ.get(k) for k in ('TRACEPARENT', 'TRACESTATE')}
        carrier = {}
        TraceContextTextMapPropagator().inject(carrier, context=self.root_ctx)
        os.environ['TRACEPARENT'] = carrier['traceparent']
        if carrier.get('tracestate'):
            os.environ['TRACESTATE'] = carrier['tracestate']
        else:
            os.environ.pop('TRACESTATE', None)

        self._ccache_before = _ccache_stats() if config.ccache else None
        self._ccache_log = self._ccache_owned = None
        self._ccache = ccache_stats.Attribution()
        if config.ccache:
            self._start_ccache_log()
        self._log_handler = _ColconLogHandler(self)
        logging.getLogger('colcon').addHandler(self._log_handler)
        atexit.register(self._atexit)
        self._previous_sigterm = None
        self._install_sigterm_handler()

    # setup

    def _start_ccache_log(self):
        # ccache appends a block per call to this file: a file set by the
        # user is read from its current end and kept
        path = os.environ.get('CCACHE_STATSLOG')
        if not path:
            try:
                fd, path = tempfile.mkstemp(
                    prefix='colcon-ccache-', suffix='.log',
                    dir=self.files_dir if self.files_dir and os.path.isdir(
                        self.files_dir) else None)
                os.close(fd)
            except OSError:
                return
            self._ccache_owned = path
            self._saved_env['CCACHE_STATSLOG'] = None
            os.environ['CCACHE_STATSLOG'] = path
        self._ccache_log = ccache_stats.StatsLog(path)

    @staticmethod
    def _files_dir(config):
        if config.files_dir is None:
            return None
        if config.files_dir:
            return os.path.abspath(config.files_dir)
        log_path = get_log_path()
        if log_path is None:
            return None
        return os.path.abspath(os.path.join(str(log_path), 'otel'))

    def _instruments(self):
        meter = self.telemetry.meter

        def histogram(name, description):
            try:
                return meter.create_histogram(
                    name, unit='s', description=description,
                    explicit_bucket_boundaries_advisory=_DURATION_BUCKETS)
            except TypeError:  # pragma: no cover, SDK without advisory
                return meter.create_histogram(
                    name, unit='s', description=description)

        self.m_run_duration = histogram(
            'colcon.run.duration', 'Duration of a colcon invocation')
        self.m_package_duration = histogram(
            'colcon.package.duration', 'Duration of a package job')
        self.m_queue_wait = histogram(
            'colcon.package.queue_wait',
            'Time a package waited for a worker after its dependencies '
            'finished')
        self.m_packages = meter.create_counter(
            'colcon.packages', unit='{package}',
            description='Package jobs by result')
        self.m_tests = meter.create_counter(
            'colcon.tests', unit='{test}',
            description='Test cases by package and status')
        self.m_flaky = meter.create_counter(
            'colcon.tests.flaky', unit='{test}',
            description='CTest tests that failed, then passed on a retry')
        self.m_log_lines = meter.create_counter(
            'colcon.package.log_lines', unit='{line}',
            description='Package output lines by severity')
        self.m_critical_path = meter.create_gauge(
            'colcon.run.critical_path.duration', unit='s',
            description='Sum of package durations on the longest '
                        'dependency chain')
        self.m_parallelism = meter.create_gauge(
            'colcon.run.parallelism', unit='1',
            description='Package time divided by wall time')
        self.m_ccache = meter.create_counter(
            'colcon.ccache.requests', unit='{request}',
            description='ccache results during the run')
        self.m_package_ccache = meter.create_counter(
            'colcon.package.ccache.requests', unit='{request}',
            description='ccache calls by package and result')

        if hasattr(os, 'getloadavg'):
            def load_average(options):
                try:
                    yield Observation(os.getloadavg()[0])
                except OSError:
                    return
            meter.create_observable_gauge(
                'system.cpu.load_average.1m', callbacks=[load_average],
                unit='{run_queue_item}', description='1 minute load average')

        if _memory_utilization() is not None:
            def memory(options):
                value = _memory_utilization()
                if value is not None:
                    yield Observation(value)
            meter.create_observable_gauge(
                'system.memory.utilization', callbacks=[memory], unit='1',
                description='Fraction of memory not available')

    def _install_sigterm_handler(self):
        # Jenkins sends SIGTERM on timeout and abort: keep what ran so far,
        # including which packages were still running
        if not hasattr(signal, 'SIGTERM') or sys.platform == 'win32':
            return
        if threading.current_thread() is not threading.main_thread():
            return
        if signal.getsignal(signal.SIGTERM) not in (signal.SIG_DFL, None):
            return

        def on_sigterm(signum, frame):
            self.finish(cancelled='SIGTERM')
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTERM)

        try:
            signal.signal(signal.SIGTERM, on_sigterm)
            self._previous_sigterm = signal.SIG_DFL
        except (ValueError, OSError):  # pragma: no cover
            pass

    # events

    def on_event(self, event):
        """Process one event from the colcon event reactor."""
        with self._lock:
            if self.finished:
                return
            try:
                self._dispatch(event[0], event[1] if len(event) > 1 else None)
            except Exception as e:  # noqa: B902
                self._event_errors += 1
                if self._event_errors == 1:
                    logger.warning(
                        'colcon-opentelemetry failed to process '
                        f'{type(event[0]).__name__}: {e}', exc_info=True)

    def _dispatch(self, data, job):
        if isinstance(data, (StdoutLine, StderrLine)):
            self._on_output(data, job)
        elif isinstance(data, CommandEnded):
            self._on_command_ended(data, job)
        elif isinstance(data, Command):
            self._on_command(data, job)
        elif isinstance(data, JobQueued):
            self._job(data.identifier, job).dependencies = set(
                data.dependencies or ())
        elif isinstance(data, JobStarted):
            self._on_job_started(data, job)
        elif isinstance(data, JobEnded):
            self._on_job_ended(data, job)
        elif isinstance(data, TestFailure):
            self._job(data.identifier, job).test_failures = True
        elif isinstance(data, JobSkipped):
            self._on_job_skipped(data, job)
        elif isinstance(data, JobUnselected):
            self._unselected += 1
        elif isinstance(data, EventReactorShutdown):
            self._shutdown_seen = True

    def _job(self, identifier, job=None):
        state = self._jobs.get(identifier)
        if state is None:
            state = self._jobs[identifier] = _Job(identifier)
        if job is not None and state.type is None:
            task_context = getattr(job, 'task_context', None)
            pkg = getattr(task_context, 'pkg', None)
            if pkg is not None:
                state.type = getattr(pkg, 'type', None)
                path = getattr(pkg, 'path', None)
                state.path = str(path) if path is not None else None
            args = getattr(task_context, 'args', None)
            # colcon gives each package its own build base
            state.build_path = getattr(args, 'build_base', None)
            if self._ccache_log is not None:
                self._ccache.add_package(
                    state.name, state.path, state.build_path)
            state.result_base = getattr(args, 'test_result_base', None) or \
                getattr(args, 'build_base', None)
        return state

    def _identifier(self, job):
        return getattr(job, 'identifier', None) if job is not None else None

    def _on_job_started(self, data, job):
        state = self._job(data.identifier, job)
        state.start_ns = time.time_ns()
        ready = [self._jobs[d].end_ns for d in state.dependencies
                 if d in self._jobs and self._jobs[d].end_ns is not None]
        ready_ns = max(ready) if ready else self.start_ns
        state.queue_wait = max(state.start_ns - ready_ns, 0) / 1e9
        state.span = self.telemetry.tracer.start_span(
            f'{self.verb} {state.name}', context=self.root_ctx,
            start_time=state.start_ns, attributes=state.attributes(self.verb))
        state.ctx = trace.set_span_in_context(state.span)
        self.m_queue_wait.record(state.queue_wait, {'colcon.verb': self.verb})
        if self.config.logs == 'failed':
            state.buffer = deque(maxlen=_FAILED_MODE_BUFFER)

    def _on_command(self, data, job):
        state = self._jobs.get(self._identifier(job))
        if state is None or state.span is None:
            return
        span = self.telemetry.tracer.start_span(
            command_name(data.cmd), context=state.ctx,
            start_time=time.time_ns(), attributes=_clean({
                'process.command_args': _args(data.cmd),
                'process.executable.name': os.path.basename(str(data.cmd[0]))
                if data.cmd else None,
                'process.working_directory': str(data.cwd)
                if data.cwd else None,
                'colcon.package.name': state.name,
            }))
        state.commands.append(((tuple(map(str, data.cmd)), str(data.cwd)),
                               span))

    def _on_command_ended(self, data, job):
        state = self._jobs.get(self._identifier(job))
        if state is None:
            return
        key = (tuple(map(str, data.cmd)), str(data.cwd))
        for index in range(len(state.commands) - 1, -1, -1):
            if state.commands[index][0] == key:
                _, span = state.commands.pop(index)
                break
        else:
            return
        rc = data.returncode
        if isinstance(rc, int):
            span.set_attribute('process.exit.code', rc)
        if rc == _PYTEST_NO_TESTS and _is_pytest(data.cmd):
            # colcon treats a pytest run that collected no tests as passed
            span.set_attribute('colcon.test.no_tests_collected', True)
        elif rc not in (0, None):
            span.set_status(Status(StatusCode.ERROR, f'exit code {rc}'))
        span.end(end_time=time.time_ns())

    def _on_output(self, data, job):
        line = data.line
        if isinstance(line, bytes):
            line = line.decode('utf-8', errors='replace')
        line = line.rstrip('\r\n')
        if not line.strip():
            return
        stream = 'stderr' if isinstance(data, StderrLine) else 'stdout'
        severity = _severity(line)
        state = self._jobs.get(self._identifier(job))
        if state is not None:
            state.lines[stream] += 1
            if severity[1] != 'INFO':
                state.lines[severity[1]] += 1
            if self.verb == 'test' and 'Test' in line:
                match = _CTEST_RESULT.match(line)
                if match:
                    state.ctest_outcomes.setdefault(
                        match.group(1), []).append(
                            match.group(2) == 'Passed')

        mode = self.config.logs
        if mode == 'none' or (mode == 'stderr' and stream != 'stderr'):
            return
        now = time.time_ns()
        line = line[:self.config.log_line_max]
        attributes = {'log.iostream': stream, 'colcon.verb': self.verb}
        if state is not None:
            attributes['colcon.package.name'] = state.name
        if mode == 'failed':
            if state is not None and state.buffer is not None:
                state.buffer.append((now, line, severity, attributes))
                return
            if stream != 'stderr':
                return
        ctx = state.ctx if state is not None and state.ctx else self.root_ctx
        self.emit_log(now, line, severity, ctx, attributes)

    def emit_log(self, timestamp, body, severity, ctx, attributes):
        """Emit one log record in the span context ``ctx``."""
        self.telemetry.logger.emit(
            timestamp=timestamp, observed_timestamp=time.time_ns(),
            context=ctx, severity_number=severity[0],
            severity_text=severity[1], body=body, attributes=attributes)

    def _on_job_skipped(self, data, job):
        state = self._job(data.identifier, job)
        state.start_ns = state.end_ns = time.time_ns()
        state.result = SKIP
        span = self.telemetry.tracer.start_span(
            f'{self.verb} {state.name}', context=self.root_ctx,
            start_time=state.start_ns, attributes={
                **state.attributes(self.verb), 'colcon.result': SKIP})
        span.end(end_time=state.end_ns)
        self.m_packages.add(1, {'colcon.verb': self.verb,
                                'colcon.result': SKIP})

    def _on_job_ended(self, data, job, end_ns=None):
        state = self._job(data.identifier, job)
        if state.span is None or state.end_ns is not None:
            return
        state.end_ns = end_ns or time.time_ns()
        state.rc = data.rc
        if data.rc == SIGINT_RESULT:
            state.result = CANCELLATION
        elif data.rc:
            state.result = FAILURE
        else:
            state.result = SUCCESS

        for _, span in reversed(state.commands):
            span.set_status(Status(StatusCode.ERROR, 'did not finish'))
            span.end(end_time=state.end_ns)
        state.commands = []

        tests = None
        if self.verb == 'test':
            tests = state.tests = self._record_tests(state)
            if tests[test_results.FAIL] or tests[test_results.ERROR]:
                state.test_failures = True
        if state.test_failures and state.result == SUCCESS:
            state.result = FAILURE

        span = state.span
        span.set_attributes(_clean({
            'colcon.result': state.result,
            'colcon.test_failures': state.test_failures or None,
            'process.exit.code': data.rc if isinstance(data.rc, int)
            else None,
            'colcon.package.queue_wait': round(state.queue_wait, 3)
            if state.queue_wait is not None else None,
            'colcon.package.dependencies': len(state.dependencies),
            'colcon.log.stdout_lines': state.lines['stdout'],
            'colcon.log.stderr_lines': state.lines['stderr'],
            'colcon.log.warning_lines': state.lines['WARN'],
            'colcon.log.error_lines': state.lines['ERROR'],
        }))
        if tests is not None:
            span.set_attributes({
                f'colcon.tests.{key}': value for key, value in tests.items()})
        self._record_ccache(state)
        flaky = self._record_flaky(state)
        if flaky:
            span.set_attributes({
                'colcon.tests.flaky': len(flaky),
                'colcon.tests.flaky_names': flaky[:_FLAKY_NAMES_MAX]})
        if state.result in (FAILURE, CANCELLATION):
            reason = 'test failures' if state.test_failures and not data.rc \
                else f'exited with {data.rc}'
            span.set_status(Status(StatusCode.ERROR, reason))
        span.end(end_time=state.end_ns)

        labels = {'colcon.verb': self.verb, 'colcon.result': state.result}
        self.m_packages.add(1, labels)
        self.m_package_duration.record(state.duration, _clean({
            **labels, 'colcon.package.name': state.name,
            'colcon.package.type': state.type}))
        for severity in ('WARN', 'ERROR'):
            if state.lines[severity]:
                self.m_log_lines.add(state.lines[severity], {
                    'colcon.verb': self.verb,
                    'colcon.package.name': state.name,
                    'log.severity': severity.lower()})

        if state.buffer is not None:
            if state.result in (FAILURE, CANCELLATION):
                for timestamp, line, severity, attributes in state.buffer:
                    self.emit_log(
                        timestamp, line, severity, state.ctx, attributes)
            state.buffer = None

    def _record_ccache(self, state):
        if self._ccache_log is None:
            return
        self._ccache.add(self._ccache_log.read())
        counts = self._ccache.counts.get(state.name)
        if not counts:
            return
        hits, misses = counts[ccache_stats.HIT], counts[ccache_stats.MISS]
        state.span.set_attributes(_clean({
            'colcon.ccache.hits': hits,
            'colcon.ccache.misses': misses,
            'colcon.ccache.uncacheable': counts[ccache_stats.UNCACHEABLE],
            'colcon.ccache.hit_rate': round(hits / (hits + misses), 4)
            if hits + misses else None,
        }))
        for result, value in counts.items():
            if value:
                self.m_package_ccache.add(value, {
                    'colcon.verb': self.verb,
                    'colcon.package.name': state.name,
                    'ccache.result': result})

    def _record_flaky(self, state):
        """Report CTest tests that failed, then passed on a retry.

        ``--retest-until-pass`` reruns failed tests, and their result files
        keep only the last attempt: the failure is visible only in the output.
        """
        flaky = sorted(
            name for name, outcomes in state.ctest_outcomes.items()
            if outcomes[-1] and not all(outcomes))
        for index, name in enumerate(flaky):
            attempts = len(state.ctest_outcomes[name])
            self.emit_log(
                state.end_ns + index,
                f'flaky {name}: failed, then passed on attempt {attempts}',
                (SeverityNumber.WARN, 'WARN'), state.ctx, {
                    'colcon.package.name': state.name,
                    'colcon.verb': self.verb,
                    'colcon.event': 'test_flaky',
                    'test.case.name': name,
                    'colcon.test.attempts': attempts})
        if flaky:
            self.m_flaky.add(len(flaky), {'colcon.package.name': state.name})
        return flaky

    def _record_tests(self, state):
        counts = {
            'total': 0, test_results.PASS: 0, test_results.FAIL: 0,
            test_results.ERROR: 0, test_results.SKIPPED: 0}
        since = state.start_ns / 1e9 - 2 if state.start_ns else None
        try:
            cases = test_results.collect(state.result_base, since)
        except Exception as e:  # noqa: B902
            logger.warning(f'Reading test results of {state.name}: {e}')
            return counts
        tracer = self.telemetry.tracer
        cursor = state.start_ns
        mode = self.config.test_logs
        for index, case in enumerate(cases):
            counts['total'] += 1
            counts[case.status] += 1
            duration_ns = int(case.seconds * 1e9)
            if case.timestamp_ns is not None:
                start, timing = case.timestamp_ns, 'reported'
            else:
                start, timing = cursor, 'estimated'
            start = min(max(start, state.start_ns), state.end_ns)
            end = min(start + duration_ns, state.end_ns)
            if timing == 'estimated':
                cursor = end
            attributes = _clean({
                'colcon.package.name': state.name,
                'test.case.name': case.full_name,
                'test.suite.name': case.suite or None,
                'test.case.result.status': 'fail' if case.failed else 'pass',
                'colcon.test.status': case.status,
                'colcon.test.duration': round(case.seconds, 3),
            })
            ctx = state.ctx
            slow = case.seconds >= self.config.test_span_min_seconds
            if case.failed or slow:
                span = tracer.start_span(
                    f'test {case.full_name}', context=state.ctx,
                    start_time=start, attributes={
                        **attributes, 'colcon.test.timing': timing,
                        'colcon.test.result_file': case.source})
                if case.failed:
                    span.set_status(Status(
                        StatusCode.ERROR, (case.message or case.status)[:200]))
                span.end(end_time=end)
                ctx = trace.set_span_in_context(span)
            if mode == 'all' or (mode == 'failed' and case.failed):
                body = f'{case.status} {case.full_name} ({case.seconds:.3f}s)'
                if case.failed and case.message:
                    body += '\n' + case.message
                severity = (SeverityNumber.ERROR, 'ERROR') if case.failed \
                    else (SeverityNumber.INFO, 'INFO')
                # At the package end: Loki accepts these without reordering.
                # One nanosecond apart: Loki drops records that share time
                # and body, and CTest can list several tests of one name.
                self.emit_log(state.end_ns + index, body, severity, ctx, {
                    **attributes, 'colcon.verb': self.verb,
                    'colcon.event': 'test_result'})
        for status in (test_results.PASS, test_results.FAIL,
                       test_results.ERROR, test_results.SKIPPED):
            if counts[status]:
                self.m_tests.add(counts[status], {
                    'colcon.package.name': state.name,
                    'colcon.test.status': status})
        return counts

    # shutdown

    def _critical_path(self):
        best, previous = {}, {}
        done = [j for j in self._jobs.values()
                if j.duration is not None and j.result != SKIP]
        for job in sorted(done, key=lambda j: j.end_ns):
            before = [d for d in job.dependencies if d in best]
            prior = max(before, key=lambda d: best[d], default=None)
            best[job.name] = job.duration + (best[prior] if prior else 0.0)
            previous[job.name] = prior
        if not best:
            return 0.0, []
        name = max(best, key=best.get)
        total = best[name]
        path = []
        while name:
            path.append(name)
            name = previous[name]
        return total, list(reversed(path))

    def _atexit(self):
        self.finish(cancelled=None if self._shutdown_seen else 'exit')

    def finish(self, cancelled=None):
        """
        End the run: close open spans, record totals and flush.

        :param cancelled: why the run stopped early, or None if it ended
          normally
        """
        with self._lock:
            if self.finished:
                return
            self.finished = True
        try:
            self._finish(cancelled)
        finally:
            for key, value in self._saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            logging.getLogger('colcon').removeHandler(self._log_handler)
            if self._ccache_owned:
                try:
                    os.remove(self._ccache_owned)
                except OSError:
                    pass
            if self._previous_sigterm is not None:
                try:
                    signal.signal(signal.SIGTERM, self._previous_sigterm)
                except ValueError:
                    pass  # not the main thread: the handler stays a no-op
            try:
                atexit.unregister(self._atexit)
            except Exception:  # noqa: B902 pragma: no cover
                pass
            self.telemetry.shutdown(self.config.shutdown_timeout)

    def _finish(self, cancelled):
        end_ns = time.time_ns()
        # Packages still running: hung or cut off by a timeout
        for state in self._jobs.values():
            if state.span is not None and state.end_ns is None:
                state.span.set_attribute('colcon.still_running', True)
                self._on_job_ended(
                    JobEnded(state.name, SIGINT_RESULT), None, end_ns=end_ns)

        results = {SUCCESS: 0, FAILURE: 0, CANCELLATION: 0, SKIP: 0}
        tests = {'total': 0, 'fail': 0, 'error': 0, 'skipped': 0}
        busy = 0.0
        for state in self._jobs.values():
            if state.result in results:
                results[state.result] += 1
            busy += state.duration or 0.0
            for key in tests:
                tests[key] += (state.tests or {}).get(key, 0)

        wall = max((end_ns - self.start_ns) / 1e9, 1e-9)
        critical, path = self._critical_path()
        if cancelled:
            result = CANCELLATION
        elif results[FAILURE] or results[CANCELLATION]:
            result = FAILURE
        else:
            result = SUCCESS

        attributes = {
            'colcon.result': result,
            'colcon.packages.total': sum(results.values()),
            'colcon.packages.succeeded': results[SUCCESS],
            'colcon.packages.failed': results[FAILURE],
            'colcon.packages.cancelled': results[CANCELLATION],
            'colcon.packages.skipped': results[SKIP],
            'colcon.packages.unselected': self._unselected,
            'colcon.parallelism': round(busy / wall, 2),
            'colcon.critical_path.duration': round(critical, 3),
            'colcon.critical_path.packages': path,
        }
        if self.verb == 'test':
            attributes.update({
                f'colcon.tests.{key}': value for key, value in tests.items()})
        if cancelled:
            attributes['colcon.cancelled_by'] = cancelled
        ccache = self._ccache_delta()
        if ccache:
            attributes.update(
                {f'colcon.ccache.{k}': v for k, v in ccache.items()})
            for key in ('direct_cache_hit', 'preprocessed_cache_hit',
                        'remote_storage_hit', 'cache_miss'):
                if ccache.get(key):
                    self.m_ccache.add(ccache[key], {
                        'colcon.verb': self.verb, 'ccache.result': key})
        if self._ccache_log is not None:
            self._ccache.add(self._ccache_log.read())
            unattributed = sum(self._ccache.unattributed.values())
            if self._ccache.counts or unattributed:
                attributes['colcon.ccache.unattributed'] = unattributed
        self.root.set_attributes(attributes)
        if result != SUCCESS:
            self.root.set_status(Status(StatusCode.ERROR, result))
        self.root.end(end_time=end_ns)

        labels = {'colcon.verb': self.verb, 'colcon.result': result}
        self.m_run_duration.record(wall, labels)
        self.m_critical_path.set(critical, {'colcon.verb': self.verb})
        self.m_parallelism.set(busy / wall, {'colcon.verb': self.verb})

        message = f'OpenTelemetry trace {self.trace_id}'
        if self.config.trace_url:
            message += ': ' + self.config.trace_url.replace(
                '{trace_id}', self.trace_id)
        if self.files_dir:
            message += f' (files in {self.files_dir})'
        print(message, flush=True)

    def _ccache_delta(self):
        if not self._ccache_before:
            return None
        after = _ccache_stats()
        if not after:
            return None
        return {
            key: value - self._ccache_before.get(key, 0)
            for key, value in after.items()
            if key in ('direct_cache_hit', 'preprocessed_cache_hit',
                       'remote_storage_hit', 'remote_storage_miss',
                       'cache_miss', 'compile_failed', 'uncacheable_call',
                       'called_for_link', 'files_in_cache',
                       'cache_size_kibibyte')}
