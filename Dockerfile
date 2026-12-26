FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Chrome runs on a virtual screen (app/browser).
# x11vnc + noVNC share that screen when the Cloudflare check is passed from a phone.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 xvfb fonts-dejavu-core x11vnc novnc websockify \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt

# Install a matched pair at build time. Google ships Linux Chrome for Testing
# for x86-64 only, so ARM builds use Debian's Chromium and its matching driver.
RUN <<'INSTALL'
set -e
if [ "$(dpkg --print-architecture)" = amd64 ]; then
    python -m playwright install --with-deps --no-shell chromium
    python - <<'PY'
import io, pathlib, subprocess, urllib.request, zipfile
from playwright.sync_api import sync_playwright

with sync_playwright() as pw:
    chrome = pw.chromium.executable_path
version = subprocess.check_output([chrome, "--version"], text=True).split()[-1]
url = f"https://storage.googleapis.com/chrome-for-testing-public/{version}/linux64/chromedriver-linux64.zip"
driver = pathlib.Path("/usr/local/bin/chromedriver")
with urllib.request.urlopen(url, timeout=90) as response, zipfile.ZipFile(io.BytesIO(response.read())) as archive:
    driver.write_bytes(archive.read("chromedriver-linux64/chromedriver"))
driver.chmod(0o755)
subprocess.run([driver, "--version"], check=True)
PY
else
    apt-get update
    apt-get install -y --no-install-recommends chromium-driver
fi
rm -rf /var/lib/apt/lists/*
INSTALL

COPY bot.py .
COPY app ./app

RUN mkdir -p /data
VOLUME ["/data"]

CMD ["python", "bot.py"]
