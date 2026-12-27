"""Send the timings and outcome of a check to an OpenTelemetry endpoint. Off unless asked for.

Everything is read from the finished result, so a check runs the same with or
without this. OpenTelemetry is an optional extra, imported only when it is used.
"""
import logging
import uuid
from datetime import datetime
from importlib import import_module
from urllib.parse import urlsplit

from . import __version__

SECONDS_TO_SEND = 10
# Named by prepare.py, but its report could be forged, so nothing else is passed on.
STAGES = ("unpack", "resolve", "install")
KINDS = {"runs": "tests", "rechecks": "recheck", "script": "script"}


class TelemetryError(RuntimeError):
    pass


def require(url):
    """Find out before a long check, not after it, that its timings could not be sent."""
    try:
        parts = urlsplit(url)
        usable = parts.scheme in ("http", "https") and parts.hostname
    except ValueError:
        usable = False
    if not usable:
        raise TelemetryError("--telemetry needs the address of an OpenTelemetry endpoint, such as http://localhost:4318")
    try:
        import_module("opentelemetry.sdk.metrics")
        import_module("opentelemetry.exporter.otlp.proto.http.metric_exporter")
    except ImportError:
        raise TelemetryError("--telemetry needs packages that are not installed. Install blast-radius with its "
                             '"telemetry" extra, or: pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-http') from None


def measurements(result, verdict=None):
    """Yield (metric, seconds, attributes) for everything that a finished check timed.

    Names of projects are included. Paths, test names, messages and output are not.
    """
    names = {"library": result["spec"]["library"], "dependent": result["spec"]["dependent"]}
    taken = datetime.fromisoformat(result["finished"]) - datetime.fromisoformat(result["started"])
    outcome = {"outcome": verdict["label"], "reason": verdict["reason"]} if verdict else {"outcome": "script"}
    yield "check", taken.total_seconds(), {**names, **outcome}
    for step, seconds in result.get("step_seconds", {}).items():
        yield "step", seconds, {**names, "step": step, "status": "ok"}
    for side, data in result["sides"].items():
        prepared = data["prepare"]
        if "seconds" in prepared:
            where = {**names, "side": side}
            if "cached" in prepared:
                where["cached"] = prepared["cached"]
            yield "step", prepared["seconds"], {**where, "step": "setup", "status": prepared["status"]}
            for stage in STAGES:
                if stage in prepared.get("stage_seconds", {}):
                    yield "stage", prepared["stage_seconds"][stage], {**where, "stage": stage}
        for kind, step in KINDS.items():
            for run in data.get(kind, []):
                yield "step", run["seconds"], {**names, "side": side, "step": step, "status": run["status"]}


def send(url, result, verdict=None):
    """Send one finished check. Sending the same one again does not count it twice."""
    _export(url, result["run_id"], measurements(result, verdict))


def send_error(url, spec, seconds, error):
    """Count a check that stopped before it had a result."""
    _export(url, uuid.uuid4().hex, [("check", seconds, {
        "library": spec.library, "dependent": spec.dependent, "outcome": "error", "reason": type(error).__name__})])


def _export(url, run_id, measured):
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.sdk.metrics import Histogram, MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader, MetricExportResult
    from opentelemetry.sdk.metrics.view import ExponentialBucketHistogramAggregation
    from opentelemetry.sdk.resources import Resource

    # Each check is an instance of its own that reports its totals once. A counter shared
    # between short-lived processes would start again from zero in each of them.
    # Resource.create() would add what OTEL_RESOURCE_ATTRIBUTES says, which is not ours to send.
    resource = Resource({"service.name": "blast-radius", "service.version": __version__, "service.instance.id": run_id})
    reader = InMemoryMetricReader(preferred_aggregation={Histogram: ExponentialBucketHistogramAggregation()})
    provider = MeterProvider([reader], resource, shutdown_on_exit=False)
    meter = provider.get_meter("blast_radius", __version__)
    metrics = {
        "check": meter.create_histogram("blast_radius.check.duration", "s", "One project checked on both versions"),
        "step": meter.create_histogram("blast_radius.step.duration", "s", "One step of a check"),
        "stage": meter.create_histogram("blast_radius.setup.stage.duration", "s", "One part of installing one side"),
    }
    for metric, seconds, attributes in measured:
        metrics[metric].record(seconds, attributes)
    data = reader.get_metrics_data()
    provider.shutdown()
    if data is None:
        raise TelemetryError("OpenTelemetry is turned off by OTEL_SDK_DISABLED")

    said = _Said()
    logger = logging.getLogger("opentelemetry")
    logger.addHandler(said)
    exporter = OTLPMetricExporter(url.rstrip("/") + "/v1/metrics", timeout=SECONDS_TO_SEND)
    try:
        if exporter.export(data) is not MetricExportResult.SUCCESS:
            raise TelemetryError(said.last)
    finally:
        exporter.shutdown()
        logger.removeHandler(said)


class _Said(logging.Handler):
    """Keeps the exporter's last complaint, which is the only place it gives a reason."""
    last = "the endpoint did not accept it"

    def emit(self, record):
        self.last = record.getMessage()
