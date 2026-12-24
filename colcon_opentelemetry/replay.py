# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

"""
Send OTLP JSON files written by colcon-opentelemetry to a collector.

For CI jobs that archive ``log/*/otel`` instead of exporting live::

    colcon-otel-replay log/build_*/otel log/test_*/otel \\
        --endpoint http://collector:4318

Files compressed with gzip (``traces.jsonl.gz``, ...) are read as well.

The OTLP/HTTP JSON endpoints accept the files line by line. Note that a
collector answers 200 before its backends store the data, so check the
collector's own metrics or logs for export failures.
"""

import argparse
import glob
import gzip
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

from colcon_opentelemetry.file_exporter import LOGS_FILE
from colcon_opentelemetry.file_exporter import METRICS_FILE
from colcon_opentelemetry.file_exporter import TRACES_FILE

SIGNALS = (
    (TRACES_FILE, 'traces'), (METRICS_FILE, 'metrics'), (LOGS_FILE, 'logs'))


def _headers():
    headers = {'Content-Type': 'application/json'}
    for item in os.environ.get('OTEL_EXPORTER_OTLP_HEADERS', '').split(','):
        key, sep, value = item.partition('=')
        if sep and key.strip():
            headers[urllib.parse.unquote(key.strip())] = \
                urllib.parse.unquote(value.strip())
    return headers


def _post(url, body, headers, timeout):
    request = urllib.request.Request(
        url, data=body, headers=headers, method='POST')
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, response.read()


def _label(line, attributes):
    """Add resource attributes to every resource of one request."""
    request = json.loads(line)
    for key in ('resourceSpans', 'resourceMetrics', 'resourceLogs'):
        for item in request.get(key, []):
            resource = item.setdefault('resource', {})
            kept = [a for a in resource.get('attributes', [])
                    if a.get('key') not in attributes]
            resource['attributes'] = kept + [
                {'key': k, 'value': {'stringValue': v}}
                for k, v in attributes.items()]
    return json.dumps(request, separators=(',', ':')).encode()


def replay(directory, endpoint, timeout=30, out=sys.stdout,
           attributes=None):
    """
    Send the files in one directory.

    :param attributes: resource attributes to add, or replace, in each
      request: labels a run archived without them
    :returns: the number of requests that failed
    """
    failures = 0
    headers = _headers()
    for filename, signal in SIGNALS:
        path = os.path.join(directory, filename)
        if os.path.isfile(path):
            opener = open
        elif os.path.isfile(path + '.gz'):
            path += '.gz'
            opener = gzip.open
        else:
            continue
        url = f'{endpoint.rstrip("/")}/v1/{signal}'
        sent = 0
        with opener(path, 'rb') as f:
            for number, line in enumerate(f, 1):
                if not line.strip():
                    continue
                if attributes:
                    line = _label(line, attributes)
                try:
                    status, body = _post(url, line, headers, timeout)
                except (urllib.error.URLError, OSError) as e:
                    print(f'{path}:{number}: {e}', file=sys.stderr)
                    failures += 1
                    continue
                if b'rejected' in body:
                    print(f'{path}:{number}: partial success: '
                          f'{body[:300].decode(errors="replace")}',
                          file=sys.stderr)
                sent += 1
        print(f'{path}: {sent} requests to {url}', file=out)
    return failures


def main(argv=None):
    """Run the command line tool."""
    parser = argparse.ArgumentParser(
        description='Send colcon-opentelemetry OTLP JSON files to an '
                    'OTLP/HTTP endpoint')
    parser.add_argument(
        'directories', nargs='+', metavar='DIR',
        help='otel directories (globs allowed), e.g. log/latest_build/otel')
    parser.add_argument(
        '--endpoint',
        default=os.environ.get(
            'OTEL_EXPORTER_OTLP_ENDPOINT', 'http://localhost:4318'),
        help='OTLP/HTTP base URL (default: OTEL_EXPORTER_OTLP_ENDPOINT or '
             '%(default)s)')
    parser.add_argument('--timeout', type=float, default=30)
    parser.add_argument(
        '--resource-attribute', action='append', default=[],
        metavar='KEY=VALUE',
        help='add a resource attribute to everything sent, e.g. '
             'cicd.pipeline.run.id=233 (repeatable)')
    args = parser.parse_args(argv)
    attributes = {}
    for item in args.resource_attribute:
        key, sep, value = item.partition('=')
        if not sep or not key:
            parser.error(f'not KEY=VALUE: {item}')
        attributes[key] = value
    directories = []
    for pattern in args.directories:
        directories += sorted(glob.glob(pattern)) or [pattern]
    failures = 0
    for directory in directories:
        failures += replay(
            directory, args.endpoint, args.timeout, attributes=attributes)
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
