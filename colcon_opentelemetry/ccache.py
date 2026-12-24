# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

"""ccache results per package, from ccache's statistics log.

ccache (4.4 and later) appends one block per call to the file named by
``CCACHE_STATSLOG``: a ``# <source file>`` line, then the counters that call
incremented.  Matching the source file against package source and build
directories gives each package its own hits and misses, which the global
``ccache --print-stats`` counters cannot do when packages build in parallel.
"""

import os

HIT = 'hit'
MISS = 'miss'
UNCACHEABLE = 'uncacheable'

_HITS = frozenset((
    'direct_cache_hit', 'preprocessed_cache_hit', 'remote_storage_hit'))


def outcome(counters):
    """Return hit, miss or uncacheable for the counters of one call."""
    if 'cache_miss' in counters:
        return MISS
    if _HITS.intersection(counters):
        return HIT
    return UNCACHEABLE


class StatsLog:
    """Read the blocks ccache appended since the last read."""

    def __init__(self, path):
        self.path = path
        try:
            self._offset = os.path.getsize(path)
        except OSError:
            self._offset = 0
        self._source = None
        self._counters = None

    def read(self):
        """Return (source file, outcome) for each call finished since."""
        try:
            with open(self.path, 'rb') as f:
                f.seek(self._offset)
                data = f.read()
        except OSError:
            return []
        # A call may be writing: leave an unfinished line for the next read
        end = data.rfind(b'\n') + 1
        self._offset += end
        calls = []
        for line in data[:end].decode('utf-8', 'replace').splitlines():
            if line.startswith('#'):
                self._flush(calls)
                self._source = line[1:].strip()
                self._counters = set()
            elif line.strip() and self._counters is not None:
                self._counters.add(line.strip())
        # The last block is complete once its counters are written, and
        # ccache writes a block at once
        self._flush(calls)
        return calls

    def _flush(self, calls):
        if self._counters:
            calls.append((self._source, outcome(self._counters)))
            self._source = None
            self._counters = None


class Attribution:
    """Count ccache outcomes by the package a source file belongs to."""

    def __init__(self):
        self._roots = {}
        self.counts = {}
        self.unattributed = {HIT: 0, MISS: 0, UNCACHEABLE: 0}

    def add_package(self, name, *directories):
        """Attribute files under these directories to the package."""
        for directory in directories:
            if directory:
                self._roots[os.path.normcase(
                    os.path.abspath(directory))] = name

    def add(self, calls):
        """Count the calls under the packages their files belong to."""
        for source, result in calls:
            name = self._package(source)
            if name is None:
                self.unattributed[result] += 1
                continue
            counts = self.counts.setdefault(
                name, {HIT: 0, MISS: 0, UNCACHEABLE: 0})
            counts[result] += 1

    def _package(self, source):
        if not source or not os.path.isabs(source):
            return None
        path = os.path.normcase(os.path.normpath(source))
        while True:
            name = self._roots.get(path)
            if name is not None:
                return name
            parent = os.path.dirname(path)
            if parent == path:
                return None
            path = parent
