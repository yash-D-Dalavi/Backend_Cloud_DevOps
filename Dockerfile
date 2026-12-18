FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

# Non-root user. /data is the volume mount point; it must exist and be owned by this
# user BEFORE the volume is mounted so Docker initialises the named volume with these perms.
RUN useradd --system --uid 10001 --home-dir /app app \
    && mkdir -p /data \
    && chown -R app:app /data /app

COPY --chown=app:app app ./app

USER app
ENV STORAGE_ROOT=/data
EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"

# ONE worker on purpose: crash recovery and the sweeper assume a single app instance per volume.
CMD ["uvicorn", "app.main:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8000"]
