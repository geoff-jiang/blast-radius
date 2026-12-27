"""Timings leave the machine only when asked for, and say only what the privacy page says."""
import http.server
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from blast_radius import cli, telemetry
from blast_radius.sandbox import SandboxError
from blast_radius.spec import parse_spec

SPEC = {"library": {"name": "lib", "old": "1.0", "new": {"path": "."}},
        "dependent": {"name": "app", "source": {"path": "."}}}


def finished():
    run = {"status": "completed", "exit_code": 0, "seconds": 4.0, "counts": None}
    return {
        "run_id": "a-run", "started": "2026-01-01T00:00:00+00:00", "finished": "2026-01-01T00:01:30+00:00",
        "spec": parse_spec(SPEC).to_dict(), "step_seconds": {"fetch": 1.5},
        "sides": {
            "old": {"prepare": {"status": "ok", "seconds": 9.0, "library_version": "1.0",
                                "stage_seconds": {"install": 8.0, "made up": 1.0}},
                    "runs": [run, {**run, "status": "timeout"}], "rechecks": [run]},
            "new": {"prepare": {"status": "skipped"}, "runs": []}}}


VERDICT = {"label": "could_not_test", "reason": "new_timeout", "summary": "secret", "detail": "secret"}


def test_everything_timed_is_measured():
    names = {"library": "lib", "dependent": "app"}
    old = {**names, "side": "old"}
    assert list(telemetry.measurements(finished(), VERDICT)) == [
        ("check", 90.0, {**names, "outcome": "could_not_test", "reason": "new_timeout"}),
        ("step", 1.5, {**names, "step": "fetch", "status": "ok"}),
        ("step", 9.0, {**old, "step": "setup", "status": "ok"}),
        ("stage", 8.0, {**old, "stage": "install"}),  # and not the stage that prepare.py does not have
        ("step", 4.0, {**old, "step": "tests", "status": "completed"}),
        ("step", 4.0, {**old, "step": "tests", "status": "timeout"}),
        ("step", 4.0, {**old, "step": "recheck", "status": "completed"})]


def test_cached_setups_are_told_apart():
    result = finished()
    result["sides"]["old"]["prepare"]["cached"] = True
    cached = [(metric, attributes.get("step")) for metric, _, attributes in telemetry.measurements(result)
              if attributes.get("cached")]
    assert cached == [("step", "setup"), ("stage", None)]


def test_older_results_can_be_measured():
    result = finished()
    del result["step_seconds"]
    assert len(list(telemetry.measurements(result, VERDICT))) == 6


@pytest.fixture
def endpoint():
    """An OpenTelemetry endpoint. Yields its address and what it was sent, as (path, body)."""
    got = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(400 if self.path.startswith("/refuse") else 200)
            self.end_headers()

        def log_message(self, *args):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}", got
        server.shutdown()


def saved(tmp_path):
    (tmp_path / "result.json").write_text(json.dumps(finished()))
    return str(tmp_path)


def test_nothing_is_sent_unless_asked(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("BLAST_RADIUS_TELEMETRY", raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")  # meant for something else
    monkeypatch.setattr(telemetry, "_export", lambda *args: pytest.fail("sent"))
    assert cli.main(["label", saved(tmp_path)]) == 0
    loaded = subprocess.run([sys.executable, "-c", "import sys, blast_radius.cli; print('opentelemetry' in sys.modules)"],
                            capture_output=True, text=True, check=True)
    assert loaded.stdout.strip() == "False"


@pytest.mark.parametrize("url", ["localhost:4318", "ftp://localhost", "http://", "http://["])
def test_unusable_address_is_refused_before_the_check(url, capsys):
    assert cli.main(["--telemetry", url, "run", "missing.json"]) == 2
    assert "--telemetry needs the address" in capsys.readouterr().err


def test_missing_packages_are_reported_before_the_check(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "opentelemetry.sdk.metrics", None)
    assert cli.main(["--telemetry", "http://localhost:4318", "run", "missing.json"]) == 2
    assert "pip install opentelemetry-sdk" in capsys.readouterr().err


def test_what_is_sent(tmp_path, endpoint, monkeypatch, capsys):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "host.name=secret")
    url, got = endpoint
    assert cli.main(["--telemetry", url + "/", "label", saved(tmp_path)]) == 0
    assert capsys.readouterr().err == ""
    ((path, body),) = got
    assert path == "/v1/metrics"
    (resource,) = ExportMetricsServiceRequest.FromString(body).resource_metrics
    assert {a.key for a in resource.resource.attributes} == {"service.name", "service.version", "service.instance.id"}
    (scope,) = resource.scope_metrics
    points = {metric.name: metric.exponential_histogram for metric in scope.metrics}
    assert set(points) == {"blast_radius.check.duration", "blast_radius.step.duration", "blast_radius.setup.stage.duration"}
    assert all(histogram.aggregation_temporality == 2 for histogram in points.values())  # cumulative
    (check,) = points["blast_radius.check.duration"].data_points
    reason = json.loads((tmp_path / "verdict.json").read_text())["reason"]
    assert {a.key: a.value.string_value for a in check.attributes} == {
        "library": "lib", "dependent": "app", "outcome": "could_not_test", "reason": reason}
    assert b"secret" not in body and str(tmp_path).encode() not in body and str(Path.cwd()).encode() not in body


def test_failing_to_send_does_not_spoil_the_check(tmp_path, endpoint, capsys):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    url, got = endpoint
    assert cli.main(["--telemetry", url + "/refuse", "label", saved(tmp_path)]) == 0
    said = capsys.readouterr()
    assert "COULDN'T TEST" in said.out and "could not send timings" in said.err and "400" in said.err


def test_check_that_stops_is_counted_as_an_error(tmp_path, monkeypatch, capsys):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    (tmp_path / "spec.json").write_text(json.dumps(SPEC))
    sent = []

    def fail(*args, **kwargs):
        raise SandboxError("secret")
    monkeypatch.setattr(cli, "compare", fail)
    monkeypatch.setattr(telemetry, "_export", lambda url, run_id, measured: sent.extend(measured))
    assert cli.main(["--telemetry", "http://localhost:4318", "run", str(tmp_path / "spec.json")]) == 2
    ((metric, seconds, attributes),) = sent
    assert metric == "check" and seconds >= 0
    assert attributes == {"library": "lib", "dependent": "app", "outcome": "error", "reason": "SandboxError"}
