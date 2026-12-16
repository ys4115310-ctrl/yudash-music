FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg nodejs curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -L https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/latest/download/bgutil-pot-linux-x86_64 -o /usr/local/bin/bgutil-pot && chmod +x /usr/local/bin/bgutil-pot || true
WORKDIR /app
COPY requirements.txt .
ARG YT_DLP_REFRESH=20261215b
RUN pip install --no-cache-dir --upgrade --pre "yt-dlp[default,curl-cffi]" bgutil-ytdlp-pot-provider
COPY server.py .

EXPOSE 8080
CMD ["/bin/sh", "-c", "if [ -z "$RAPIDAPI_KEY" ] && [ -x /usr/local/bin/bgutil-pot ]; then /usr/local/bin/bgutil-pot server --host 127.0.0.1 --port 4416 >/tmp/bgutil.log 2>&1 & fi; python3 server.py"]
