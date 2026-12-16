# Автодеплой на 173.242.51.44

```text
git push origin main → проверка сервером раз в 60 секунд → сборка → тесты → перезапуск
```

Обновляется `/opt/FreelanceNotification`, контейнер `fh-bots-notifier`.
Ветка `main` — источник production. Проверка запускается systemd-таймером,
поэтому GitHub Actions, SSH-секреты в GitHub и открытые webhook-порты не нужны.
Репозиторий публичный; сервер читает его по HTTPS. При переводе репозитория
в private потребуется настроить на сервере доступ на чтение.

## Скилл и быстрый порядок работы

Для ИИ-агентов есть скилл **`freelancenotify-server`**:
`/Users/nikitasorokin/.codex/skills/freelancenotify-server/SKILL.md`.
Он описывает разрешённое подключение, область работ и сохранение данных.
На этом Mac используй `ssh freelancenotify-prod`: SSH-ключ уже настроен, пароль не нужен.
Общие правила экономной работы находятся в [AGENTS.md](../AGENTS.md).

Автодеплой установлен и проверен 2026-09-28; повторная первоначальная настройка не нужна.

1. Проверь изменения и нужные тесты, закоммить только файлы своей задачи.
2. Отправь готовую версию: `git push origin main`.
3. Подожди до минуты до начала обновления плюс время сборки и проверки запуска.
4. Проверь результат одним подключением:

   ```sh
   ssh freelancenotify-prod 'systemctl is-active freelancenotify-deploy.timer; cat /var/lib/freelancenotify-deploy/deployed.json; docker inspect fh-bots-notifier --format "status={{.State.Status}} restarts={{.RestartCount}}"'
   ```

   Поле `revision` должно совпасть с отправленным commit (`git rev-parse HEAD`),
   контейнер должен работать без повторных рестартов. При незавершённом или неудачном
   деплое прочитай последние строки `journalctl -u freelancenotify-deploy.service -n 60 --no-pager`.
   Не запускай параллельно ручную сборку или второй процесс бота.

Серверный checkout закрепляется на SHA (detached HEAD); это нормально.
Команды `git pull` и обычный `docker compose up --build` на сервере для обновления не нужны.

## Что происходит после push

1. Сервер получает новый commit из `main`. Если изменений нет, контейнер не трогается.
2. Код экспортируется во временную папку. Собирается отдельный Docker-образ с SHA коммита.
3. В новом образе запускаются тесты без сети, production-данных и секретов.
   Отдельно проверяются `.env` и Compose-конфигурация. Старый бот в это время работает.
4. После успешных проверок бот останавливается, создаётся резервная копия `.env` и `data/`.
5. Сервер переключается на конкретный commit, пересоздаёт контейнер и проверяет
   успешный запуск Telegram polling и 20 секунд работы без рестартов.
6. При ошибке запуска возвращаются предыдущие код и образ. Данные автоматически
   не откатываются: это могло бы потерять новые настройки или повторить уведомления.
   Для изменений формата данных нужна обратная совместимость либо ручное восстановление копии.

Неудачный commit повторно не запускается каждую минуту. Исправь код и сделай новый push
либо используй `--retry` после исправления настроек. Сетевой сбой при получении кода
повторяется при следующем срабатывании таймера. Force-push, который убирает текущий
production commit из истории `main`, отклоняется; для отката используй `git revert`.
Изменённые вручную отслеживаемые файлы на сервере также останавливают деплой.

`.env` и `data/` находятся вне Git. Сохраняются пять последних резервных копий и
образы текущей и предыдущей версии. Удаление касается только ресурсов этого автодеплоя.
Docker запускает бота после перезагрузки сервера и перезапускает после сбоя.
Логи контейнера ограничены тремя файлами по 10 MB.

## Управление

```sh
ssh freelancenotify-prod
systemctl status freelancenotify-deploy.timer
journalctl -u freelancenotify-deploy.service -n 100 --no-pager
docker logs --tail 100 fh-bots-notifier
cat /var/lib/freelancenotify-deploy/deployed.json

# Проверить обновления немедленно
systemctl start freelancenotify-deploy.service

# Повторить попытку для commit, который раньше не прошёл проверку
/usr/local/sbin/freelancenotify-deploy --retry

# Приостановить / возобновить автоматические обновления
systemctl stop freelancenotify-deploy.timer
systemctl start freelancenotify-deploy.timer
```

Для ручного пересоздания текущего контейнера с правильным образом:

```sh
docker compose --project-name freelancenotifycation \
  --project-directory /opt/FreelanceNotification \
  -f /opt/FreelanceNotification/docker-compose.yml \
  -f /var/lib/freelancenotify-deploy/compose-image.json \
  up -d --no-build --pull never bot
```

## Автоотклик через браузер

