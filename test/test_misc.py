# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

import json

from colcon_opentelemetry.file_exporter import to_otlp_json
from colcon_opentelemetry.run import _severity
from colcon_opentelemetry.run import command_name
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest)
import pytest


@pytest.mark.parametrize('cmd, name', [
    (['/usr/bin/cmake', '/ws/src/pkg', '-G', 'Ninja'], 'cmake'),
    (['/usr/bin/cmake', '--build', '/ws/build/pkg'], 'cmake --build'),
    (['ctest', '-C', 'Release', '-D', 'ExperimentalTest'],
     'ctest -C Release'),
    (['/v/bin/python', '-W', 'ignore:setup.py install is deprecated',
      'setup.py', 'egg_info', '--egg-base', 'x'],
     'python setup.py egg_info'),
    (['/usr/bin/python3', '-m', 'pytest', '--junit-xml=x'],
     'python3 -m pytest'),
    (['make', 'CFLAGS=-O2'], 'make'),
    ([], 'command'),
])
def test_command_name(cmd, name):
    assert command_name(cmd) == name


@pytest.mark.parametrize('line, severity', [
    ('foo.cpp:3:1: error: expected', 'ERROR'),
    ('CMake Error at CMakeLists.txt:3', 'ERROR'),
    ('[  FAILED  ] Foo.bar', 'ERROR'),
    ('Traceback (most recent call last):', 'ERROR'),
    ('foo.cpp:3:1: warning: unused', 'WARN'),
    ('-- Looking for strerror_r', 'INFO'),
    ('-- Performing Test HAVE_X - Failed', 'INFO'),
    ('0 errors', 'INFO'),
])
def test_severity(line, severity):
    assert _severity(line)[1] == severity


def test_otlp_json_ids_are_hex():
    request = ExportTraceServiceRequest()
    span = request.resource_spans.add().scope_spans.add().spans.add()
    span.trace_id = bytes.fromhex('0af7651916cd43dd8448eb211c80319c')
    span.span_id = bytes.fromhex('b7ad6b7169203331')
    span.kind = 1
    span.start_time_unix_nano = 1798020000000000000
    data = json.loads(to_otlp_json(request))
    out = data['resourceSpans'][0]['scopeSpans'][0]['spans'][0]
    assert out['traceId'] == '0af7651916cd43dd8448eb211c80319c'
    assert out['spanId'] == 'b7ad6b7169203331'
    assert out['kind'] == 1
    assert out['startTimeUnixNano'] == '1798020000000000000'


def test_file_metrics_only_export_changes(tmp_path):
    import json

    from colcon_opentelemetry.file_exporter import FileMetricExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import \
        PeriodicExportingMetricReader

    reader = PeriodicExportingMetricReader(
        FileMetricExporter(str(tmp_path)), export_interval_millis=3600000)
    provider = MeterProvider(metric_readers=[reader])
    duration = provider.get_meter('t').create_histogram('d')
    duration.record(1.0, {'pkg': 'a'})
    reader.force_flush()
    duration.record(2.0, {'pkg': 'b'})
    reader.force_flush()
    reader.force_flush()
    duration.record(3.0, {'pkg': 'a'})
    reader.force_flush()
    provider.shutdown()

    def packages(line):
        return [
            p['attributes'][0]['value']['stringValue']
            for rm in json.loads(line)['resourceMetrics']
            for sm in rm['scopeMetrics'] for m in sm['metrics']
            for p in m['histogram']['dataPoints']]

    lines = (tmp_path / 'metrics.jsonl').read_text().splitlines()
    # nothing changed in the third export, so it wrote no line
    assert [packages(line) for line in lines] == [['a'], ['b'], ['a']]


def test_replay_reads_plain_and_gzip(tmp_path, monkeypatch):
    import gzip
    import io

    from colcon_opentelemetry import replay

    (tmp_path / 'traces.jsonl').write_bytes(b'{"t":1}\n\n{"t":2}\n')
    with gzip.open(str(tmp_path / 'logs.jsonl.gz'), 'wb') as f:
        f.write(b'{"l":1}\n')
    sent = []

    def post(url, body, headers, timeout):
        sent.append((url, body.strip()))
        return 200, b'{}'

    monkeypatch.setattr(replay, '_post', post)
    assert replay.replay(str(tmp_path), 'http://c:4318/', out=io.StringIO()) \
        == 0
    assert sent == [
        ('http://c:4318/v1/traces', b'{"t":1}'),
        ('http://c:4318/v1/traces', b'{"t":2}'),
        ('http://c:4318/v1/logs', b'{"l":1}'),
    ]


def test_replay_labels_resources(tmp_path, monkeypatch):
    from colcon_opentelemetry import replay

    line = json.dumps({'resourceSpans': [{'resource': {'attributes': [
        {'key': 'host.name', 'value': {'stringValue': 'h'}},
        {'key': 'ci.trigger', 'value': {'stringValue': 'old'}}]},
        'scopeSpans': []}]})
    (tmp_path / 'traces.jsonl').write_text(line + '\n')
    sent = []
    monkeypatch.setattr(replay, '_post', lambda url, body, headers, t: (
        sent.append(json.loads(body)), (200, b'{}'))[1])
    assert replay.main([
        str(tmp_path), '--endpoint', 'http://c:4318',
        '--resource-attribute', 'ci.trigger=timer',
        '--resource-attribute', 'cicd.pipeline.run.id=233']) == 0
    attributes = sent[0]['resourceSpans'][0]['resource']['attributes']
    assert {a['key']: a['value']['stringValue'] for a in attributes} == {
        'host.name': 'h', 'ci.trigger': 'timer',
        'cicd.pipeline.run.id': '233'}
