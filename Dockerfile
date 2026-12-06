FROM mcr.microsoft.com/playwright/python:v1.60.0-noble
WORKDIR /app
COPY requirements.txt requirements-service.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-service.txt \
    && mkdir -p /data && chown pwuser:pwuser /data
COPY --chown=pwuser:pwuser volrota_sync/ ./volrota_sync/
COPY --chown=pwuser:pwuser alembic/ ./alembic/
COPY --chown=pwuser:pwuser alembic.ini ./
COPY --chown=pwuser:pwuser legacy/__init__.py legacy/volrota_bulk_v12.py legacy/volrota_vk_to_wp_v6_4.py ./legacy/
USER pwuser
ENTRYPOINT ["python", "-m", "volrota_sync"]
