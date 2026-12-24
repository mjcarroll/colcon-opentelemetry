# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

"""Summarize a run, or compare two, from their trace files.

``colcon-otel-report RUN`` describes one run; ``colcon-otel-report BASE RUN``
reports what changed from BASE to RUN: phase and package times, the critical
path, failures, flaky tests and ccache misses.  A run is a directory searched
for ``traces.jsonl`` files (gzipped or not), or trace files: OTLP JSON lines
as written by this extension, or a trace fetched from Tempo or ``gcx traces
get -o json``.  The output is Markdown, for a CI summary or a PR comment.
"""

import argparse
import base64
import binascii
import gzip
import json
import os
import sys

_ERROR = (2, 'STATUS_CODE_ERROR')


def _value(value):
    if 'arrayValue' in value:
        return [_value(v) for v in value['arrayValue'].get('values', [])]
    for key in ('stringValue', 'boolValue', 'doubleValue'):
        if key in value:
            return value[key]
    if 'intValue' in value:
        return int(value['intValue'])
    return None


def _hex_id(value):
    # Tempo's JSON encodes IDs in base64, the OTLP JSON files in hex
    if len(value) in (16, 32):
        return value
    try:
        return base64.b64decode(value, validate=True).hex()
    except (binascii.Error, ValueError):
        return value


def _attributes(item):
    return {a['key']: _value(a.get('value', {}))
            for a in item.get('attributes', [])}


def _documents(path):
    opener = gzip.open if path.endswith('.gz') else open
    with opener(path, 'rt', encoding='utf-8') as f:
        text = f.read()
    try:
        yield json.loads(text)
        return
    except ValueError:
        pass
    for line in text.splitlines():
        if line.strip():
            yield json.loads(line)


def _resource_spans(document):
    if 'trace' in document:
        document = document['trace']
    return document.get('resourceSpans') or document.get('batches') or []


def trace_files(path):
    """Return the trace files of a run directory, or the file itself."""
    if not os.path.isdir(path):
        return [path]
    found = []
    for root, dirs, files in os.walk(path):
        dirs.sort()
        for name in sorted(files):
            if name in ('traces.jsonl', 'traces.jsonl.gz'):
                found.append(os.path.join(root, name))
    return found


class Span:

    __slots__ = ('id', 'parent', 'name', 'start', 'end', 'attrs', 'error')

    def __init__(self, span):
        self.id = span.get('spanId')
        self.parent = span.get('parentSpanId') or None
        self.name = span.get('name', '')
        self.start = int(span.get('startTimeUnixNano', 0))
        self.end = int(span.get('endTimeUnixNano', 0))
        self.attrs = _attributes(span)
        self.error = span.get('status', {}).get('code') in _ERROR

    @property
    def duration(self):
        return (self.end - self.start) / 1e9


