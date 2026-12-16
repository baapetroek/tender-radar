#!/usr/bin/env bash
# Установка робота «Тендерный радар» на Ubuntu/Debian.
# Запуск:  curl -fsSL https://raw.githubusercontent.com/baapetroek/tender-radar/main/bot/install.sh | sudo bash
set -euo pipefail
REPO_SLUG="${RADAR_REPO:-baapetroek/tender-radar}"
BASE=/opt/tender-radar
ENVF=/etc/tender-radar.env

[ "$(id -u)" = 0 ] || { echo "Запустите через sudo"; exit 1; }
echo "== Тендерный радар: установка робота =="

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git python3 python3-venv ca-certificates curl >/dev/null

id radar >/dev/null 2>&1 || useradd --system --home "$BASE" --shell /usr/sbin/nologin radar
mkdir -p "$BASE"
if [ -d "$BASE/repo/.git" ]; then
  git -C "$BASE/repo" fetch -q origin main && git -C "$BASE/repo" reset -q --hard origin/main
else
  git clone -q "https://github.com/$REPO_SLUG.git" "$BASE/repo"
fi
python3 -m venv "$BASE/venv"
"$BASE/venv/bin/pip" install -q --upgrade pip
"$BASE/venv/bin/pip" install -q -r "$BASE/repo/bot/requirements.txt"
chown -R radar:radar "$BASE"

if [ ! -s "$ENVF" ] || [ "${RESET_SECRETS:-0}" = 1 ]; then
  echo
  echo "Введите пароль сайта радара (символы не отображаются):"
  read -rs RP </dev/tty; echo
  echo "Вставьте токен GitHub с правом записи в $REPO_SLUG (символы не отображаются):"
  read -rs GT </dev/tty; echo
  umask 077
  printf 'RADAR_PASSWORD=%s\nGITHUB_TOKEN=%s\nRADAR_REPO=%s\nRADAR_DIR=%s\n' "$RP" "$GT" "$REPO_SLUG" "$BASE/repo" > "$ENVF"
  chmod 600 "$ENVF"; chown root:root "$ENVF"
  unset RP GT
  echo "Секреты сохранены в $ENVF (доступ только root)"
fi

if ! grep -q '^TELEGRAM_CHAT_ID=.' "$ENVF" 2>/dev/null || [ "${TG_SETUP:-0}" = 1 ]; then
  TGR="${TG_REPO:-baapetroek/tender-radar-tg}"
  echo
  echo "Итоговые протоколы робот присылает в Telegram. Telegram из России недоступен, поэтому бот работает"
  echo "в вашем скрипте Google, а связь с ним — через закрытый репозиторий GitHub $TGR."
  echo "Инструкция: https://github.com/$REPO_SLUG/blob/main/bot/apps-script/README.md"
  read -rp "Репозиторий и скрипт Google уже настроены (setup выполнен)? [y/N] " ANS </dev/tty || ANS=n
  if [[ "$ANS" =~ ^[YyДд] ]]; then
    radar_py() { ( set -a; . "$ENVF"; set +a; TG_REPO="$TGR" "$BASE/venv/bin/python" "$BASE/repo/bot/radar_bot.py" "$@" ); }
    CHK=$(radar_py --tg-check || true)
    case "$CHK" in
      @*) echo "   Связь есть, бот ${CHK% PRIVACY}."
          [[ "$CHK" == *PRIVACY ]] && echo "   Внимание: у бота включён privacy mode. В @BotFather: /setprivacy → ${CHK% PRIVACY} → Disable, потом удалите бота из группы и добавьте снова."
          sed -i '/^TELEGRAM_/d;/^TG_REPO=/d' "$ENVF"; echo "TG_REPO=$TGR" >> "$ENVF"
          echo "Теперь напишите в рабочей группе (где есть бот) любое сообщение, например /start. Жду до 5 минут…"
          echo "   (скрипт Google забирает сообщения раз в минуту — подождите)"
          echo "   Если протоколы нужны только вам — напишите боту в личку."
          CID=$(radar_py --tg-link || true)
          if [ -n "$CID" ]; then
            echo "TELEGRAM_CHAT_ID=$CID" >> "$ENVF"
            radar_py --test-notify || true
            echo "Через 1–2 минуты в группе должно появиться пробное сообщение."
          else
            echo "Сообщение не получено. Повторите позже: curl -fsSL https://raw.githubusercontent.com/$REPO_SLUG/main/bot/install.sh | sudo TG_SETUP=1 bash"
          fi ;;
      *) echo "   ${CHK#ERR:}"
         echo "Telegram не настроен. Исправьте и повторите: curl -fsSL https://raw.githubusercontent.com/$REPO_SLUG/main/bot/install.sh | sudo TG_SETUP=1 bash" ;;
    esac
  else
    echo "Хорошо, Telegram пропущен. Когда всё будет готово: curl -fsSL https://raw.githubusercontent.com/$REPO_SLUG/main/bot/install.sh | sudo TG_SETUP=1 bash"
  fi
