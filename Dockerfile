FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg nodejs && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
ARG YT_DLP_REFRESH=20261215
RUN pip install --no-cache-dir --upgrade --pre "yt-dlp[default,curl-cffi]"
COPY server.py .

EXPOSE 8080
CMD ["python3", "server.py"]