class Run:
    """The spans of one run, indexed by what the report needs."""

    def __init__(self, paths):
        self.spans = []
        self.resource = {}
        trace_ids = set()
        seen = set()
        for path in paths:
            for document in _documents(path):
                for resource in _resource_spans(document):
                    self.resource.update(_attributes(
                        resource.get('resource', {})))
                    for scope in resource.get(
                            'scopeSpans',
                            resource.get('instrumentationLibrarySpans', [])):
                        for span in scope.get('spans', []):
                            if span.get('traceId'):
                                trace_ids.add(_hex_id(span['traceId']))
                            if span.get('spanId') not in seen:
                                seen.add(span.get('spanId'))
                                self.spans.append(Span(span))
        by_id = {s.id: s for s in self.spans}
        self.trace_ids = sorted(trace_ids)

        # The colcon invocation of each verb: with several, the largest
        self.roots = {}
        for span in self.spans:
            verb = span.attrs.get('colcon.verb')
            if verb and 'colcon.packages.total' in span.attrs:
                old = self.roots.get(verb)
                if old is None or span.attrs['colcon.packages.total'] > \
                        old.attrs['colcon.packages.total']:
                    self.roots[verb] = span
        root_ids = {span.id: verb for verb, span in self.roots.items()}
        self.packages = {verb: {} for verb in self.roots}
        self.tests = {}
        for span in self.spans:
            name = span.attrs.get('colcon.package.name')
            if span.parent in root_ids and name:
                self.packages[root_ids[span.parent]][name] = span
            elif 'test.case.name' in span.attrs:
                self.tests[name, span.attrs['test.case.name']] = span
        # Phases: children of a CI job span that is not itself colcon
        self.phases = {}
        for span in self.spans:
            if span.parent is None or span.parent not in by_id:
                if 'colcon.verb' in span.attrs:
                    continue
                self.phases[span.name] = span
                for child in self.spans:
                    if child.parent == span.id:
                        self.phases.setdefault(child.name, child)

    def critical_path(self, verb):
        root = self.roots.get(verb)
        path = root.attrs.get('colcon.critical_path.packages') if root \
            else None
        return path or []

    def ccache_rate(self, verb):
        root = self.roots.get(verb)
        if root is None:
            return None
        hits = sum(root.attrs.get(f'colcon.ccache.{key}', 0) or 0 for key in (
            'direct_cache_hit', 'preprocessed_cache_hit',
            'remote_storage_hit'))
        misses = root.attrs.get('colcon.ccache.cache_miss', 0) or 0
        return hits / (hits + misses) if hits + misses else None

    def flaky(self):
        out = set()
        for packages in self.packages.values():
            for name, span in packages.items():
                for test in span.attrs.get('colcon.tests.flaky_names') or []:
                    out.add((name, test))
        return out

    def failed_packages(self, verb):
        return {name for name, span in self.packages.get(verb, {}).items()
                if span.attrs.get('colcon.result') == 'failure'}

    def failed_tests(self):
        return {key for key, span in self.tests.items()
                if span.attrs.get('test.case.result.status') == 'fail'}


def duration(seconds):
    """Format seconds as 45s, 12m 05s or 1h 02m."""
    if seconds is None:
        return '-'
    sign = '-' if seconds < 0 else ''
    seconds = abs(seconds)
    if seconds < 60:
        return f'{sign}{seconds:.0f}s'
    minutes, sec = divmod(int(round(seconds)), 60)
    if minutes < 60:
        return f'{sign}{minutes}m {sec:02d}s'
    hours, minutes = divmod(minutes, 60)
    return f'{sign}{hours}h {minutes:02d}m'


def _delta(base, run):
    if base is None or run is None:
        return '-'
    change = run - base
    text = duration(change)
    if change > 0:
        text = '+' + text
    if base:
        text += f' ({change / base:+.0%})'
    return text


def _percent(value):
    return '-' if value is None else f'{value:.0%}'


def _table(header, rows):
    lines = ['| ' + ' | '.join(header) + ' |',
             '|' + '|'.join('---' for _ in header) + '|']
    lines += ['| ' + ' | '.join(str(c) for c in row) + ' |' for row in rows]
    return lines


def _verb_rows(run):
    rows = []
    for verb, root in run.roots.items():
        a = root.attrs
        rows.append((verb, {
            'wall time': root.duration,
            'critical path': a.get('colcon.critical_path.duration'),
            'parallelism': a.get('colcon.parallelism'),
            'packages': a.get('colcon.packages.total'),
            'failed packages': a.get('colcon.packages.failed'),
            'tests': a.get('colcon.tests.total'),
            'failed tests': (a.get('colcon.tests.fail') or 0) + (
                a.get('colcon.tests.error') or 0)
            if 'colcon.tests.total' in a else None,
            # A test run compiles little: its ccache counters are noise
            'ccache hit rate': run.ccache_rate(verb)
            if verb == 'build' else None,
        }))
    return rows


def _format(key, value):
    if value is None:
        return '-'
    if key in ('wall time', 'critical path'):
        return duration(value)
    if key == 'ccache hit rate':
        return _percent(value)
    if key == 'parallelism':
        return f'{value:.1f}'
    return str(value)


