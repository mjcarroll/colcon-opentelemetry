# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

import logging

from colcon_core.event_handler import EventHandlerExtensionPoint
from colcon_core.event_reactor import EventReactorShutdown
from colcon_core.plugin_system import satisfies_version
from colcon_core.logging import colcon_logger
from colcon_opentelemetry.config import Config
from colcon_opentelemetry.config import enabled_by_env

logger = colcon_logger.getChild(__name__)


class OpenTelemetryEventHandler(EventHandlerExtensionPoint):
    """
    Export OpenTelemetry traces, metrics and logs of the run.

    Spans cover the invocation, each package job, each command and failed
    or slow tests. Package output and test results become log records.
    OTLP JSON files go to <log path>/otel; OTLP export to a collector is
    enabled by OTEL_EXPORTER_OTLP_ENDPOINT.

    The extension handles events of the following types:
    - :py:class:`colcon_core.event.job.JobQueued`
    - :py:class:`colcon_core.event.job.JobStarted`
    - :py:class:`colcon_core.event.job.JobEnded`
    - :py:class:`colcon_core.event.job.JobSkipped`
    - :py:class:`colcon_core.event.job.JobUnselected`
    - :py:class:`colcon_core.event.command.Command`
    - :py:class:`colcon_core.event.command.CommandEnded`
    - :py:class:`colcon_core.event.output.StdoutLine`
    - :py:class:`colcon_core.event.output.StderrLine`
    - :py:class:`colcon_core.event.test.TestFailure`
    - :py:class:`colcon_core.event_reactor.EventReactorShutdown`
    """

    # After the console handlers, so reading test results does not delay
    # their output
    PRIORITY = 50

    _context = None
    _run = None

    def __init__(self):  # noqa: D107
        super().__init__()
        satisfies_version(
            EventHandlerExtensionPoint.EXTENSION_POINT_VERSION, '^1.0')
        self.enabled = enabled_by_env()

    @property
    def context(self):  # noqa: D102
        return self._context

    @context.setter
    def context(self, value):
        # colcon sets the context in the main thread right before the jobs
        # run (and to None when only listing handlers for --help), which is
        # the one place to start the trace and export TRACEPARENT in time
        # for the first child process.
        self._context = value
        if value is None or self._run is not None:
            return
        if not self._enabled_for(getattr(value, 'args', None)):
            return
        try:
            from colcon_opentelemetry.run import Run
            self._run = Run(value, Config())
        except Exception as e:  # noqa: B902
            logger.warning(
                f'colcon-opentelemetry disabled, failed to start: {e}',
                exc_info=logger.isEnabledFor(logging.DEBUG))

    def _enabled_for(self, args):
        # --event-handlers is applied only after the context is set
        name = getattr(self, 'EVENT_HANDLER_NAME', 'otel')
        for arg in reversed(getattr(args, 'event_handlers', None) or []):
            if arg[:-1] == name:
                return arg[-1] == '+'
        return self.enabled

    def __call__(self, event):  # noqa: D102
        run = self._run
        if run is None:
            return
        run.on_event(event)
        if isinstance(event[0], EventReactorShutdown):
            self._run = None
            run.finish()
