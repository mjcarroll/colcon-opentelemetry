# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

"""Environment variables listed in ``colcon --help``."""

from colcon_core.environment_variable import EnvironmentVariable

OTEL_ENVIRONMENT_VARIABLE = EnvironmentVariable(
    'COLCON_OTEL',
    'Set to 0 to disable OpenTelemetry output (as does '
    'OTEL_SDK_DISABLED=true). OTLP export is enabled by '
    'OTEL_EXPORTER_OTLP_ENDPOINT')

FILES_ENVIRONMENT_VARIABLE = EnvironmentVariable(
    'COLCON_OTEL_FILES',
    'Where to write OTLP JSON files: 1 for <log path>/otel (default), '
    '0 to disable, or a directory')

LOGS_ENVIRONMENT_VARIABLE = EnvironmentVariable(
    'COLCON_OTEL_LOGS',
    'Which package output to export as OpenTelemetry logs: all '
    '(default), stderr, failed (all lines of failed packages) or none')
