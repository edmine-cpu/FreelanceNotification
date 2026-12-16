FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Chromium with a virtual screen places bids on Freelancehunt (app/browser).
# x11vnc + noVNC share that screen when the Cloudflare check is passed from a phone.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 xvfb fonts-dejavu-core x11vnc novnc websockify \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt \
    && python -m playwright install --with-deps --no-shell chromium \
    && rm -rf /var/lib/apt/lists/*

COPY bot.py .
COPY app ./app

RUN mkdir -p /data
VOLUME ["/data"]

CMD ["python", "bot.py"]
