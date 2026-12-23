# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

"""Imports whose module moved between OpenTelemetry SDK releases."""

# The logs SDK lost its leading underscore in 1.46
try:
    from opentelemetry.sdk.logs import LoggerProvider  # noqa: F401
    from opentelemetry.sdk.logs.export import (  # noqa: F401
        BatchLogRecordProcessor, LogRecordExporter, LogRecordExportResult)
except ImportError:  # pragma: no cover
    from opentelemetry.sdk._logs import LoggerProvider  # noqa: F401
    from opentelemetry.sdk._logs.export import (  # noqa: F401
        BatchLogRecordProcessor)
    try:
        from opentelemetry.sdk._logs.export import (  # noqa: F401
            LogRecordExporter, LogRecordExportResult)
    except ImportError:
        from opentelemetry.sdk._logs.export import (  # noqa: F401
            LogExporter as LogRecordExporter,
            LogExportResult as LogRecordExportResult)

try:
    from opentelemetry.logs import SeverityNumber  # noqa: F401
except ImportError:  # pragma: no cover
    from opentelemetry._logs import SeverityNumber  # noqa: F401

try:
    from opentelemetry.exporter.otlp.proto.common.log_encoder import (  # noqa
        encode_logs)
except ImportError:  # pragma: no cover
    from opentelemetry.exporter.otlp.proto.common._log_encoder import (  # noqa
        encode_logs)


def otlp_log_exporter(protocol):
    """Return the OTLP log exporter class for the protocol."""
    if protocol == 'grpc':
        try:
            from opentelemetry.exporter.otlp.proto.grpc._log_exporter \
                import OTLPLogExporter
        except ImportError:
            from opentelemetry.exporter.otlp.proto.grpc.log_exporter \
                import OTLPLogExporter
        return OTLPLogExporter
    try:
        from opentelemetry.exporter.otlp.proto.http.log_exporter import (
            OTLPLogExporter)
    except ImportError:  # pragma: no cover
        from opentelemetry.exporter.otlp.proto.http._log_exporter import (
            OTLPLogExporter)
    return OTLPLogExporter
