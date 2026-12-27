# Speed and failures in Grafana

A dashboard for the timings of your checks. Prometheus and Grafana run in Docker on your
machine and listen only there, and nothing is sent anywhere else.

```sh
pip install "blast-radius[telemetry] @ git+https://github.com/geoff-jiang/blast-radius"
docker compose -f examples/grafana/compose.yaml up -d
export BLAST_RADIUS_TELEMETRY=http://localhost:9090/api/v1/otlp
blast-radius run examples/toy/breaks.json
```

Then open <http://localhost:3000>. It shows p50 and p95 for each step, the slowest projects,
which checks broke or could not be tested, and which steps ran out of time or memory.

To add checks that you ran before, label their saved results again:

```sh
blast-radius label results/*
```

They appear at the time you send them, not at the time they ran. Sending a check twice does
not count it twice, unless the two times are more than the dashboard's time range apart.

p50 and p95 come from histograms, so they can be a few percent off. To compare two setups,
such as before and after a change, choose a time range that covers only one of them.

Any other endpoint that accepts OpenTelemetry metrics over HTTP works too. Give its base
address, without `/v1/metrics`. If it needs a key, set `OTEL_EXPORTER_OTLP_HEADERS`.

To stop, use `docker compose -f examples/grafana/compose.yaml down`, with `-v` to delete the
measurements as well.
