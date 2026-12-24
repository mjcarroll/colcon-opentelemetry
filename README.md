# colcon-opentelemetry

A [colcon](https://colcon.readthedocs.io) event handler that turns `colcon build` and `colcon test` into
[OpenTelemetry](https://opentelemetry.io) traces, metrics and logs, so a CI run can be
inspected and graphed from inside instead of rebuilt from console output.

```
pip install colcon-opentelemetry
colcon build          # writes log/latest_build/otel/{traces,metrics,logs}.jsonl
OTEL_EXPORTER_OTLP_ENDPOINT=http://collector:4318 colcon test   # and exports live
```

Once installed it is on by default. Disable it with `COLCON_OTEL=0`,
`OTEL_SDK_DISABLED=true` or `--event-handlers otel-`.

## What it records

**Traces.** Each invocation is one trace. Its spans:

```
colcon test                               colcon.result, package/test totals, critical path, parallelism
├── test rclcpp                           colcon.result, exit code, queue wait, test counts, log line counts
│   ├── ctest -C Release                  process.command_args, process.exit.code
│   ├── test TestNode.create_publisher    failed tests, and tests slower than COLCON_OTEL_TEST_SPAN_MIN_SECONDS
│   └── test test_time.TestTime.test_sleep
└── test rclpy
    └── python3 -m pytest
```

If `TRACEPARENT` (and `TRACESTATE`) is set, the root span becomes a child of that span. This is the
W3C environment carrier that the Jenkins OpenTelemetry plugin and other CI tools set. So
`colcon build` and `colcon test` in one CI job appear inside the job's trace. colcon also sets
`TRACEPARENT` for its child processes, so tests instrumented with OpenTelemetry nest under the run.

When colcon gets SIGTERM, which is how Jenkins stops a build on timeout or abort, packages still
running end with `colcon.still_running=true` and `colcon.result=cancellation`, and the data is
flushed. The trace then shows what was running when the build was killed.

**Logs.** Each line of package output is a log record in its package span's context, with
`log.iostream` set to stdout or stderr. Severity is ERROR or WARN for lines that look like
compiler, CMake, gtest or Python errors and warnings, and INFO otherwise. Every test case also
gets one record (`colcon.event=test_result`) with its name, suite, status, duration and failure
message. Per-test history lives here, not in metrics. colcon's own warnings are forwarded too.

**Flaky tests.** `colcon test --retest-until-pass` reruns failed CTest tests, and the result files
keep only the last attempt, so a test that failed once and then passed looks like a pass. The
extension follows CTest's result lines instead: such a test gets a WARN record
(`colcon.event=test_flaky`, `colcon.test.attempts`), its package span gets `colcon.tests.flaky`
and `colcon.tests.flaky_names`, and `colcon.tests.flaky` counts them by package.

**Metrics.** Low-cardinality metrics for dashboards and alerts:

| Metric | Type | Attributes |
|---|---|---|
| `colcon.run.duration` | histogram, s | `colcon.verb`, `colcon.result` |
| `colcon.package.duration` | histogram, s | `colcon.verb`, `colcon.result`, `colcon.package.name`, `colcon.package.type` |
| `colcon.package.queue_wait` | histogram, s | `colcon.verb` (time between dependencies done and the job starting: not enough workers) |
| `colcon.packages` | counter | `colcon.verb`, `colcon.result` |
| `colcon.tests` | counter | `colcon.package.name`, `colcon.test.status` (pass, fail, error, skipped) |
| `colcon.tests.flaky` | counter | `colcon.package.name` |
| `colcon.package.log_lines` | counter | `colcon.verb`, `colcon.package.name`, `log.severity` (warn, error) |
| `colcon.run.critical_path.duration` | gauge, s | `colcon.verb` |
| `colcon.run.parallelism` | gauge | `colcon.verb` |
| `colcon.ccache.requests` | counter | `colcon.verb`, `ccache.result` (with `COLCON_OTEL_CCACHE=1`) |
| `colcon.package.ccache.requests` | counter | `colcon.verb`, `colcon.package.name`, `ccache.result` (`hit`, `miss`, `uncacheable`; with `COLCON_OTEL_CCACHE=1`) |
| `system.cpu.load_average.1m`, `system.memory.utilization` | gauge | sampled during the run |

`colcon.result` values come from `cicd.pipeline.task.run.result`: `success`, `failure`,
`cancellation` and `skip`. A test job with failing tests is a `failure`, even though
`colcon test` exits 0.

**Resource.** `service.name=colcon` and a fresh `service.instance.id` per invocation (one Loki
stream each). Also host and OS, colcon versions, `ros.distro` and `ros.rmw_implementation`, and the
CI system using the OpenTelemetry `cicd.*` and `vcs.*` conventions: pipeline name, run id and URL,
worker, commit and branch. These are detected for Jenkins, GitHub Actions, GitLab CI and Buildkite.
`OTEL_SERVICE_NAME` and `OTEL_RESOURCE_ATTRIBUTES` override and extend them.

## Files and replay

Every run writes OTLP JSON, one request per line, to `<log path>/otel/`. The OpenTelemetry
Collector reads the same format (`otlpjsonfile` receiver). Archive the directory as a CI artifact
and ingest it later, when the build cannot reach a collector while it runs:

```
colcon-otel-replay 'log/*/otel' --endpoint https://collector.example:4318
```

Compress the files before archiving them: the logs of a full ROS 2 test run are about 130 MB, and
gzip makes them about 6 MB. The replay tool reads `traces.jsonl.gz` and friends as they are:

```
gzip log/*/otel/*.jsonl
```

To label a run archived without its CI details, add resource attributes as it is sent:
`--resource-attribute cicd.pipeline.run.id=233` (repeatable; replaces an attribute of that name).

When the collector sends logs to Loki, cap its log batches, e.g. a `batch` processor with
`send_batch_max_size: 1000`. Loki forwards each push to its ingester over gRPC, limited to 4 MiB by
default, and answers a larger push with a 503 that the collector retries without end.

## Reports

`colcon-otel-report` turns the trace files into Markdown for a CI summary or a PR comment, with no
backend. Given one run it shows phase and verb times, failures, flaky tests, the critical path,
ccache misses by package and the slowest packages and tests. Given two (base first), it compares
them: time changes, new and fixed failures, new flaky tests, packages that joined or left the
critical path, and per-package build times that moved by more than `--min-change` seconds and 20%.

```
colcon-otel-report log/                       # one run
colcon-otel-report nightly-123/ log/ -o report.md
```

A run is a directory searched for `traces.jsonl` (or `.gz`), or trace files, including a trace
fetched from Tempo or with `gcx traces get <id> -o json`.

## Configuration

All configuration is through environment variables, because colcon event handlers cannot add
command line options.

| Variable | Default | |
|---|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` (or the per-signal `..._TRACES_ENDPOINT` etc.) | unset | Enables live OTLP export. The other standard `OTEL_EXPORTER_OTLP_*` variables apply (headers, timeout, compression) |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `http/protobuf` | `grpc` needs `pip install colcon-opentelemetry[grpc]` |
| `OTEL_{TRACES,METRICS,LOGS}_EXPORTER` | `otlp` | `none` skips OTLP export of that signal (files are still written) |
| `COLCON_OTEL` | `1` | `0` disables the extension |
| `COLCON_OTEL_FILES` | `1` | `0` for no files, or a directory instead of `<log path>/otel` |
| `COLCON_OTEL_LOGS` | `all` | Package output to export: `all`, `stderr`, `failed` (every line of failed packages only) or `none` |
| `COLCON_OTEL_TEST_LOGS` | `all` | One record per test case: `all`, `failed` or `none` |
| `COLCON_OTEL_TEST_SPAN_MIN_SECONDS` | `30` | Passing tests at least this slow get a span (failed tests always do) |
| `COLCON_OTEL_LOG_LINE_MAX` | `4096` | Truncate longer output lines |
| `COLCON_OTEL_CCACHE` | `0` | `1` records `ccache --print-stats` deltas on the root span, and each package's hits and misses from ccache's statistics log (ccache 4.4 or later; `CCACHE_STATSLOG` is set for the run unless already set) |
| `COLCON_OTEL_SHUTDOWN_TIMEOUT` | `10` | Seconds colcon may wait at exit for OTLP export. Files are always written in full first |
| `COLCON_OTEL_TRACE_URL` | unset | Template printed at the end, e.g. `https://grafana.example/explore?...{trace_id}` |
| `OTEL_METRIC_EXPORT_INTERVAL` | `15000` | Milliseconds between metric exports during the run |

## CI recipes

**Jenkins**, with the OpenTelemetry plugin exporting `TRACEPARENT` into the build environment:
nothing else is needed. Without the plugin, set `TRACEPARENT` yourself so several colcon
invocations share one trace. For example, a trace id derived from the build:

```
TRACE_ID=$(printf '%s' "ci/$JOB_NAME/$BUILD_NUMBER" | sha256sum | cut -c1-32)
SPAN_ID=$(printf '%s' "$TRACE_ID/build" | sha256sum | cut -c1-16)
export TRACEPARENT="00-$TRACE_ID-$SPAN_ID-01"
```

**GitHub Actions:**

```yaml
env:
  OTEL_EXPORTER_OTLP_ENDPOINT: ${{ vars.OTEL_ENDPOINT }}
  OTEL_EXPORTER_OTLP_HEADERS: ${{ secrets.OTEL_HEADERS }}
steps:
  - run: colcon build && colcon test
  - uses: actions/upload-artifact@v4
    if: always()
    with: { name: otel, path: log/*/otel }
```

**Collector to Prometheus.** CI attributes are on the resource, so they reach Prometheus only
in `target_info`. To filter metrics by job or worker, enable `resource_to_telemetry_conversion`
on the `prometheusremotewrite` exporter, or copy the attributes you need with the `transform`
processor.

## Data and privacy

Command lines of the commands colcon runs are recorded (`process.command_args`), environment
variables are not. Package output is exported as logs. If build output can contain secrets, use
`COLCON_OTEL_LOGS=failed` or `none`, or redact in the collector.

## Notes

- Test totals can be lower than `colcon test-result` reports. For ament packages, `colcon test-result`
  counts each gtest case from its JUnit file and also each CTest entry in `Testing/*/Test.xml`. This
  extension reads the CTest file only for packages that wrote no JUnit files.
- Requires Python 3.9 and OpenTelemetry SDK 1.39 or later.
