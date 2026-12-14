# Meridian — runtime image for the Streamlit app and the batch pipeline.
#
# One image, two roles, because both read the same warehouse with the same pinned dependencies:
#
#   app        streamlit run app/streamlit_app.py   (default CMD, port 8501)
#   pipeline   python -m src.run_pipeline / python -m src.dataops   (compose profile "pipeline")
#
# Deliberate choices:
#   * The warehouse is NOT baked in. data/ is mounted (compose) or copied at run time. A model or
#     parquet file inside the image is a stale artefact nobody notices; a mounted volume is
#     inspectable and the freshness gate can actually fail on it.
#   * Non-root user. The app only reads DuckDB; there is no reason for it to be able to write to the
#     image filesystem.
#   * `requirements.txt` only — no ruff/pytest in the runtime image. The build is a production build,
#     so a dev tool sneaking into the image should fail the preflight, not be tolerated.

FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MERIDIAN_ENV=prod \
    MERIDIAN_DATA_DIR=/app/data \
    MERIDIAN_DUCKDB_PATH=/app/data/lakehouse/meridian.duckdb \
    MERIDIAN_REPORTS_DIR=/app/reports \
    MERIDIAN_LOGS_DIR=/app/logs

WORKDIR /app

# libgomp1: joblib/sklearn's OpenMP runtime. Without it `import sklearn` fails at prediction time,
# which is the single most common "works locally" break for this stack on Debian slim.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install -r requirements.txt

# Everything else is application code. Kept in a separate layer so a code change does not reinstall
# the 400 MB dependency tree.
COPY pyproject.toml ./
COPY app ./app
COPY src ./src
COPY ingest ./ingest
COPY ml ./ml
COPY genai ./genai
COPY metrics ./metrics
COPY dbt_project ./dbt_project
COPY .streamlit ./.streamlit
COPY supabase ./supabase

RUN useradd --create-home --uid 10001 meridian \
    && mkdir -p /app/data/lakehouse /app/reports /app/logs \
    && chown -R meridian:meridian /app
USER meridian

EXPOSE 8501

# The healthcheck is the app's own preflight, not an HTTP 200. A Streamlit process that is up but
# cannot read the warehouse serves blank pages; that must be unhealthy.
HEALTHCHECK --interval=30s --timeout=20s --start-period=40s --retries=3 \
    CMD python -m src.dataops preflight --json > /dev/null || exit 1

CMD ["streamlit", "run", "app/streamlit_app.py", \
     "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true"]