def _overview(base, run):
    out = []
    if run.phases:
        out += ['## Phases', '']
        if base:
            out += _table(('phase', 'base', 'run', 'change'), [
                (name, duration(base.phases[name].duration)
                 if name in base.phases else '-',
                 duration(span.duration),
                 _delta(base.phases[name].duration, span.duration)
                 if name in base.phases else '-')
                for name, span in run.phases.items()])
        else:
            out += _table(('phase', 'time'), [
                (name, duration(span.duration))
                for name, span in run.phases.items()])
        out.append('')
    for verb, values in _verb_rows(run):
        out += [f'## colcon {verb}', '']
        old = dict(_verb_rows(base)).get(verb, {}) if base else None
        rows = []
        for key, value in values.items():
            if value is None and not (old and old.get(key) is not None):
                continue
            if old is None:
                rows.append((key, _format(key, value)))
            else:
                change = _delta(old.get(key), value) if key in (
                    'wall time', 'critical path') else ''
                rows.append((key, _format(key, old.get(key)),
                             _format(key, value), change))
        out += _table(('', 'base', 'run', 'change') if old is not None
                      else ('', 'value'), rows)
        out.append('')
    return out


def _failures(base, run):
    out = []
    for verb in run.roots:
        failed = run.failed_packages(verb)
        if not failed:
            continue
        before = base.failed_packages(verb) if base else set()
        items = [f'`{n}`' + (' (new)' if base and n not in before else '')
                 for n in sorted(failed)]
        out.append(f'- {verb} failed: ' + ', '.join(items))
    if base:
        for verb in base.roots:
            fixed = base.failed_packages(verb) - run.failed_packages(verb)
            if fixed and verb in run.roots:
                out.append(f'- {verb} fixed: ' + ', '.join(
                    f'`{n}`' for n in sorted(fixed)))
    failed = run.failed_tests()
    before = base.failed_tests() if base else set()
    for package, test in sorted(failed):
        span = run.tests[package, test]
        new = ' (new)' if base and (package, test) not in before else ''
        out.append(f'- test `{package}`: `{test}`{new}, '
                   f'{duration(span.attrs.get("colcon.test.duration"))}')
    if base:
        for package, test in sorted(before - failed):
            out.append(f'- test fixed `{package}`: `{test}`')
    return ['## Failures', ''] + out + [''] if out else []


def _flaky(base, run):
    flaky = run.flaky()
    if not flaky:
        return []
    before = base.flaky() if base else set()
    out = ['## Flaky tests', '',
           'Failed, then passed on a retry:', '']
    for package, test in sorted(flaky):
        mark = ''
        if base:
            mark = ' (also in base)' if (package, test) in before \
                else ' (new)'
        out.append(f'- `{package}`: `{test}`{mark}')
    return out + ['']


def _changes(base, run, top, min_change):
    out = []
    for verb, packages in run.packages.items():
        old = base.packages.get(verb, {})
        moved = []
        for name, span in packages.items():
            if name not in old:
                continue
            a, b = old[name].duration, span.duration
            if abs(b - a) >= min_change and abs(b - a) >= 0.2 * a:
                moved.append((b - a, name, a, b))
        moved.sort()
        for title, rows in (('slower', moved[::-1][:top]),
                            ('faster', moved[:top])):
            rows = [r for r in rows if (r[0] > 0) == (title == 'slower')]
            if not rows:
                continue
            out += [f'## {verb}: {title} packages', '']
            out += _table(('package', 'base', 'run', 'change'), [
                (f'`{n}`', duration(a), duration(b), _delta(a, b))
                for _, n, a, b in rows])
            out.append('')
        added = sorted(set(packages) - set(old))
        removed = sorted(set(old) - set(packages))
        if added or removed:
            out += [f'## {verb}: package set', '']
            if added:
                out.append('- added: ' + ', '.join(f'`{n}`' for n in added))
            if removed:
                out.append(
                    '- removed: ' + ', '.join(f'`{n}`' for n in removed))
            out.append('')
    return out


