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
  echo
  echo "Итоговые протоколы отслеживаемых закупок робот может присылать в Telegram."
  read -rp "Настроить Telegram сейчас? [y/N] " ANS </dev/tty || ANS=n
  if [[ "$ANS" =~ ^[YyДд] ]]; then
    echo "1) В Telegram откройте @BotFather, отправьте /newbot и придумайте имя — он пришлёт токен бота."
    echo "   Затем в @BotFather: /setprivacy → выберите бота → Disable (чтобы бот видел сообщения группы)."
    TT=""
    for TRY in 1 2 3; do
      echo "Вставьте токен бота (символы не отображаются; можно вставить всё сообщение BotFather целиком):"
      read -rs RAW </dev/tty; echo
      TT=$(printf '%s' "$RAW" | grep -oE '[0-9]{6,12}:[A-Za-z0-9_-]{30,}' | head -1 || true); unset RAW
      if [ -z "$TT" ]; then echo "   Это не похоже на токен (вид: 1234567890:AAH...). Попробуйте ещё раз."; continue; fi
      CHK=$(TELEGRAM_BOT_TOKEN="$TT" "$BASE/venv/bin/python" "$BASE/repo/bot/radar_bot.py" --tg-check || true)
      case "$CHK" in
        @*) echo "   Токен принят, бот ${CHK% PRIVACY}."
            [[ "$CHK" == *PRIVACY ]] && echo "   Внимание: у бота включён privacy mode. В @BotFather: /setprivacy → ${CHK% PRIVACY} → Disable, потом удалите бота из группы и добавьте снова."
            break ;;
        *) echo "   ${CHK#ERR:}"; TT="" ;;
      esac
    done
    if [ -z "$TT" ]; then echo "Telegram не настроен. Повторите: curl -fsSL https://raw.githubusercontent.com/$REPO_SLUG/main/bot/install.sh | sudo TG_SETUP=1 bash"; else
    sed -i '/^TELEGRAM_/d' "$ENVF"; echo "TELEGRAM_BOT_TOKEN=$TT" >> "$ENVF"
    echo "2) Теперь напишите в рабочей группе (где есть бот) любое сообщение, например /start. Жду до 5 минут…"
    echo "   Если протоколы нужны только вам — напишите боту в личку."
    CID=$(TELEGRAM_BOT_TOKEN="$TT" "$BASE/venv/bin/python" "$BASE/repo/bot/radar_bot.py" --tg-link || true)
    unset TT
    if [ -n "$CID" ]; then
      echo "TELEGRAM_CHAT_ID=$CID" >> "$ENVF"
      set -a; . "$ENVF"; set +a
      "$BASE/venv/bin/python" "$BASE/repo/bot/radar_bot.py" --test-notify || true
      echo "Проверьте Telegram — должно прийти пробное сообщение."
    else
      echo "Сообщение боту не получено. Повторите позже: curl -fsSL https://raw.githubusercontent.com/$REPO_SLUG/main/bot/install.sh | sudo TG_SETUP=1 bash"
    fi
    fi
  fi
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
Description=Тендерный радар — 09:01, 11:01, 13:01, 15:01, 17:01 по МСК

[Timer]
OnCalendar=*-*-* 09,11,13,15,17:01:00 Europe/Moscow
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

systemctl daemon-reload
systemctl enable --now tender-radar.timer >/dev/null
systemctl enable --now tender-radar-poll.timer >/dev/null

echo
echo "== Проверка доступа к площадкам с этого сервера =="
sudo -u radar RADAR_DIR="$BASE/repo" "$BASE/venv/bin/python" "$BASE/repo/bot/radar_bot.py" --probe || true
echo
echo "Готово. Робот будет запускаться в 09:01, 11:01, 13:01, 15:01 и 17:01 по МСК; с 18:00 до 09:00 МСК не обновляет."
echo "Кнопка «Обновить» на сайте запускает робота в любое время (проверка раз в 2 минуты)."
echo "Запустить сейчас:   sudo systemctl start tender-radar"
echo "Смотреть журнал:    journalctl -u tender-radar -n 50 --no-pager"
echo "Настроить Telegram заново: curl -fsSL https://raw.githubusercontent.com/$REPO_SLUG/main/bot/install.sh | sudo TG_SETUP=1 bash"
echo "Сменить пароль/токен: curl -fsSL https://raw.githubusercontent.com/$REPO_SLUG/main/bot/install.sh | sudo RESET_SECRETS=1 bash"
