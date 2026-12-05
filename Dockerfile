FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    MUSIC_MIX_HOST=0.0.0.0 \
    MUSIC_MIX_PORT=8000 \
    MUSIC_MIX_DATA_DIR=/app/sample_data \
    MUSIC_MIX_DB_PATH=/app/runtime/music_mix.sqlite3

WORKDIR /app

COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests
COPY docs ./docs
COPY README.md pyproject.toml requirements.txt ./

RUN mkdir -p /app/runtime

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

CMD ["python3", "-m", "music_mix_rerank.api"]
