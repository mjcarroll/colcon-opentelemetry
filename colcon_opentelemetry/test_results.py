# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

"""Read test results that a package's tests wrote during a colcon run."""

from datetime import datetime
import os
from xml.etree import ElementTree

PASS = 'pass'
FAIL = 'fail'
ERROR = 'error'
SKIPPED = 'skipped'

_MESSAGE_MAX = 2000


class TestCase:
    """One test case result."""

    # not a test, despite the name
    __test__ = False

    __slots__ = (
        'suite', 'classname', 'name', 'status', 'seconds', 'timestamp_ns',
        'message', 'source')

    def __init__(  # noqa: D107
        self, *, suite, classname, name, status, seconds, timestamp_ns=None,
        message=None, source=None,
    ):
        self.suite = suite
        self.classname = classname
        self.name = name
        self.status = status
        self.seconds = seconds
        self.timestamp_ns = timestamp_ns
        self.message = message
        self.source = source

    @property
    def full_name(self):
        """Return ``classname.name``, or the name if there is no class."""
        if self.classname and not self.name.startswith(self.classname):
            return f'{self.classname}.{self.name}'
        return self.name

    @property
    def failed(self):
        """Return True for failures and errors."""
        return self.status in (FAIL, ERROR)

    def __repr__(self):  # noqa: D105
        return f'TestCase({self.full_name!r}, {self.status}, {self.seconds})'


def _seconds(value):
    try:
        return max(float(value), 0.0)
    except (TypeError, ValueError):
        return 0.0


def _timestamp_ns(value):
    """Parse an ISO 8601 timestamp; one without offset is local time."""
    if not value:
        return None
    try:
        # Python < 3.11 does not accept a trailing Z
        parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        # Windows raises OSError for local times its C library cannot
        # convert, such as placeholder dates before 1970
        return int(parsed.timestamp() * 1e9)
    except (ValueError, OverflowError, OSError):
        return None


def _message(element):
    text = element.get('message') or ''
    if element.text and element.text.strip():
        text = f'{text}\n{element.text.strip()}' if text else \
            element.text.strip()
    return text[:_MESSAGE_MAX] or None


def _junit_case(case, suite_name, source):
    status, message = PASS, None
    for tag, value in (('failure', FAIL), ('error', ERROR),
                       ('skipped', SKIPPED)):
        child = case.find(tag)
        if child is not None:
            status, message = value, _message(child)
            break
    # gtest marks disabled and GTEST_SKIP tests with attributes instead
    if status == PASS and (
        case.get('status') == 'notrun' or
        case.get('result') in ('skipped', 'suppressed')
    ):
        status = SKIPPED
    return TestCase(
        suite=suite_name, classname=case.get('classname') or '',
        name=case.get('name') or '', status=status,
        seconds=_seconds(case.get('time')),
        timestamp_ns=_timestamp_ns(case.get('timestamp')),
        message=message, source=source)


def parse_junit(root, source=None):
    """
    Parse a JUnit XML tree (gtest, pytest, ament linters).

    Cases without their own timestamp are placed one after another from
    their suite's timestamp, when it has one.
    """
    # iter() includes the root itself when it is a testsuite
    suites = list(root.iter('testsuite'))
    cases = []
    for suite in suites:
        suite_name = suite.get('name') or ''
        cursor = _timestamp_ns(suite.get('timestamp'))
        for element in suite.findall('testcase'):
            case = _junit_case(element, suite_name, source)
            if case.timestamp_ns is None and cursor is not None:
                case.timestamp_ns = cursor
            if case.timestamp_ns is not None:
                cursor = case.timestamp_ns + int(case.seconds * 1e9)
            cases.append(case)
    return cases


_CTEST_STATUS = {'passed': PASS, 'failed': FAIL, 'notrun': SKIPPED}


def parse_ctest(root, source=None):
    """Parse a CTest ``Testing/<tag>/Test.xml`` tree."""
    testing = root.find('Testing')
    if testing is None:
        return []
    cursor = None
    start = testing.findtext('StartTestTime')
    if start and start.strip().isdigit():
        cursor = int(start.strip()) * 1_000_000_000
    cases = []
    for test in testing.findall('Test'):
        seconds = 0.0
        completion = None
        for measurement in test.iter('NamedMeasurement'):
            name = measurement.get('name')
            if name == 'Execution Time':
                seconds = _seconds(measurement.findtext('Value'))
            elif name == 'Completion Status':
                completion = (measurement.findtext('Value') or '').strip()
        status = _CTEST_STATUS.get(test.get('Status'), ERROR)
        message = None
        if status != PASS:
            output = test.find('Results/Measurement/Value')
            message = completion or ''
            if output is not None and output.text:
                message = f'{message}\n{output.text[-_MESSAGE_MAX:]}'
            message = message.strip()[:_MESSAGE_MAX] or None
        cases.append(TestCase(
            suite='ctest', classname='', name=test.findtext('Name') or '',
            status=status, seconds=seconds, timestamp_ns=cursor,
            message=message, source=source))
        if cursor is not None:
            cursor += int(seconds * 1e9)
    return cases


def find_result_files(base, since=None):
    """
    Find XML files under ``base`` modified at or after ``since``.

    :param since: seconds since the epoch, or None for all files
    """
    found = []
    if not base or not os.path.isdir(base):
        return found
    for dirpath, dirnames, filenames in os.walk(base):
        # CMake trees are large; skip what cannot hold results
        dirnames[:] = [
            d for d in dirnames
            if d not in ('CMakeFiles', '.git', '__pycache__')]
        for filename in filenames:
            if not filename.endswith('.xml'):
                continue
            path = os.path.join(dirpath, filename)
            try:
                if since is not None and os.path.getmtime(path) < since:
                    continue
            except OSError:
                continue
            found.append(path)
    return sorted(found)


def collect(base, since=None):
    """
    Collect the test cases a package's test run produced.

    JUnit files are preferred. CTest's own Test.xml is used only when there
    are none, since ament packages report the same tests in both.

    :returns: a list of :class:`TestCase`
    """
    junit, ctest = [], []
    for path in find_result_files(base, since):
        try:
            root = ElementTree.parse(path).getroot()
            if root.tag in ('testsuites', 'testsuite'):
                junit += parse_junit(root, path)
            elif root.tag == 'Site':
                ctest += parse_ctest(root, path)
        except Exception:  # noqa: B902
            # one unreadable file must not hide the package's other results
            continue
    return junit or ctest
