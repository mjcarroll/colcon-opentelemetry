# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

import json
import os
from types import SimpleNamespace

from colcon_core.event import test as test_event
from colcon_core.event.command import Command
from colcon_core.event.command import CommandEnded
from colcon_core.event.job import JobEnded
from colcon_core.event.job import JobQueued
from colcon_core.event.job import JobSkipped
from colcon_core.event.job import JobStarted
from colcon_core.event.output import StderrLine
from colcon_core.event.output import StdoutLine
from colcon_core.event_reactor import EventReactorShutdown
from colcon_opentelemetry.event_handler import OpenTelemetryEventHandler
import pytest

from .test_test_results import PYTEST

PARENT_TRACE = '0af7651916cd43dd8448eb211c80319c'
PARENT_SPAN = 'b7ad6b7169203331'


@pytest.fixture
def env(tmp_path, monkeypatch):
    for var in list(os.environ):
        if var.startswith(('OTEL_', 'COLCON_OTEL', 'TRACE', 'JENKINS_',
                           'GITHUB_', 'GITLAB_')):
            monkeypatch.delenv(var)
    monkeypatch.setenv('COLCON_OTEL_FILES', str(tmp_path / 'otel'))
    monkeypatch.setenv('COLCON_OTEL_TEST_SPAN_MIN_SECONDS', '0.5')
    return tmp_path


def _job(name, build_base, pkg_type='ros.ament_cmake'):
    return SimpleNamespace(identifier=name, task_context=SimpleNamespace(
        pkg=SimpleNamespace(name=name, type=pkg_type, path=f'/src/{name}'),
        args=SimpleNamespace(build_base=str(build_base),
                             test_result_base=None)))


def _handler(verb, event_handlers=None):
    handler = OpenTelemetryEventHandler()
    handler.EVENT_HANDLER_NAME = 'otel'
    handler.context = SimpleNamespace(args=SimpleNamespace(
        verb_name=verb, event_handlers=event_handlers, build_base='build'))
    return handler


def _read(directory, name, outer, inner, items):
    out = []
    path = os.path.join(str(directory), name)
    with open(path) as f:
        for line in f:
            for resource in json.loads(line)[outer]:
                for scope in resource[inner]:
                    out += scope[items]
    return out


def _attrs(item):
    return {a['key']: next(iter(a['value'].values()))
            for a in item.get('attributes', [])}


def _spans(directory):
    return _read(directory, 'traces.jsonl', 'resourceSpans', 'scopeSpans',
                 'spans')


def _logs(directory):
    return _read(directory, 'logs.jsonl', 'resourceLogs', 'scopeLogs',
                 'logRecords')


def _metrics(directory):
    return {m['name']: m for m in _read(
        directory, 'metrics.jsonl', 'resourceMetrics', 'scopeMetrics',
        'metrics')}


