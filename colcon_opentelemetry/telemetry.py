# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

"""OpenTelemetry providers and exporters for one colcon invocation."""

import logging
import os
import threading
import time

from colcon_core.logging import colcon_logger
from colcon_opentelemetry import __version__
from colcon_opentelemetry.compat import BatchLogRecordProcessor
from colcon_opentelemetry.compat import LoggerProvider
from colcon_opentelemetry.compat import otlp_log_exporter
from colcon_opentelemetry.file_exporter import FileLogExporter
from colcon_opentelemetry.file_exporter import FileMetricExporter
from colcon_opentelemetry.file_exporter import FileSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import OTELResourceDetector
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

logger = colcon_logger.getChild(__name__)

SCOPE = 'colcon_opentelemetry'


def _batch_kwargs(prefix, queue, batch, delay):
    """Use bigger batches than the SDK default unless the env sets them."""
    kwargs = {}
    for name, var, value in (
        ('max_queue_size', 'MAX_QUEUE_SIZE', queue),
        ('max_export_batch_size', 'MAX_EXPORT_BATCH_SIZE', batch),
        ('schedule_delay_millis', 'SCHEDULE_DELAY', delay),
    ):
        if not os.environ.get(f'OTEL_{prefix}_{var}'):
            kwargs[name] = value
    return kwargs


def make_resource(attributes):
    """
    Build the resource from detected attributes.

    ``OTEL_RESOURCE_ATTRIBUTES`` and ``OTEL_SERVICE_NAME`` override what
    was detected.
    """
    env = OTELResourceDetector().detect()
    service_name = os.environ.get('OTEL_SERVICE_NAME')
    if service_name:
        env = env.merge(Resource({'service.name': service_name}))
    return Resource.create(attributes).merge(env)


def _otlp_exporters(protocol):
    if protocol == 'grpc':
        from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
            OTLPMetricExporter)
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
            OTLPSpanExporter)
    else:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter)
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter)
    return OTLPSpanExporter, OTLPMetricExporter, otlp_log_exporter(protocol)


class Telemetry:
    """Tracer, meter and logger providers with file and OTLP exporters."""

    def __init__(self, config, resource, files_dir):
        """
        Create the providers.

        :param config: the :class:`colcon_opentelemetry.config.Config`
        :param resource: the OpenTelemetry resource
        :param files_dir: directory for OTLP JSON files, or None
        """
        self.files_dir = files_dir
        self.tracer_provider = TracerProvider(
            resource=resource, shutdown_on_exit=False)
        self.logger_provider = LoggerProvider(
            resource=resource, shutdown_on_exit=False)
        span_kwargs = _batch_kwargs('BSP', 16384, 2048, 2000)
        log_kwargs = _batch_kwargs('BLRP', 65536, 4096, 1000)
        interval = config.metric_interval_ms
        # Files are flushed first and synchronously, OTLP within a deadline
        self._file = []
        self._otlp = []

        if files_dir:
            self._file += [
                BatchSpanProcessor(FileSpanExporter(files_dir), **span_kwargs),
                BatchLogRecordProcessor(
                    FileLogExporter(files_dir), **log_kwargs),
                PeriodicExportingMetricReader(
                    FileMetricExporter(files_dir),
                    export_interval_millis=interval),
            ]

        if config.otlp:
            try:
                span_cls, metric_cls, log_cls = _otlp_exporters(
                    config.otlp_protocol)
            except ImportError as e:
                logger.warning(
                    f'OTLP {config.otlp_protocol} exporter unavailable, '
                    f"install 'colcon-opentelemetry[grpc]': {e}")
            else:
                signals = config.otlp_signals
                if signals['traces']:
                    self._otlp.append(
                        BatchSpanProcessor(span_cls(), **span_kwargs))
                if signals['logs']:
                    self._otlp.append(
                        BatchLogRecordProcessor(log_cls(), **log_kwargs))
                if signals['metrics']:
                    self._otlp.append(PeriodicExportingMetricReader(
                        metric_cls(), export_interval_millis=interval))
                # One line when export fails, not one per retry
                logging.getLogger('opentelemetry.exporter').setLevel(
                    logging.ERROR)

        readers = []
        for processor in self._file + self._otlp:
            if isinstance(processor, BatchSpanProcessor):
                self.tracer_provider.add_span_processor(processor)
            elif isinstance(processor, BatchLogRecordProcessor):
                self.logger_provider.add_log_record_processor(processor)
            else:
                readers.append(processor)

        self.meter_provider = MeterProvider(
            resource=resource, metric_readers=readers, shutdown_on_exit=False)
        self.tracer = self.tracer_provider.get_tracer(SCOPE, __version__)
        self.meter = self.meter_provider.get_meter(SCOPE, __version__)
        self.logger = self.logger_provider.get_logger(SCOPE, __version__)

    def shutdown(self, timeout):
        """
        Write out the files, then export over OTLP within ``timeout`` s.

        A collector that is down or unreachable delays colcon's exit by at
        most ``timeout``; the files are complete either way.
        """
        for processor in self._file:
            self._shutdown(processor, timeout)
        if not self._otlp:
            return
        thread = threading.Thread(
            target=self._shutdown_otlp, args=(timeout,),
            name='colcon-opentelemetry-shutdown', daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            logger.warning(
                f'OpenTelemetry export to the collector did not finish in '
                f'{timeout:g}s (COLCON_OTEL_SHUTDOWN_TIMEOUT)')

    def _shutdown_otlp(self, timeout):
        deadline = time.monotonic() + timeout
        for processor in self._otlp:
            self._shutdown(processor, max(deadline - time.monotonic(), 0.1))

    @staticmethod
    def _shutdown(processor, timeout):
        try:
            if isinstance(processor, PeriodicExportingMetricReader):
                # collects and exports once more before stopping
                processor.shutdown(timeout_millis=timeout * 1000)
            else:
                processor.force_flush(int(timeout * 1000))
                processor.shutdown()
        except Exception as e:  # noqa: B902
            logger.warning(f'OpenTelemetry shutdown failed: {e}')
