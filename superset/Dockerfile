FROM apache/superset:6.1.0@sha256:16b50bbef6648912a79e3293d418fefa743ce555d36c5af6b85d859119ed7f88

USER root
# The lean image ships without database drivers; add the hash-pinned Postgres driver.
COPY requirements.txt /tmp/requirements.txt
RUN uv pip install --python /app/.venv/bin/python --require-hashes --no-deps -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt
COPY superset_config.py /app/platform/superset_config.py
COPY talisman_policy.py /app/platform/talisman_policy.py
COPY brand_colors.py /app/platform/brand_colors.py
COPY theme_settings.py /app/platform/theme_settings.py
COPY feature_flags.py /app/platform/feature_flags.py
COPY rate_limits.py /app/platform/rate_limits.py
COPY sql_functions.py /app/platform/sql_functions.py
COPY connection_budget.py /app/platform/connection_budget.py
COPY refresh_cache.py /app/platform/refresh_cache.py
COPY analyst_access.py /app/platform/analyst_access.py
COPY viewer_access.py /app/platform/viewer_access.py
COPY check_access.py /app/platform/check_access.py
COPY first_start.py /app/platform/first_start.py
COPY bootstrap.sh /app/platform/bootstrap.sh
# The dashboard toolkit instance packs' page builders import (`import toolkit`): in the folder
# the image already has on PYTHONPATH, so nothing else changes on the import path. Its tests
# stay out of the image. (COPY --chmod would set the new folder's mode too, leaving it
# unreadable: the modes are set after.)
COPY toolkit/__init__.py toolkit/api.py toolkit/page.py toolkit/packs.py toolkit/preview.py \
     toolkit/run.py toolkit/run_tests.py toolkit/colors.py toolkit/add_theme.py \
     toolkit/color_preflight.py toolkit/dryrun.py /app/pythonpath/toolkit/
COPY toolkit/themes/light.json toolkit/themes/dark.json /app/pythonpath/toolkit/themes/
RUN chmod 0755 /app/pythonpath/toolkit /app/pythonpath/toolkit/themes \
 && chmod 0644 /app/pythonpath/toolkit/*.py /app/pythonpath/toolkit/themes/*.json
# The platform packs' pages (compose's additional context "packs"): each pack's dashboards/
# folder, its tests included (python -m toolkit.run_tests <pack>), at /app/packs/<pack>.
COPY --from=packs pipeline_health/dashboards/ /app/packs/pipeline_health/dashboards/
COPY --from=packs demo/dashboards/ /app/packs/demo/dashboards/
RUN find /app/packs -type d -exec chmod 0755 {} + \
 && find /app/packs -type f -exec chmod 0644 {} +
RUN chmod 0755 /app/platform/bootstrap.sh
# The shared chart-data cache (compose volume superset_data_cache); a new volume takes this
# folder's owner and mode.
RUN mkdir -p /app/superset_data_cache \
 && chown superset:superset /app/superset_data_cache \
 && chmod 0700 /app/superset_data_cache
ENV SUPERSET_CONFIG_PATH=/app/platform/superset_config.py
USER superset

CMD ["/app/platform/bootstrap.sh"]