def _slowest(base, run, top):
    out = []
    for verb, packages in run.packages.items():
        old = base.packages.get(verb, {}) if base else {}
        rows = sorted(packages.items(), key=lambda i: -i[1].duration)[:top]
        out += [f'## {verb}: slowest packages', '']
        header = ('package', 'time', 'queue wait')
        if base:
            header += ('base',)
        table = []
        for name, span in rows:
            row = (f'`{name}`', duration(span.duration),
                   duration(span.attrs.get('colcon.package.queue_wait')))
            if base:
                row += (duration(old[name].duration) if name in old
                        else '-',)
            table.append(row)
        out += _table(header, table) + ['']
    if run.tests:
        rows = sorted(run.tests.items(), key=lambda i: -(
            i[1].attrs.get('colcon.test.duration') or 0))[:top]
        out += ['## Slowest tests', '']
        out += _table(('package', 'test', 'time'), [
            (f'`{p}`', f'`{t}`',
             duration(span.attrs.get('colcon.test.duration')))
            for (p, t), span in rows]) + ['']
    return out


def _critical(base, run):
    out = []
    for verb in run.roots:
        path = run.critical_path(verb)
        if not path:
            continue
        packages = run.packages.get(verb, {})
        times = [(name, packages[name].duration if name in packages else 0)
                 for name in path]
        total = sum(t for _, t in times) or 1e-9
        # The packages that make up the path: the rest take seconds
        major = [(n, t) for n, t in times if t >= 0.02 * total]
        out += [f'## {verb}: critical path', '',
                f'{len(path)} packages, {duration(total)}; '
                f'{len(major)} take {duration(sum(t for _, t in major))}:',
                '']
        old = base.packages.get(verb, {}) if base else {}
        header = ('package', 'time', 'share')
        if base:
            header += ('base',)
        rows = []
        for name, time in major:
            row = (f'`{name}`', duration(time), _percent(time / total))
            if base:
                row += (duration(old[name].duration) if name in old
                        else '-',)
            rows.append(row)
        out += _table(header, rows) + ['']
        if base and base.critical_path(verb):
            before = base.critical_path(verb)
            joined = [n for n in path if n not in before]
            left = [n for n in before if n not in path]
            if joined:
                out.append('- joined the path: ' + ', '.join(
                    f'`{n}`' for n in joined))
            if left:
                out.append('- left the path: ' + ', '.join(
                    f'`{n}`' for n in left))
            if joined or left:
                out.append('')
    return out


def _retried_packages(run):
    ids = {}
    for name, span in run.packages.get('test', {}).items():
        if span.attrs.get('colcon.result') == 'success':
            ids[span.id] = name
    counts = {}
    for span in run.spans:
        if span.parent in ids and span.error and \
                span.name.startswith('ctest'):
            name = ids[span.parent]
            counts[name] = counts.get(name, 0) + 1
    return counts


def _retried(base, run):
    """List CTest commands that failed in packages that passed.

    For runs without colcon.tests.flaky_names: with --retest-until-pass, a
    failed CTest command followed by a passing package is a retried test.
    """
    if run.flaky():
        return []
    counts = _retried_packages(run)
    if not counts:
        return []
    before = _retried_packages(base) if base else {}
    return ['## Retried tests', '',
            'CTest failed, then the package passed on a retry '
            '(run without per-test flaky detection):', ''] + [
        f'- `{name}`: {count} failed CTest run' + ('s' if count > 1 else '')
        + ('' if base is None else
           ' (also in base)' if name in before else ' (new)')
        for name, count in sorted(counts.items())] + ['']


def _ccache(base, run, top):
    rows = []
    packages = run.packages.get('build', {})
    old = base.packages.get('build', {}) if base else {}
    for name, span in packages.items():
        misses = span.attrs.get('colcon.ccache.misses')
        if misses:
            row = (misses, name, span.attrs.get('colcon.ccache.hits', 0))
            rows.append(row)
    if not rows:
        return []
    rows.sort(reverse=True)
    header = ('package', 'misses', 'hits', 'build time')
    if base:
        header += ('base misses',)
    table = []
    for misses, name, hits in rows[:top]:
        row = (f'`{name}`', misses, hits,
               duration(packages[name].duration))
        if base:
            row += (old[name].attrs.get('colcon.ccache.misses', '-')
                    if name in old else '-',)
        table.append(row)
    return ['## ccache misses by package', ''] + _table(header, table) + ['']


