# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

"""
Exporters that append OTLP JSON to files, one request per line.

This is the format the OpenTelemetry Collector's ``otlpjsonfile`` receiver
and ``file`` exporter use, and what ``colcon-otel-replay`` sends. CI jobs
can archive the files and have them ingested later, for builds that cannot
reach a collector while they run.
"""

import base64
import json
import os
import threading

from colcon_opentelemetry.compat import encode_logs
from colcon_opentelemetry.compat import LogRecordExporter
from colcon_opentelemetry.compat import LogRecordExportResult
from google.protobuf.json_format import MessageToDict
from opentelemetry.exporter.otlp.proto.common.metrics_encoder import (
    encode_metrics)
from opentelemetry.exporter.otlp.proto.common.trace_encoder import (
    encode_spans)
from opentelemetry.sdk.metrics.export import MetricExporter
from opentelemetry.sdk.metrics.export import MetricExportResult
from opentelemetry.sdk.trace.export import SpanExporter
from opentelemetry.sdk.trace.export import SpanExportResult

TRACES_FILE = 'traces.jsonl'
METRICS_FILE = 'metrics.jsonl'
LOGS_FILE = 'logs.jsonl'

# OTLP JSON writes these ids as hex, not the protobuf JSON default base64
_HEX_ID_KEYS = frozenset(('traceId', 'spanId', 'parentSpanId'))


def _hex_ids(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _HEX_ID_KEYS and isinstance(item, str):
                value[key] = base64.b64decode(item).hex()
            else:
                _hex_ids(item)
    elif isinstance(value, list):
        for item in value:
            _hex_ids(item)
    return value


def to_otlp_json(message):
    """Return an OTLP protobuf request as an OTLP JSON string."""
    data = MessageToDict(message, use_integers_for_enums=True)
    return json.dumps(_hex_ids(data), separators=(',', ':'))


class _JsonLinesFile:

    def __init__(self, path):
        self._path = path
        self._lock = threading.Lock()
        self._file = None

    def write(self, message):
        line = to_otlp_json(message)
        with self._lock:
            if self._file is None:
                os.makedirs(os.path.dirname(self._path) or '.', exist_ok=True)
                self._file = open(self._path, 'a', encoding='utf-8')
            self._file.write(line + '\n')
            self._file.flush()

    def close(self):
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None


class FileSpanExporter(SpanExporter):
    """Append spans to ``traces.jsonl``."""

    def __init__(self, directory):  # noqa: D107
        self._out = _JsonLinesFile(os.path.join(directory, TRACES_FILE))

    def export(self, spans):  # noqa: D102
        try:
            self._out.write(encode_spans(spans))
        except OSError:
            return SpanExportResult.FAILURE
        return SpanExportResult.SUCCESS

    def shutdown(self):  # noqa: D102
        self._out.close()

    def force_flush(self, timeout_millis=30000):  # noqa: D102
        return True


class FileLogExporter(LogRecordExporter):
    """Append log records to ``logs.jsonl``."""

    def __init__(self, directory):  # noqa: D107
        self._out = _JsonLinesFile(os.path.join(directory, LOGS_FILE))

    def export(self, batch):  # noqa: D102
        try:
            self._out.write(encode_logs(batch))
        except OSError:
            return LogRecordExportResult.FAILURE
        return LogRecordExportResult.SUCCESS

    def shutdown(self):  # noqa: D102
        self._out.close()

    def force_flush(self, timeout_millis=30000):  # noqa: D102
        return True


_POINT_KINDS = (
    'sum', 'gauge', 'histogram', 'exponential_histogram', 'summary')


def _has_points(metric):
    kind = metric.WhichOneof('data')
    return kind not in _POINT_KINDS or len(getattr(metric, kind).data_points)


def _prune(repeated, keep):
    for i in reversed(range(len(repeated))):
        if not keep(repeated[i]):
            del repeated[i]


class FileMetricExporter(MetricExporter):
    """
    Append metrics to ``metrics.jsonl``.

    Temporality stays cumulative, but a data point whose value has not
    changed since the last export is left out. Otherwise every export
    repeats every package's series, which made a full ROS 2 run's metrics
    about 100 MB.
    """

    def __init__(self, directory):  # noqa: D107
        super().__init__()
        self._out = _JsonLinesFile(os.path.join(directory, METRICS_FILE))
        self._last = {}

    def export(  # noqa: D102
        self, metrics_data, timeout_millis=10000, **kwargs,
    ):
        request = encode_metrics(metrics_data)
        if not self._drop_unchanged(request):
            return MetricExportResult.SUCCESS
        try:
            self._out.write(request)
        except OSError:
            return MetricExportResult.FAILURE
        return MetricExportResult.SUCCESS

    def _drop_unchanged(self, request):
        """Remove unchanged data points; return the number kept."""
        kept = 0
        for resource in request.resource_metrics:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    kind = metric.WhichOneof('data')
                    if kind not in _POINT_KINDS:
                        continue
                    points = getattr(metric, kind).data_points
                    for i in reversed(range(len(points))):
                        point = points[i]
                        key = (
                            scope.scope.name, metric.name, b''.join(
                                a.SerializeToString(deterministic=True)
                                for a in point.attributes))
                        value = type(point)()
                        value.CopyFrom(point)
                        value.time_unix_nano = 0
                        value = value.SerializeToString(deterministic=True)
                        if self._last.get(key) == value:
                            del points[i]
                        else:
                            self._last[key] = value
                            kept += 1
                _prune(scope.metrics, lambda m: _has_points(m))
            _prune(resource.scope_metrics, lambda s: len(s.metrics))
        _prune(request.resource_metrics, lambda r: len(r.scope_metrics))
        return kept

    def force_flush(self, timeout_millis=10000):  # noqa: D102
        return True

    def shutdown(self, timeout_millis=30000, **kwargs):  # noqa: D102
        self._out.close()