def test_test_run(env, monkeypatch):
    monkeypatch.setenv('TRACEPARENT', f'00-{PARENT_TRACE}-{PARENT_SPAN}-01')
    handler = _handler('test')
    # the run exports itself as the parent of child processes
    assert os.environ['TRACEPARENT'].startswith(f'00-{PARENT_TRACE}-')
    assert PARENT_SPAN not in os.environ['TRACEPARENT']

    base = env / 'build'
    lib, app = _job('lib', base / 'lib'), _job('app', base / 'app')
    handler((JobQueued('lib', set()), lib))
    handler((JobQueued('app', {'lib'}), app))
    handler((JobStarted('lib'), lib))
    pytest_cmd = ['/usr/bin/python3', '-m', 'pytest', '--junit-xml=x']
    handler((Command(pytest_cmd, cwd='/s/lib'), lib))
    handler((CommandEnded(pytest_cmd, cwd='/s/lib', returncode=5), lib))
    handler((JobEnded('lib', 0), lib))
    handler((JobStarted('app'), app))
    handler((Command(['ctest', '-C', 'Release'], cwd='/b/app'), app))
    handler((StdoutLine(b'Test #1: test_ok ... Passed\n'), app))
    handler((StderrLine('foo.cpp:1:2: warning: unused\n'), app))
    os.makedirs(str(base / 'app' / 'test_results' / 'app'))
    (base / 'app' / 'test_results' / 'app' / 'pytest.xml').write_text(PYTEST)
    handler((CommandEnded(['ctest', '-C', 'Release'], cwd='/b/app',
                          returncode=8), app))
    handler((test_event.TestFailure('app'), app))
    handler((JobEnded('app', 0), app))
    handler((EventReactorShutdown(), None))
    assert os.environ['TRACEPARENT'] == f'00-{PARENT_TRACE}-{PARENT_SPAN}-01'

    out = env / 'otel'
    spans = {s['name']: s for s in _spans(out)}
    root = spans['colcon test']
    assert root['traceId'] == PARENT_TRACE
    assert root['parentSpanId'] == PARENT_SPAN
    assert root['status']['code'] == 2
    root_attrs = _attrs(root)
    assert root_attrs['colcon.result'] == 'failure'
    assert root_attrs['colcon.tests.total'] == '3'
    assert root_attrs['colcon.tests.fail'] == '1'
    assert root_attrs['colcon.tests.error'] == '1'
    assert root_attrs['colcon.critical_path.packages'] == {
        'values': [{'stringValue': 'lib'}, {'stringValue': 'app'}]}

    app_span = spans['test app']
    assert app_span['parentSpanId'] == root['spanId']
    assert app_span['status']['code'] == 2
    app_attrs = _attrs(app_span)
    assert app_attrs['colcon.result'] == 'failure'
    assert app_attrs['colcon.test_failures'] is True
    assert app_attrs['colcon.log.warning_lines'] == '1'
    assert app_attrs['colcon.package.type'] == 'ros.ament_cmake'

    command = spans['ctest -C Release']
    assert command['parentSpanId'] == app_span['spanId']
    assert _attrs(command)['process.exit.code'] == '8'
    # pytest collecting no tests is not an error, as colcon sees it
    pytest_span = spans['python3 -m pytest']
    assert pytest_span['status'].get('code', 0) == 0
    assert _attrs(pytest_span)['colcon.test.no_tests_collected'] is True

    # failed tests and slow ones get spans, fast passing ones do not
    assert spans['test test.test_c.test_bad']['parentSpanId'] == \
        app_span['spanId']
    assert 'test test.test_c.test_broken' in spans
    assert 'test test.test_c.test_ok' not in spans

    logs = _logs(out)
    output = [r for r in logs if 'log.iostream' in _attrs(r)]
    assert [r['body']['stringValue'] for r in output] == [
        'Test #1: test_ok ... Passed', 'foo.cpp:1:2: warning: unused']
    assert [r['severityText'] for r in output] == ['INFO', 'WARN']
    assert all(r['spanId'] == app_span['spanId'] for r in output)
    results = [r for r in logs
               if _attrs(r).get('colcon.event') == 'test_result']
    assert len(results) == 3
    # distinct times, or Loki drops same-named cases as duplicates
    assert len({r['timeUnixNano'] for r in results}) == 3
    bad = [r for r in results
           if _attrs(r)['test.case.name'] == 'test.test_c.test_bad'][0]
    assert bad['spanId'] == spans['test test.test_c.test_bad']['spanId']
    assert 'one is not two' in bad['body']['stringValue']

    metrics = _metrics(out)
    tests = {(_attrs(p)['colcon.test.status']): p['asInt']
             for p in metrics['colcon.tests']['sum']['dataPoints']}
    assert tests == {'pass': '1', 'fail': '1', 'error': '1'}
    assert 'colcon.package.duration' in metrics
    assert 'colcon.run.critical_path.duration' in metrics


def test_build_run_failed_mode_and_skip(env, monkeypatch):
    monkeypatch.setenv('COLCON_OTEL_LOGS', 'failed')
    handler = _handler('build')
    assert 'TRACEPARENT' in os.environ
    good, bad = _job('good', env / 'g'), _job('bad', env / 'b')
    dep = _job('dep', env / 'd')
    for job in (good, bad):
        handler((JobQueued(job.identifier, set()), job))
    handler((JobQueued('dep', {'bad'}), dep))
    handler((JobStarted('good'), good))
    handler((StdoutLine('quiet success\n'), good))
    handler((JobEnded('good', 0), good))
    handler((JobStarted('bad'), bad))
    handler((StderrLine('bad.c:1: error: nope\n'), bad))
    handler((JobEnded('bad', 2), bad))
    handler((JobSkipped('dep'), dep))
    handler((EventReactorShutdown(), None))

    out = env / 'otel'
    spans = {s['name']: s for s in _spans(out)}
    assert spans['colcon build']['traceId'] != PARENT_TRACE
    assert 'parentSpanId' not in spans['colcon build']
    assert _attrs(spans['build bad'])['colcon.result'] == 'failure'
    assert _attrs(spans['build bad'])['process.exit.code'] == '2'
    assert _attrs(spans['build dep'])['colcon.result'] == 'skip'
    assert _attrs(spans['colcon build'])['colcon.packages.skipped'] == '1'
    bodies = [r['body']['stringValue'] for r in _logs(out)]
    # only the failed package's output, and it is classified
    assert bodies == ['bad.c:1: error: nope']


