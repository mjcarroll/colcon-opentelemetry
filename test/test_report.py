# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

import gzip
import json

from colcon_opentelemetry.report import duration
from colcon_opentelemetry.report import main
from colcon_opentelemetry.report import report
from colcon_opentelemetry.report import Run
from colcon_opentelemetry.report import trace_files

TRACE = '0af7651916cd43dd8448eb211c80319c'
MIN = 60 * 10**9


def _value(value):
    if isinstance(value, bool):
        return {'boolValue': value}
    if isinstance(value, int):
        return {'intValue': str(value)}
    if isinstance(value, float):
        return {'doubleValue': value}
    if isinstance(value, list):
        return {'arrayValue': {'values': [_value(v) for v in value]}}
    return {'stringValue': value}


def _span(span_id, name, start, end, parent=None, error=False, **attrs):
    span = {
        'traceId': TRACE, 'spanId': span_id, 'name': name,
        'startTimeUnixNano': str(start), 'endTimeUnixNano': str(end),
        'attributes': [{'key': k.replace('__', '.'), 'value': _value(v)}
                       for k, v in attrs.items()],
        'status': {'code': 2} if error else {}}
    if parent:
        span['parentSpanId'] = parent
    return span


def _write(path, spans, gz=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({'resourceSpans': [{
        'resource': {'attributes': [
            {'key': 'ros.distro', 'value': {'stringValue': 'rolling'}}]},
        'scopeSpans': [{'spans': spans}]}]}) + '\n'
    if gz:
        with gzip.open(str(path) + '.gz', 'wt') as f:
            f.write(line)
    else:
        path.write_text(line)


def _build(directory, zenoh_minutes, failed=False, flaky=(), gz=False):
    end = (1 + zenoh_minutes) * MIN
    pkg = {'colcon__verb': 'build'}
    spans = [
        _span('r', 'colcon build', 0, end, colcon__verb='build',
              colcon__packages__total=2, colcon__packages__failed=int(failed),
              colcon__parallelism=1.5,
              colcon__critical_path__duration=end / 1e9,
              colcon__critical_path__packages=['zenoh', 'rcl'],
              colcon__ccache__direct_cache_hit=90,
              colcon__ccache__cache_miss=10),
        _span('z', 'build zenoh', 0, zenoh_minutes * MIN, 'r',
              colcon__package__name='zenoh', colcon__result='success',
              colcon__ccache__misses=40, colcon__ccache__hits=2, **pkg),
        _span('c', 'build rcl', zenoh_minutes * MIN, end, 'r',
              colcon__package__name='rcl',
              colcon__result='failure' if failed else 'success', **pkg),
    ]
    test = [
        _span('t', 'colcon test', end, end + MIN, colcon__verb='test',
              colcon__packages__total=1, colcon__tests__total=5,
              colcon__tests__fail=0, colcon__tests__error=0),
        _span('tp', 'test rcl', end, end + MIN, 't', colcon__verb='test',
              colcon__package__name='rcl', colcon__result='success',
              colcon__tests__flaky_names=list(flaky)),
        _span('tc', 'test test_slow', end, end + MIN, 'tp',
              colcon__package__name='rcl', test__case__name='test_slow',
              test__case__result__status='pass', colcon__test__duration=60.0),
    ]
    _write(directory / 'build' / 'otel' / 'traces.jsonl', spans, gz=gz)
    _write(directory / 'test' / 'otel' / 'traces.jsonl', test)


def test_duration():
    assert duration(None) == '-'
    assert duration(45.2) == '45s'
    assert duration(725) == '12m 05s'
    assert duration(3720) == '1h 02m'
    assert duration(-90) == '-1m 30s'


def test_run_index(tmp_path):
    _build(tmp_path, 20, flaky=['test_x'], gz=True)
    run = Run(trace_files(str(tmp_path)))
    assert run.trace_ids == [TRACE]
    assert set(run.packages) == {'build', 'test'}
    assert run.packages['build']['zenoh'].duration == 1200
    assert run.ccache_rate('build') == 0.9
    assert run.flaky() == {('rcl', 'test_x')}
    assert ('rcl', 'test_slow') in run.tests


def test_tempo_document(tmp_path):
    path = tmp_path / 'trace.json'
    path.write_text(json.dumps({'trace': {'resourceSpans': [{
        'scopeSpans': [{'spans': [_span('a', 'x', 0, MIN)]}]}]}}))
    run = Run([str(path)])
    assert [s.name for s in run.spans] == ['x']
    # Tempo's base64 trace IDs
    span = dict(_span('a', 'x', 0, MIN), traceId='CvdlGRbNQ92ESOshHIAxnA==')
    path.write_text(json.dumps(
        {'batches': [{'scopeSpans': [{'spans': [span]}]}]}))
    assert Run([str(path)]).trace_ids == [TRACE]


def test_report_single(tmp_path, capsys):
    _build(tmp_path, 20)
    assert main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert out.startswith('# colcon run report')
    assert '| ccache hit rate | 90% |' in out
    assert '`zenoh` | 40 | 2 | 20m 00s |' in out
    assert '`rcl` | `test_slow` | 1m 00s |' in out


def test_report_compare(tmp_path):
    _build(tmp_path / 'a', 20)
    _build(tmp_path / 'b', 5, failed=True, flaky=['test_x'])
    output = tmp_path / 'report.md'
    assert main([str(tmp_path / 'a'), str(tmp_path / 'b'),
                 '-o', str(output)]) == 0
    out = output.read_text()
    assert '| wall time | 21m 00s | 6m 00s | -15m 00s (-71%) |' in out
    assert '`zenoh` | 20m 00s | 5m 00s | -15m 00s (-75%) |' in out
    assert '- build failed: `rcl` (new)' in out
    assert '- `rcl`: `test_x` (new)' in out


def test_report_origin(tmp_path):
    path = tmp_path / 'traces.jsonl'
    path.write_text(json.dumps({'resourceSpans': [{
        'resource': {'attributes': [
            {'key': k, 'value': {'stringValue': v}} for k, v in {
                'cicd.pipeline.name': 'ci_linux',
                'cicd.pipeline.run.id': '7',
                'cicd.pipeline.run.url.full': 'https://ci/job/ci_linux/7/',
                'ci.trigger': 'upstream', 'ci.started_by': 'user',
                'ci.user': 'someone', 'ci.upstream.job': 'ci_launcher',
                'ci.upstream.run.id': '3',
                'ci.upstream.url': 'https://ci/job/ci_launcher/3/',
            }.items()]},
        'scopeSpans': [{'spans': [_span('a', 'x', 0, MIN)]}]}]}) + '\n')
    out = report(Run([str(path)]))
    assert '- build: [ci_linux #7](https://ci/job/ci_linux/7/)' in out
    assert '- started: by [ci_launcher #3](https://ci/job/ci_launcher/3/), ' \
        'by hand (someone)' in out


def test_retried_ctest(tmp_path):
    spans = [
        _span('t', 'colcon test', 0, MIN, colcon__verb='test',
              colcon__packages__total=1),
        _span('p', 'test demo', 0, MIN, 't', colcon__package__name='demo',
              colcon__result='success'),
        _span('c1', 'ctest', 0, MIN // 2, 'p', error=True),
        _span('c2', 'ctest', MIN // 2, MIN, 'p'),
    ]
    _write(tmp_path / 'traces.jsonl', spans)
    out = report(Run([str(tmp_path / 'traces.jsonl')]))
    assert '- `demo`: 1 failed CTest run' in out
