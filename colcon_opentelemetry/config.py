# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

"""Configuration read from environment variables.

Event handlers cannot add command line arguments, so everything is
configured through the environment: the standard ``OTEL_*`` variables
for the exporters and resource, plus ``COLCON_OTEL_*`` for behavior
specific to this extension.
"""

import os

LOG_MODES = ('all', 'stderr', 'failed', 'none')
TEST_LOG_MODES = ('all', 'failed', 'none')

_FALSE = ('0', 'false', 'no', 'off')

_OTLP_ENDPOINT_VARS = (
    'OTEL_EXPORTER_OTLP_ENDPOINT',
    'OTEL_EXPORTER_OTLP_TRACES_ENDPOINT',
    'OTEL_EXPORTER_OTLP_METRICS_ENDPOINT',
    'OTEL_EXPORTER_OTLP_LOGS_ENDPOINT',
)


def _env(name, default=None):
    value = os.environ.get(name)
    if value is None or value.strip() == '':
        return default
    return value.strip()


def _float(name, default):
    try:
        return float(_env(name, default))
    except ValueError:
        return default


def _choice(name, choices, default):
    value = (_env(name, default) or default).lower()
    return value if value in choices else default


def enabled_by_env():
    """Return False if the environment disables the extension."""
    if (_env('OTEL_SDK_DISABLED', '') or '').lower() == 'true':
        return False
    return (_env('COLCON_OTEL', '1') or '1').lower() not in _FALSE


class Config:
    """Settings for one colcon invocation."""

    def __init__(self):  # noqa: D107
        files = _env('COLCON_OTEL_FILES', '1')
        # None: no files, '': the colcon log directory, else a directory
        if files.lower() in _FALSE:
            self.files_dir = None
        elif files.lower() in ('1', 'true', 'yes', 'on'):
            self.files_dir = ''
        else:
            self.files_dir = files

        self.otlp = any(_env(v) for v in _OTLP_ENDPOINT_VARS)
        self.otlp_protocol = (
            _env('OTEL_EXPORTER_OTLP_PROTOCOL', 'http/protobuf') or ''
        ).lower()
        self.otlp_signals = {
            signal: (_env(f'OTEL_{signal.upper()}_EXPORTER', 'otlp') or ''
                     ).lower() != 'none'
            for signal in ('traces', 'metrics', 'logs')}

        self.logs = _choice('COLCON_OTEL_LOGS', LOG_MODES, 'all')
        self.test_logs = _choice(
            'COLCON_OTEL_TEST_LOGS', TEST_LOG_MODES, 'all')
        self.test_span_min_seconds = _float(
            'COLCON_OTEL_TEST_SPAN_MIN_SECONDS', 30.0)
        self.log_line_max = int(_float('COLCON_OTEL_LOG_LINE_MAX', 4096))
        self.ccache = (_env('COLCON_OTEL_CCACHE', '0') or '0').lower() \
            not in _FALSE
        self.shutdown_timeout = _float('COLCON_OTEL_SHUTDOWN_TIMEOUT', 10.0)
        self.metric_interval_ms = _float('OTEL_METRIC_EXPORT_INTERVAL', 15000)
        self.trace_url = _env('COLCON_OTEL_TRACE_URL')
