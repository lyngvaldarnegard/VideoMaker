FROM python:3.12-slim

# ffmpeg does the rendering; no third-party video service, no watermark.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY worker ./worker

CMD ["python", "-m", "worker.entrypoints.worker"]
