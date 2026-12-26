# No step here needs the network: uv is fetched and checksummed by the host.
ARG PYTHON_VERSION
FROM python:${PYTHON_VERSION}
COPY uv /usr/local/bin/uv
COPY prepare.py run_tests.py package_mirror.py probe.py scan.py /opt/blast-radius/
# In a directory of its own, because that directory goes on the tests' import path.
COPY blast_radius_recheck.py /opt/blast-radius/plugin/
# New volumes copy the ownership of the directory they are mounted over, which
# is how the unprivileged user gets writable volumes without a chown.
RUN useradd --uid 10001 --create-home blast-radius \
 && mkdir -p /venv /work/src /template /cache /out /input \
 && chown blast-radius:blast-radius /venv /work /work/src /cache /out \
 && chmod 755 /usr/local/bin/uv /opt/blast-radius/* \
 && chmod 644 /opt/blast-radius/plugin/*
USER blast-radius
WORKDIR /work
