FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

WORKDIR /app

# Install base PyPI dependencies before copying uv.lock so lockfile bumps do not
# invalidate the heavy third-party layer cache on the VPS (#967).
RUN pip install --no-cache-dir httpx python-dotenv rich invoke "pyyaml>=6,<7" \
    "psycopg[binary]>=3.2,<4" "boto3>=1.34,<2" \
    "opentelemetry-api>=1.24,<2" "opentelemetry-sdk>=1.24,<2" \
    "opentelemetry-exporter-otlp-proto-http>=1.24,<2" \
    "opentelemetry-instrumentation-logging>=0.45b0,<1" \
    "fastapi>=0.162,<1" "uvicorn[standard]>=0.28,<1" "pydantic>=2,<3"

# infra2-sdk is not on PyPI: uv.lock is the only pin. tools/sdk_requirement.py reads the
# wheel URL and sha256 from the lock, and pip verifies the hash (#1115).
# The release-asset CDN can answer with status 618, which pip reads as the wheel: make at
# most 3 attempts, as scripts/ci_retry.sh does (#2166).
COPY uv.lock tools/sdk_requirement.py /tmp/sdk/
RUN sdk="$(python /tmp/sdk/sdk_requirement.py /tmp/sdk/uv.lock)" \
    && for attempt in 1 2 3; do \
        pip install --no-cache-dir "pyyaml>=6,<7" "$sdk" && exit 0; \
        [ "$attempt" = 3 ] || sleep $((attempt * 5)); \
    done; exit 1

COPY platform/12.alerting/app.py /app/app.py
COPY common /app/common
COPY tools /app/tools

ENV PYTHONPATH=/app
EXPOSE 8080

CMD ["python", "app.py"]