fi

if [ "${VAULT_SETUP:-0}" = 1 ]; then
  echo
  echo "Логины площадок: введите мастер-пароль хранилища (тот, что задавали на сайте в «Логины площадок»)."
  sudo -u radar git -C "$BASE/repo" pull -q --ff-only 2>/dev/null || true
  OKV=""
  for TRY in 1 2 3; do
    read -rsp "Мастер-пароль (символы не отображаются): " VP </dev/tty; echo
    CHK=$(sudo -u radar env VAULT_PASSWORD="$VP" RADAR_DIR="$BASE/repo" "$BASE/venv/bin/python" "$BASE/repo/bot/radar_bot.py" --vault-check || true)
    case "$CHK" in
      OK:*) echo "   Хранилище открыто: ${CHK#OK:}"
            grep -v '^VAULT_PASSWORD=' "$ENVF" > "$ENVF.tmp"; printf 'VAULT_PASSWORD=%s\n' "$VP" >> "$ENVF.tmp"; mv "$ENVF.tmp" "$ENVF"; chmod 600 "$ENVF"; OKV=1; break ;;
      *) echo "   ${CHK#ERR:}" ;;
    esac
  done
  unset VP
  [ -z "$OKV" ] && echo "Мастер-пароль не сохранён. Повторите: curl -fsSL https://raw.githubusercontent.com/$REPO_SLUG/main/bot/install.sh | sudo VAULT_SETUP=1 bash"
fi

cat > /etc/systemd/system/tender-radar.service <<UNIT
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

cat > /etc/systemd/system/tender-radar.timer <<UNIT
[Unit]
Description=Тендерный радар — каждые 2 часа круглосуточно (01:01, 03:01 … 23:01 МСК)

[Timer]
OnCalendar=*-*-* 01,03,05,07,09,11,13,15,17,19,21,23:01:00 Europe/Moscow
Persistent=false

[Install]
WantedBy=timers.target
UNIT

# Кнопка «Обновить» на сайте: раз в 2 минуты проверяем, не запрошен ли прогон
cat > /etc/systemd/system/tender-radar-poll.service <<UNIT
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

cat > /etc/systemd/system/tender-radar-poll.timer <<UNIT
[Unit]
Description=Тендерный радар — проверка кнопки «Обновить» раз в 2 минуты

[Timer]
OnBootSec=2min
OnUnitInactiveSec=2min

[Install]
WantedBy=timers.target
UNIT

# Telegram-бот: команды из рабочей группы — проверка каждые 20 секунд (через закрытый репозиторий и скрипт Google)
cat > /etc/systemd/system/tender-radar-tg.service <<UNIT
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

systemctl daemon-reload
systemctl enable --now tender-radar.timer >/dev/null
systemctl enable --now tender-radar-poll.timer >/dev/null
systemctl enable tender-radar-tg.service >/dev/null; systemctl restart tender-radar-tg.service

echo
echo "== Проверка доступа к площадкам с этого сервера =="
sudo -u radar RADAR_DIR="$BASE/repo" "$BASE/venv/bin/python" "$BASE/repo/bot/radar_bot.py" --probe || true
echo
echo "Готово. Робот обновляет закупки каждые 2 часа круглосуточно (01:01, 03:01 … 23:01 МСК); ночью (22–08 МСК) сообщения в Telegram без звука."
echo "Кнопка «Обновить» на сайте запускает робота в любое время (проверка раз в 2 минуты)."
echo "Запустить сейчас:   sudo systemctl start tender-radar"
echo "Смотреть журнал:    journalctl -u tender-radar -n 50 --no-pager"
echo "Настроить Telegram заново: curl -fsSL https://raw.githubusercontent.com/$REPO_SLUG/main/bot/install.sh | sudo TG_SETUP=1 bash"
echo "Сменить пароль/токен: curl -fsSL https://raw.githubusercontent.com/$REPO_SLUG/main/bot/install.sh | sudo RESET_SECRETS=1 bash"
