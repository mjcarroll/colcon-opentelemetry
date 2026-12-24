# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

from colcon_opentelemetry.ccache import Attribution
from colcon_opentelemetry.ccache import outcome
from colcon_opentelemetry.ccache import StatsLog

MISS = '# {}\ncache_miss\ndirect_cache_miss\nlocal_storage_write\n'
HIT = '# {}\ndirect_cache_hit\nlocal_storage_hit\n'


def test_outcome():
    assert outcome({'cache_miss', 'direct_cache_miss'}) == 'miss'
    assert outcome({'preprocessed_cache_hit'}) == 'hit'
    assert outcome({'called_for_link'}) == 'uncacheable'


def test_stats_log_reads_new_calls_only(tmp_path):
    path = tmp_path / 'stats.log'
    path.write_text(HIT.format('/old.c'))
    log = StatsLog(str(path))
    assert log.read() == []
    with open(path, 'a') as f:
        f.write(MISS.format('/a.c') + HIT.format('/a.c') + '# /b.c\ndirect')
    # the unfinished line waits for the next read
    assert log.read() == [('/a.c', 'miss'), ('/a.c', 'hit')]
    with open(path, 'a') as f:
        f.write('_cache_hit\n# \nno_input_file\n')
    assert log.read() == [('/b.c', 'hit'), ('', 'uncacheable')]
    assert log.read() == []


def test_stats_log_missing_file(tmp_path):
    assert StatsLog(str(tmp_path / 'none')).read() == []


def test_attribution(tmp_path):
    attribution = Attribution()
    attribution.add_package('a', '/ws/src/a', '/ws/build/a')
    attribution.add_package('a_sub', '/ws/src/a/sub')
    attribution.add([
        ('/ws/src/a/x.c', 'hit'), ('/ws/build/a/gen/y.cpp', 'miss'),
        ('/ws/src/a/sub/z.c', 'miss'), ('/ws/src/ab/z.c', 'hit'),
        ('rel/z.c', 'hit'), ('', 'uncacheable')])
    assert attribution.counts == {
        'a': {'hit': 1, 'miss': 1, 'uncacheable': 0},
        'a_sub': {'hit': 0, 'miss': 1, 'uncacheable': 0}}
    assert attribution.unattributed == {
        'hit': 2, 'miss': 0, 'uncacheable': 1}