def test_still_running_at_shutdown(env):
    handler = _handler('test')
    hung = _job('hung', env / 'h')
    handler((JobQueued('hung', set()), hung))
    handler((JobStarted('hung'), hung))
    handler((Command(['ctest'], cwd='/x'), hung))
    handler._run.finish(cancelled='SIGTERM')
    spans = {s['name']: s for s in _spans(env / 'otel')}
    attrs = _attrs(spans['test hung'])
    assert attrs['colcon.still_running'] is True
    assert attrs['colcon.result'] == 'cancellation'
    assert spans['ctest']['status']['code'] == 2
    root = _attrs(spans['colcon test'])
    assert root['colcon.result'] == 'cancellation'
    assert root['colcon.cancelled_by'] == 'SIGTERM'


def test_disabled(env, monkeypatch):
    handler = _handler('build', event_handlers=['otel-'])
    assert handler._run is None
    monkeypatch.setenv('COLCON_OTEL', '0')
    assert OpenTelemetryEventHandler().enabled is False
    monkeypatch.delenv('COLCON_OTEL')
    monkeypatch.setenv('OTEL_SDK_DISABLED', 'true')
    assert OpenTelemetryEventHandler().enabled is False
    # listing handlers for --help sets no context and starts nothing
    handler = OpenTelemetryEventHandler()
    handler.context = None
    assert handler._run is None
    assert not (env / 'otel').exists()


def test_flaky_ctest(env):
    handler = _handler('test')
    pkg = _job('pkg', env / 'build' / 'pkg')
    handler((JobQueued('pkg', set()), pkg))
    handler((JobStarted('pkg'), pkg))
    # the first ctest run, then the --retest-until-pass rerun
    for line in (
        '1/3 Test #1: stable ..........   Passed    0.50 sec',
        '2/3 Test #2: flaky_one ........***Failed   31.09 sec',
        '3/3 Test #3: broken ..........***Timeout  60.00 sec',
        '1/2 Test #2: flaky_one ........   Passed    1.00 sec',
        '2/2 Test #3: broken ..........***Timeout  60.00 sec',
        '      2 - flaky_one (Failed)',
    ):
        handler((StdoutLine(line + '\n'), pkg))
    handler((JobEnded('pkg', 0), pkg))
    handler((EventReactorShutdown(), None))

    out = env / 'otel'
    span = {s['name']: s for s in _spans(out)}['test pkg']
    assert _attrs(span)['colcon.tests.flaky'] == '1'
    assert _attrs(span)['colcon.tests.flaky_names'] == {
        'values': [{'stringValue': 'flaky_one'}]}
    flaky = [r for r in _logs(out)
             if _attrs(r).get('colcon.event') == 'test_flaky']
    assert [r['body']['stringValue'] for r in flaky] == [
        'flaky flaky_one: failed, then passed on attempt 2']
    assert flaky[0]['severityText'] == 'WARN'
    points = _metrics(out)['colcon.tests.flaky']['sum']['dataPoints']
    assert [(p['asInt'], _attrs(p)) for p in points] == [
        ('1', {'colcon.package.name': 'pkg'})]


def test_ccache_per_package(env, monkeypatch):
    monkeypatch.setenv('COLCON_OTEL_CCACHE', '1')
    monkeypatch.delenv('CCACHE_STATSLOG', raising=False)
    monkeypatch.setattr(
        'colcon_opentelemetry.run._ccache_stats', lambda: None)
    handler = _handler('build')
    log = os.environ['CCACHE_STATSLOG']
    a, b = _job('a', env / 'build' / 'a'), _job('b', env / 'build' / 'b')
    for job in (a, b):
        handler((JobQueued(job.identifier, set()), job))
        handler((JobStarted(job.identifier), job))
    with open(log, 'a') as f:
        f.write('# /src/a/x.c\ncache_miss\n'
                '# /src/a/y.c\ndirect_cache_hit\n'
                f'# {env}/build/a/gen.cpp\ndirect_cache_hit\n'
                '# /src/b/z.c\ncache_miss\n'
                '# /elsewhere.c\ncache_miss\n')
    handler((JobEnded('a', 0), a))
    handler((JobEnded('b', 0), b))
    handler((EventReactorShutdown(), None))

    spans = {s['name']: _attrs(s) for s in _spans(env / 'otel')}
    assert spans['build a']['colcon.ccache.hits'] == '2'
    assert spans['build a']['colcon.ccache.misses'] == '1'
    assert spans['build a']['colcon.ccache.hit_rate'] == 0.6667
    assert spans['build b']['colcon.ccache.misses'] == '1'
    assert spans['colcon build']['colcon.ccache.unattributed'] == '1'
    points = _metrics(env / 'otel')[
        'colcon.package.ccache.requests']['sum']['dataPoints']
    assert sorted(
        (_attrs(p)['colcon.package.name'], _attrs(p)['ccache.result'],
         p['asInt']) for p in points) == [
        ('a', 'hit', '2'), ('a', 'miss', '1'), ('b', 'miss', '1')]
    # the run's own statistics log is removed and the variable restored
    assert not os.path.exists(log)
    assert 'CCACHE_STATSLOG' not in os.environ
