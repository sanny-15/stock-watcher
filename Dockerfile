FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STATE_FILE=/data/state.json

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && mkdir -p /data /config \
    && useradd --system --uid 10001 --create-home watcher \
    && chown watcher:watcher /data /config

COPY --chown=watcher:watcher monitor.py dashboard.py ./

USER watcher

CMD ["python", "monitor.py"]
