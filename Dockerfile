FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# State lives on a volume so recordings, selections and revocations survive
# container restarts.
ENV RADIO_DB_PATH=/data/radio.db \
    RADIO_MEDIA_ROOT=/data/media

RUN mkdir -p /data && \
    useradd --create-home --uid 10001 radio && \
    chown -R radio:radio /data /app
USER radio

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"

CMD ["uvicorn", "app.asgi:app", "--host", "0.0.0.0", "--port", "8000"]