Для проектов с решением проверки «core» бот генерирует отклик. Если в нём нет пропусков
(строки `[ ]` для кейса, отсутствующей цены или срока), он отправляет ставку на
Freelancehunt через Chromium в своём контейнере. Chromium работает с окном на
виртуальном экране Xvfb, потому что headless-режим Cloudflare блокирует. После отправки
в уведомлении о проекте появляется «Отклик отправлен». Если отправить не удалось, там же
остаются готовый текст и причина; снимок последней ошибки сохраняется в
`data/browser/last_error.png`.

Включение выполняется в `.env`: `FH_AUTO_SUBMIT=true`. `FH_AUTO_SUBMIT_DAILY_LIMIT`
(по умолчанию 20 в сутки) задаёт лимит, пока владелец не выбрал свой в боте
(«Автопилот → Лимит»). Режим автопилота, категории и минимальный бюджет тоже меняются
в боте и хранятся в `data/users/<id>/state.json`. Профиль с входом хранится
в `data/browser/freelancehunt`, счётчик отправленных за день откликов — рядом, в
`data/browser/freelancehunt.sent.json`.

### Проверка Cloudflare с телефона

Когда браузер упирается в проверку Cloudflare или истёкшую сессию, бот останавливает
автопилот и присылает кнопку «📱 Открыть браузер» (она же есть в «Автопилоте»).
Бот запускает Chromium на том же профиле на виртуальном экране и даёт ссылку
`https://fh.173-242-51-44.sslip.io/vnc.html#…` с одноразовым паролем VNC. Ссылка
открывается на телефоне. После проверки нажмите «✅ Готово, проверь». Через 15 минут
браузер закрывается сам, и бот так же проверяет вход.

Пока проверка не пройдена, готовые отклики автопилота встают в очередь
(`autopilot_queue` в `data/users/<id>/state.json`). Затем бот открывает
`/my/portfolio` и, если вход работает, снимает блокировку и отправляет очередь
с учётом дневного лимита. Каждый отправленный отклик отмечается в сообщении проекта.
Кнопка «Я прошёл проверку, продолжай» делает то же без телефона.

Как это устроено: noVNC слушает порт 6080 в контейнере, Compose публикует его только
на `127.0.0.1:6080`. Снаружи доступ идёт через nginx с HTTPS:
[nginx/freelancenotify-remote.conf](nginx/freelancenotify-remote.conf), на сервере
`/etc/nginx/sites-available/freelancenotify-remote`. Сертификат Let's Encrypt
(webroot `/var/www/freelancenotify-acme`) продлевает certbot. Адрес задаёт
`FH_REMOTE_URL`; пустое значение выключает кнопку.

### Лимит ставок Freelancehunt

У Freelancehunt есть собственный лимит: 20 ставок за 24 часа. Когда на странице проекта
написано «Достигнут лимит… после <дата>, <время>», бот запоминает это время
(`data/browser/freelancehunt.limit.json`) и до него не открывает браузер. Готовые отклики
автопилота уходят в ту же очередь. Владелец получает одно сообщение. Когда лимит снимется
и позволит лимит бота, бот сам отправит очередь в фоне и пришлёт итог.

### Вход с компьютера

Если ссылка с телефона недоступна, войдите заново через помощника входа:

```sh
# на VPS: собрать помощника входа поверх текущего образа бота и запустить его
cd /opt/FreelanceNotification
docker build --build-arg BOT_IMAGE="$(docker inspect fh-bots-notifier --format '{{.Config.Image}}')" \
  -t fh-browser-login browser/login
docker run -d --name fh-browser-login --init --shm-size=512m -p 127.0.0.1:6080:6080 \
  -v /opt/FreelanceNotification/data/browser/freelancehunt:/profile fh-browser-login

# на Mac: открыть туннель и затем http://localhost:6080/vnc.html
ssh -N -L 6080:127.0.0.1:6080 freelancenotify-prod

# после входа на VPS: сохранить сессию и освободить место
docker stop -t 20 fh-browser-login && docker rm fh-browser-login && docker rmi fh-browser-login
```

Пока открыт помощник входа, автоотклик может не сработать: профиль один.

## Установка или обновление самого механизма деплоя

Требуются Docker с Compose, Git, Python 3.12+, systemd и существующая установка бота
с контейнером `fh-bots-notifier`, `.env` и `data/`.

```sh
cd /opt/FreelanceNotification
sudo sh deploy/install.sh
```

Настройки путей и ветки: `/etc/default/freelancenotify-deploy`. Установленная копия
скрипта лежит в `/usr/local/sbin/freelancenotify-deploy`. После изменения `deploy/deploy.py`,
`deploy/install.sh` или unit-файлов дождись получения новой версии сервером и повтори
установку. Правки документации и тестов переустановки не требуют.
Обычные изменения бота применяются автоматически.

Проверка обработки ошибок деплоя без Docker и без production-данных:

```sh
python3 -m unittest discover -s deploy/tests -v
```
