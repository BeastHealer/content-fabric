FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY samples ./samples

ENV PYTHONUNBUFFERED=1 \
    CEH_DATA=/app/data \
    CEH_HOST=0.0.0.0 \
    CEH_PORT=8000

RUN mkdir -p /app/data
VOLUME /app/data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"

CMD ["sh", "-c", "python -m uvicorn app.main:app --host 0.0.0.0 --port ${CEH_PORT:-8000}"]