def _origin(run):
    """Describe the CI build and what started it, when it is labeled."""
    r = run.resource
    out = []
    name, number = r.get('cicd.pipeline.name'), r.get('cicd.pipeline.run.id')
    if name or number:
        text = f'{name or "?"} #{number}' if number else name
        url = r.get('cicd.pipeline.run.url.full')
        out.append(f'- build: [{text}]({url})' if url else f'- build: {text}')
    trigger = r.get('ci.trigger')
    if trigger:
        text = {'timer': 'nightly timer', 'user': 'by hand'}.get(
            trigger, trigger)
        if trigger == 'upstream' and r.get('ci.upstream.url'):
            text = 'by [{0} #{1}]({2})'.format(
                r.get('ci.upstream.job', 'upstream'),
                r.get('ci.upstream.run.id', '?'), r['ci.upstream.url'])
        started_by = r.get('ci.started_by')
        if trigger == 'upstream' and started_by:
            text += ', ' + {'timer': 'on the nightly timer',
                            'user': 'by hand'}.get(started_by, started_by)
        if r.get('ci.user'):
            text += f' ({r["ci.user"]})'
        out.append(f'- started: {text}')
    if r.get('ci.pull_requests'):
        out.append('- pull requests: ' + r['ci.pull_requests'])
    for key, label in (('ci.test_branch', 'test branch'),
                       ('ci.repos_url', 'repos file')):
        if r.get(key):
            out.append(f'- {label}: {r[key]}')
    return out


def report(run, base=None, top=10, min_change=30.0):
    """Return the Markdown report of a run, compared with a base run."""
    title = 'colcon run report' if base is None else \
        'colcon run comparison'
    out = [f'# {title}', '']
    if base is not None:
        out.append(f'- base: trace `{", ".join(base.trace_ids) or "-"}`')
    out.append(f'- run: trace `{", ".join(run.trace_ids) or "-"}`')
    out += _origin(run)
    for key in ('ros.distro', 'host.arch', 'os.description'):
        if key in run.resource:
            out.append(f'- {key}: {run.resource[key]}')
    out.append('')
    out += _overview(base, run)
    out += _failures(base, run)
    out += _flaky(base, run)
    out += _retried(base, run)
    if base is not None:
        out += _changes(base, run, top, min_change)
    out += _critical(base, run)
    out += _ccache(base, run, top)
    out += _slowest(base, run, top)
    return '\n'.join(out).rstrip() + '\n'


def main(argv=None):
    """Print the report of a run, or the comparison of two runs."""
    parser = argparse.ArgumentParser(
        prog='colcon-otel-report', description=__doc__.split('\n\n')[0])
    parser.add_argument(
        'runs', nargs='+', metavar='RUN',
        help='a run directory or trace file; give two to compare (BASE RUN)')
    parser.add_argument(
        '--top', type=int, default=10, help='rows per table (default 10)')
    parser.add_argument(
        '--min-change', type=float, default=30.0, metavar='SECONDS',
        help='smallest package time change to report (default 30)')
    parser.add_argument(
        '-o', '--output', help='write the report to this file')
    args = parser.parse_args(argv)
    if len(args.runs) > 2:
        parser.error('give one run, or two to compare')
    runs = []
    for path in args.runs:
        files = trace_files(path)
        if not files:
            parser.error(f'no traces.jsonl under {path}')
        run = Run(files)
        if not run.spans:
            parser.error(f'no spans in {path}')
        runs.append(run)
    base, run = (None, runs[0]) if len(runs) == 1 else runs
    text = report(run, base, top=args.top, min_change=args.min_change)
    if args.output:
        with open(args.output, 'w', encoding='utf-8') as f:
            f.write(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == '__main__':  # pragma: no cover
    sys.exit(main())
