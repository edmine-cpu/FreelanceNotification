FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Chrome runs on a virtual screen (app/browser).
# x11vnc + noVNC share that screen when the Cloudflare check is passed from a phone.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 xvfb fonts-dejavu-core x11vnc novnc websockify \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt

# Install Google's stable Linux package. Both the bot and login helper use this binary.
RUN python -m patchright install chrome \
    && google-chrome-stable --version \
    && rm -rf /var/lib/apt/lists/*

COPY bot.py .
COPY app ./app

# Chrome's Linux external-extension directory. Let Chrome verify and update Planet VPN.
ENV FH_BROWSER_VPN=fr
COPY browser/planet-vpn.json /usr/share/google-chrome/extensions/hipncndjamdcmphkgngojegjblibadbe.json

RUN mkdir -p /data
VOLUME ["/data"]

CMD ["python", "bot.py"]
