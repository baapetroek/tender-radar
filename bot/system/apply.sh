#!/usr/bin/env bash
# Тендерный радар: применить системные настройки (службы и расписание systemd, зависимости Python).
# Без вопросов и идемпотентно: меняет только то, что отличается. Запускают установщик и служба автообновления (от root).
set -euo pipefail
BASE=/opt/tender-radar
ENVF=/etc/tender-radar.env
R="$BASE/repo"
CHANGED=0
unit() {  # записать юнит, если текст изменился
  local f="/etc/systemd/system/$1" tmp; tmp=$(mktemp)
  cat > "$tmp"
  if ! cmp -s "$tmp" "$f"; then mv "$tmp" "$f"; chmod 644 "$f"; CHANGED=1; echo "   обновлено: $1"; else rm -f "$tmp"; fi
}

# зависимости Python — только если изменился requirements.txt
REQ=$(sha256sum "$R/bot/requirements.txt" | cut -c1-16)
if [ "$(cat "$BASE/req.hash" 2>/dev/null || true)" != "$REQ" ]; then
  [ -x "$BASE/venv/bin/pip" ] || python3 -m venv "$BASE/venv"
  "$BASE/venv/bin/pip" install -q --upgrade pip
  "$BASE/venv/bin/pip" install -q -r "$R/bot/requirements.txt"
  echo "$REQ" > "$BASE/req.hash"; echo "   обновлены зависимости Python"
fi

unit tender-radar.service <<UNIT
[Unit]
Description=Тендерный радар — обновление закупок
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=radar
EnvironmentFile=$ENVF
WorkingDirectory=$BASE
ExecStart=$BASE/venv/bin/python $BASE/repo/bot/radar_bot.py
TimeoutStartSec=50min
Nice=10
UNIT

unit tender-radar.timer <<UNIT
[Unit]
Description=Тендерный радар — каждые 2 часа круглосуточно (01:01, 03:01 … 23:01 МСК)

[Timer]
OnCalendar=*-*-* 01,03,05,07,09,11,13,15,17,19,21,23:01:00 Europe/Moscow
Persistent=false

[Install]
WantedBy=timers.target
UNIT

# Кнопка «Обновить» на сайте: раз в 2 минуты проверяем, не запрошен ли прогон
unit tender-radar-poll.service <<UNIT
[Unit]
Description=Тендерный радар — прогон по кнопке «Обновить» с сайта
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=radar
EnvironmentFile=$ENVF
WorkingDirectory=$BASE
ExecStart=$BASE/venv/bin/python $BASE/repo/bot/radar_bot.py --if-requested
TimeoutStartSec=50min
Nice=10
UNIT

unit tender-radar-poll.timer <<UNIT
[Unit]
Description=Тендерный радар — проверка кнопки «Обновить» раз в 2 минуты

[Timer]
OnBootSec=2min
OnUnitInactiveSec=2min

[Install]
WantedBy=timers.target
UNIT

# Telegram-бот: команды из рабочей группы — проверка каждые 20 секунд (через закрытый репозиторий и скрипт Google)
unit tender-radar-tg.service <<UNIT
[Unit]
Description=Тендерный радар — команды Telegram-бота
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=radar
EnvironmentFile=$ENVF
WorkingDirectory=$BASE
ExecStart=$BASE/venv/bin/python $BASE/repo/bot/radar_bot.py --tg-loop
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
UNIT

# Автообновление: раз в 5 минут забирать новую версию с GitHub и применять (этот же файл)
unit tender-radar-update.service <<UNIT
[Unit]
Description=Тендерный радар — автообновление с GitHub
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash $R/bot/system/update.sh
TimeoutStartSec=15min
UNIT

unit tender-radar-update.timer <<UNIT
[Unit]
Description=Тендерный радар — проверка обновлений раз в 5 минут

[Timer]
OnBootSec=3min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
UNIT

[ "$CHANGED" = 1 ] && systemctl daemon-reload
systemctl enable --now tender-radar.timer tender-radar-poll.timer tender-radar-update.timer >/dev/null 2>&1
systemctl enable tender-radar-tg.service >/dev/null 2>&1
systemctl restart tender-radar-tg.service   # бот команд — сразу на новом коде
chown -R radar:radar "$BASE/repo" "$BASE/venv" 2>/dev/null || true
