# One image for the Dagster webserver, daemon and code location.
FROM ghcr.io/astral-sh/uv:0.13.6@sha256:af22a52f5eafef3d78e551599d405c02df61919d18028f0cea8eda93bc9986d0 AS uv

FROM python:3.13.13-slim-trixie@sha256:aa938a849bcb82dce8f49480f056ab82bf5c1c3ebc294f0430f37b6820e7f286 AS base
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/opt/app \
    PYTHONUNBUFFERED=1 \
    DAGSTER_HOME=/opt/dagster/home
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /opt/dagster/home --create-home app
WORKDIR /opt/app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY data_dashboards ./data_dashboards
COPY dbt ./dbt
COPY dagster/dagster.yaml /opt/dagster/home/dagster.yaml
COPY dagster/workspace.yaml.tmpl /opt/dagster/workspace.yaml.tmpl
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
# The root dbt project's name; dbt's node ids carry it (an install made before keeps its own).
ARG DBT_PROJECT_NAME=data_dashboards
# Build the dbt manifest at image build time; parsing needs no database connection. dbt deps
# links the local source and pack packages listed in dbt/packages.yml (no download).
RUN chmod 0755 /usr/local/bin/entrypoint.sh \
 && python -m data_dashboards.devtools.dbt_workdir name dbt \
 && cd dbt && ETL_DB_PASSWORD=parse-only dbt deps --profiles-dir . --no-send-anonymous-usage-stats \
 && ETL_DB_PASSWORD=parse-only dbt parse --profiles-dir . --no-send-anonymous-usage-stats \
 && mkdir -p /opt/app/state \
 && chown -R app:app /opt/app/dbt /opt/dagster /opt/app/state

FROM base AS test
RUN uv sync --frozen --no-install-project
COPY tests ./tests
USER app
CMD ["pytest", "-q", "-p", "no:cacheprovider"]

FROM base AS runtime
# The git revision the image is built from (compose passes DD_REVISION; go-live sets it).
ARG REVISION=unknown
LABEL org.opencontainers.image.revision=$REVISION
ENV DD_REVISION=$REVISION
USER app
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
