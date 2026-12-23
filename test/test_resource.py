# Copyright 2026 Open Source Robotics Foundation, Inc.
# Licensed under the Apache License, Version 2.0

from colcon_opentelemetry.resource import detect_ci
from colcon_opentelemetry.resource import detect_ros
from colcon_opentelemetry.resource import resource_attributes


def test_no_ci():
    assert detect_ci({}) == {}


def test_jenkins():
    attrs = detect_ci({
        'JENKINS_URL': 'https://ci.ros2.org/', 'JOB_NAME': 'ci_linux',
        'BUILD_NUMBER': '32362',
        'BUILD_URL': 'https://ci.ros2.org/job/ci_linux/32362/',
        'NODE_NAME': 'linux-agent', 'GIT_COMMIT': 'abc'})
    assert attrs == {
        'colcon.ci.system': 'jenkins',
        'cicd.pipeline.name': 'ci_linux',
        'cicd.pipeline.run.id': '32362',
        'cicd.pipeline.run.url.full':
            'https://ci.ros2.org/job/ci_linux/32362/',
        'cicd.worker.name': 'linux-agent',
        'vcs.ref.head.revision': 'abc',
    }


def test_github_actions():
    attrs = detect_ci({
        'GITHUB_ACTIONS': 'true', 'GITHUB_WORKFLOW': 'CI',
        'GITHUB_RUN_ID': '42', 'GITHUB_RUN_ATTEMPT': '2',
        'GITHUB_JOB': 'build',
        'GITHUB_SERVER_URL': 'https://github.com',
        'GITHUB_REPOSITORY': 'ros2/rclcpp', 'GITHUB_SHA': 'def',
        'GITHUB_REF_NAME': 'rolling', 'RUNNER_NAME': 'runner-1'})
    assert attrs['colcon.ci.system'] == 'github-actions'
    assert attrs['cicd.pipeline.run.url.full'] == \
        'https://github.com/ros2/rclcpp/actions/runs/42/attempts/2'
    assert attrs['cicd.pipeline.task.name'] == 'build'
    assert attrs['vcs.repository.url.full'] == \
        'https://github.com/ros2/rclcpp'


def test_gitlab():
    attrs = detect_ci({
        'GITLAB_CI': 'true', 'CI_PROJECT_PATH': 'g/p', 'CI_PIPELINE_ID': '9',
        'CI_JOB_NAME': 'test', 'CI_JOB_ID': '99'})
    assert attrs['colcon.ci.system'] == 'gitlab'
    assert attrs['cicd.pipeline.task.run.id'] == '99'


def test_ros():
    assert detect_ros({'ROS_DISTRO': 'rolling', 'RMW_IMPLEMENTATION':
                       'rmw_zenoh_cpp'}) == {
        'ros.distro': 'rolling', 'ros.rmw_implementation': 'rmw_zenoh_cpp'}


def test_instance_id_unique():
    assert resource_attributes({})['service.instance.id'] != \
        resource_attributes({})['service.instance.id']
