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


class FileMetricExporter(MetricExporter):
    """Append metrics to ``metrics.jsonl``."""

    def __init__(self, directory):  # noqa: D107
        super().__init__()
        self._out = _JsonLinesFile(os.path.join(directory, METRICS_FILE))

    def export(  # noqa: D102
        self, metrics_data, timeout_millis=10000, **kwargs,
    ):
        try:
            self._out.write(encode_metrics(metrics_data))
        except OSError:
            return MetricExportResult.FAILURE
        return MetricExportResult.SUCCESS

    def force_flush(self, timeout_millis=10000):  # noqa: D102
        return True

    def shutdown(self, timeout_millis=30000, **kwargs):  # noqa: D102
        self._out.close()
