# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

import os
import time

from colcon_opentelemetry import test_results

GTEST = '''<?xml version="1.0" encoding="UTF-8"?>
<testsuites tests="4" failures="1" disabled="1" errors="0" time="1.5"
    timestamp="2026-12-23T10:00:00.000" name="AllTests">
  <testsuite name="Foo" tests="4" timestamp="2026-12-23T10:00:00.000">
    <testcase name="passes" status="run" result="completed" time="0.5"
        timestamp="2026-12-23T10:00:00.100" classname="Foo" />
    <testcase name="fails" status="run" result="completed" time="1"
        timestamp="2026-12-23T10:00:00.600" classname="Foo">
      <failure message="foo.cpp:10&#x0A;Expected equality" type="">
        <![CDATA[foo.cpp:10
Expected equality of these values]]></failure>
    </testcase>
    <testcase name="DISABLED_off" status="notrun" result="suppressed"
        time="0" classname="Foo" />
    <testcase name="skipped" status="run" result="skipped" time="0"
        classname="Foo"><skipped message="GTEST_SKIP"/></testcase>
  </testsuite>
</testsuites>
'''

PYTEST = '''<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="1" failures="1" skipped="0"
    tests="3" time="2.0" timestamp="2026-12-23T10:00:00.000000+00:00">
  <testcase classname="test.test_c" name="test_ok" time="0.25" />
  <testcase classname="test.test_c" name="test_bad" time="0.75">
    <failure message="AssertionError: one is not two">assert 1 == 2
    </failure></testcase>
  <testcase classname="test.test_c" name="test_broken" time="1.0">
    <error message="fixture failed" /></testcase>
</testsuite></testsuites>
'''

CTEST = '''<?xml version="1.0" encoding="UTF-8"?>
<Site BuildName="x" Name="host">
  <Testing>
    <StartTestTime>1798020000</StartTestTime>
    <Test Status="passed"><Name>passes</Name>
      <Results>
        <NamedMeasurement type="numeric/double" name="Execution Time">
          <Value>0.25</Value></NamedMeasurement>
        <NamedMeasurement type="text/string" name="Completion Status">
          <Value>Completed</Value></NamedMeasurement>
        <Measurement><Value></Value></Measurement>
      </Results></Test>
    <Test Status="failed"><Name>fails</Name>
      <Results>
        <NamedMeasurement type="numeric/double" name="Execution Time">
          <Value>2</Value></NamedMeasurement>
        <NamedMeasurement type="text/string" name="Exit Code">
          <Value>Failed</Value></NamedMeasurement>
        <Measurement><Value>boom</Value></Measurement>
      </Results></Test>
    <Test Status="notrun"><Name>disabled</Name><Results/></Test>
  </Testing>
</Site>
'''


def _write(path, text, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def _by_name(cases):
    return {c.name: c for c in cases}


def test_gtest(tmp_path):
    _write(str(tmp_path / 'test_results' / 'pkg' / 'foo.gtest.xml'), GTEST)
    cases = _by_name(test_results.collect(str(tmp_path)))
    assert set(cases) == {'passes', 'fails', 'DISABLED_off', 'skipped'}
    assert cases['passes'].status == test_results.PASS
    assert cases['fails'].status == test_results.FAIL
    assert cases['fails'].failed
    assert 'Expected equality' in cases['fails'].message
    assert cases['fails'].seconds == 1.0
    assert cases['fails'].full_name == 'Foo.fails'
    assert cases['DISABLED_off'].status == test_results.SKIPPED
    assert cases['skipped'].status == test_results.SKIPPED
    # per-case timestamps are kept, local time when there is no offset
    assert cases['fails'].timestamp_ns - cases['passes'].timestamp_ns == \
        500_000_000


def test_pytest(tmp_path):
    _write(str(tmp_path / 'pytest.xml'), PYTEST)
    cases = test_results.collect(str(tmp_path))
    by_name = _by_name(cases)
    assert by_name['test_ok'].status == test_results.PASS
    assert by_name['test_bad'].status == test_results.FAIL
    assert by_name['test_broken'].status == test_results.ERROR
    assert by_name['test_broken'].failed
    assert by_name['test_bad'].full_name == 'test.test_c.test_bad'
    # no per-case timestamp: placed one after another from the suite's
    assert by_name['test_bad'].timestamp_ns - \
        by_name['test_ok'].timestamp_ns == 250_000_000


def test_ctest_fallback(tmp_path):
    _write(str(tmp_path / 'Testing' / '20261223-1000' / 'Test.xml'), CTEST)
    cases = _by_name(test_results.collect(str(tmp_path)))
    assert cases['passes'].status == test_results.PASS
    assert cases['passes'].timestamp_ns == 1798020000 * 1_000_000_000
    assert cases['fails'].status == test_results.FAIL
    assert cases['fails'].seconds == 2.0
    assert 'boom' in cases['fails'].message
    assert cases['disabled'].status == test_results.SKIPPED


def test_junit_preferred_over_ctest(tmp_path):
    _write(str(tmp_path / 'Testing' / 'tag' / 'Test.xml'), CTEST)
    _write(str(tmp_path / 'test_results' / 'pkg' / 'x.xml'), PYTEST)
    names = {c.name for c in test_results.collect(str(tmp_path))}
    assert names == {'test_ok', 'test_bad', 'test_broken'}


def test_stale_and_unrelated_files_ignored(tmp_path):
    now = time.time()
    _write(str(tmp_path / 'old.xml'), PYTEST, mtime=now - 3600)
    _write(str(tmp_path / 'package.xml'), '<package><name>x</name></package>')
    _write(str(tmp_path / 'broken.xml'), '<testsuite')
    _write(str(tmp_path / 'CMakeFiles' / 'r.xml'), PYTEST)
    assert test_results.collect(str(tmp_path), since=now - 60) == []
    assert test_results.collect(str(tmp_path / 'missing')) == []
    assert test_results.collect(None) == []


def test_unconvertible_timestamp(tmp_path, monkeypatch):
    # Windows raises OSError for local times it cannot convert
    class _Datetime(test_results.datetime):
        def timestamp(self):
            raise OSError(22, 'Invalid argument')

    monkeypatch.setattr(test_results, 'datetime', _Datetime)
    _write(str(tmp_path / 'pytest.xml'), PYTEST)
    cases = _by_name(test_results.collect(str(tmp_path)))
    assert cases['test_bad'].status == test_results.FAIL
    assert cases['test_bad'].timestamp_ns is None


def test_bad_file_keeps_other_results(tmp_path, monkeypatch):
    _write(str(tmp_path / 'a' / 'pytest.xml'), PYTEST)
    _write(str(tmp_path / 'b' / 'foo.gtest.xml'), GTEST)
    parse_junit = test_results.parse_junit

    def flaky(root, path):
        if 'gtest' in path:
            raise RuntimeError('boom')
        return parse_junit(root, path)

    monkeypatch.setattr(test_results, 'parse_junit', flaky)
    names = {c.name for c in test_results.collect(str(tmp_path))}
    assert names == {'test_ok', 'test_bad', 'test_broken'}
