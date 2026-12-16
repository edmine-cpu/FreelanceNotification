# One-off helper: the bot's own Chromium with a remote screen (noVNC) to sign
# in to Freelancehunt by hand. Built on top of the running bot image, so the
# profile in data/browser/freelancehunt always matches the bot's browser.
#   docker build --build-arg BOT_IMAGE="$(docker inspect fh-bots-notifier --format '{{.Config.Image}}')" \
#     -t fh-browser-login browser/login
ARG BOT_IMAGE
FROM ${BOT_IMAGE}

ENV TZ=Europe/Kyiv

RUN apt-get update \
    && apt-get install -y --no-install-recommends x11vnc novnc websockify \
    && rm -rf /var/lib/apt/lists/*

COPY login.sh /login.sh

EXPOSE 6080
CMD ["sh", "/login.sh"]
