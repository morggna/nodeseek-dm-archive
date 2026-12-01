FROM python:3.13-slim

WORKDIR /app

COPY db.py server.py index.html ./
COPY userscript ./userscript

RUN useradd -r -u 10001 -m appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app

USER appuser

ENV ARCHIVE_BIND_HOST=0.0.0.0 \
    ARCHIVE_BIND_PORT=18790 \
    ARCHIVE_DB_PATH=/app/data/nodeseek_dm.sqlite3

EXPOSE 18790

CMD ["python3", "/app/server.py"]
