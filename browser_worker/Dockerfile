FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    fonts-liberation \
    libasound2 \
    libatk1.0-0 \
    libcairo2 \
    libdbus-glib-1-2 \
    libegl1 \
    libgbm1 \
    libgtk-3-0 \
    libpango-1.0-0 \
    libx11-xcb1 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxrandr2 \
    libxt6 \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --shell /bin/bash worker

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

ENV HOME=/home/worker \
    XDG_CACHE_HOME=/home/worker/.cache

RUN python3 -m camoufox fetch \
    && chown -R worker:worker /home/worker \
    && chmod -R a+rX /usr/local/lib/python3.12/site-packages/fpgen

USER worker

COPY --chown=worker:worker server.py /app/server.py

EXPOSE 8091

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8091/health', timeout=4).read()" || exit 1

CMD ["python3", "/app/server.py"]
