# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

"""Resource attributes: host, CI system and ROS environment."""

import os
import platform
import socket
import sys
import uuid

from colcon_opentelemetry import __version__


def _os_type():
    if sys.platform.startswith('linux'):
        return 'linux'
    if sys.platform == 'darwin':
        return 'darwin'
    if sys.platform == 'win32':
        return 'windows'
    return sys.platform


def _pick(env, mapping):
    return {key: env[var] for key, var in mapping.items() if env.get(var)}


def detect_ci(env=None):
    """
    Detect the CI system from its environment variables.

    Attribute names follow the OpenTelemetry ``cicd.*`` and ``vcs.*``
    semantic conventions. The pipeline is the CI job or workflow, the task
    is the CI job step inside it (GitHub Actions and GitLab jobs).

    :returns: a dict of resource attributes, empty outside CI
    """
    env = os.environ if env is None else env
    attrs = {}
    if env.get('GITHUB_ACTIONS') == 'true':
        attrs['colcon.ci.system'] = 'github-actions'
        attrs.update(_pick(env, {
            'cicd.pipeline.name': 'GITHUB_WORKFLOW',
            'cicd.pipeline.run.id': 'GITHUB_RUN_ID',
            'cicd.pipeline.task.name': 'GITHUB_JOB',
            'cicd.worker.name': 'RUNNER_NAME',
            'vcs.ref.head.revision': 'GITHUB_SHA',
            'vcs.ref.head.name': 'GITHUB_REF_NAME',
        }))
        server = env.get('GITHUB_SERVER_URL', 'https://github.com')
        repo = env.get('GITHUB_REPOSITORY')
        if repo:
            attrs['vcs.repository.url.full'] = f'{server}/{repo}'
            if env.get('GITHUB_RUN_ID'):
                url = f'{server}/{repo}/actions/runs/{env["GITHUB_RUN_ID"]}'
                if env.get('GITHUB_RUN_ATTEMPT'):
                    url += f'/attempts/{env["GITHUB_RUN_ATTEMPT"]}'
                attrs['cicd.pipeline.run.url.full'] = url
    elif env.get('GITLAB_CI') == 'true':
        attrs['colcon.ci.system'] = 'gitlab'
        attrs.update(_pick(env, {
            'cicd.pipeline.name': 'CI_PROJECT_PATH',
            'cicd.pipeline.run.id': 'CI_PIPELINE_ID',
            'cicd.pipeline.run.url.full': 'CI_PIPELINE_URL',
            'cicd.pipeline.task.name': 'CI_JOB_NAME',
            'cicd.pipeline.task.run.id': 'CI_JOB_ID',
            'cicd.pipeline.task.run.url.full': 'CI_JOB_URL',
            'cicd.worker.name': 'CI_RUNNER_DESCRIPTION',
            'cicd.worker.id': 'CI_RUNNER_ID',
            'vcs.ref.head.revision': 'CI_COMMIT_SHA',
            'vcs.ref.head.name': 'CI_COMMIT_REF_NAME',
            'vcs.repository.url.full': 'CI_PROJECT_URL',
        }))
    elif env.get('JENKINS_URL') or (
        env.get('BUILD_URL') and env.get('JOB_NAME')
    ):
        attrs['colcon.ci.system'] = 'jenkins'
        attrs.update(_pick(env, {
            'cicd.pipeline.name': 'JOB_NAME',
            'cicd.pipeline.run.id': 'BUILD_NUMBER',
            'cicd.pipeline.run.url.full': 'BUILD_URL',
            'cicd.worker.name': 'NODE_NAME',
            'vcs.ref.head.revision': 'GIT_COMMIT',
            'vcs.ref.head.name': 'GIT_BRANCH',
            'vcs.repository.url.full': 'GIT_URL',
        }))
    elif env.get('BUILDKITE') == 'true':
        attrs['colcon.ci.system'] = 'buildkite'
        attrs.update(_pick(env, {
            'cicd.pipeline.name': 'BUILDKITE_PIPELINE_SLUG',
            'cicd.pipeline.run.id': 'BUILDKITE_BUILD_NUMBER',
            'cicd.pipeline.run.url.full': 'BUILDKITE_BUILD_URL',
            'cicd.pipeline.task.name': 'BUILDKITE_LABEL',
            'cicd.pipeline.task.run.id': 'BUILDKITE_JOB_ID',
            'cicd.worker.name': 'BUILDKITE_AGENT_NAME',
            'vcs.ref.head.revision': 'BUILDKITE_COMMIT',
            'vcs.ref.head.name': 'BUILDKITE_BRANCH',
            'vcs.repository.url.full': 'BUILDKITE_REPO',
        }))
    return attrs


def detect_ros(env=None):
    """Return attributes for the ROS environment colcon runs in."""
    env = os.environ if env is None else env
    return _pick(env, {
        'ros.distro': 'ROS_DISTRO',
        'ros.version': 'ROS_VERSION',
        'ros.rmw_implementation': 'RMW_IMPLEMENTATION',
    })


def resource_attributes(env=None):
    """
    Return the attributes for the OpenTelemetry resource of a colcon run.

    ``OTEL_SERVICE_NAME`` and ``OTEL_RESOURCE_ATTRIBUTES`` take precedence;
    they are merged on top by the caller.
    """
    try:
        from colcon_core import __version__ as colcon_core_version
    except ImportError:  # pragma: no cover
        colcon_core_version = 'unknown'
    attrs = {
        'service.name': 'colcon',
        # Each invocation is its own instance: Loki keeps one stream each
        'service.instance.id': str(uuid.uuid4()),
        'host.name': socket.gethostname(),
        'host.arch': platform.machine().lower(),
        'os.type': _os_type(),
        'os.description': platform.platform(),
        'process.runtime.name': platform.python_implementation().lower(),
        'process.runtime.version': platform.python_version(),
        'colcon.core.version': colcon_core_version,
        'colcon.opentelemetry.version': __version__,
    }
    attrs.update(detect_ci(env))
    attrs.update(detect_ros(env))
    return attrs
