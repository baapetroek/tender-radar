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
Description=Тендерный радар — 11:01, 13:01, 15:01, 17:01 по Казахстану

[Timer]
OnCalendar=*-*-* 11,13,15,17:01:00 Asia/Almaty
Persistent=false

[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable --now tender-radar.timer >/dev/null

echo
echo "== Проверка доступа к площадкам с этого сервера =="
sudo -u radar RADAR_DIR="$BASE/repo" "$BASE/venv/bin/python" "$BASE/repo/bot/radar_bot.py" --probe || true
echo
echo "Готово. Робот будет запускаться в 11:01, 13:01, 15:01 и 17:01 по времени Казахстана; с 18:00 до 11:00 не обновляет."
echo "Запустить сейчас:   sudo systemctl start tender-radar"
echo "Смотреть журнал:    journalctl -u tender-radar -n 50 --no-pager"
echo "Сменить пароль/токен: curl -fsSL https://raw.githubusercontent.com/$REPO_SLUG/main/bot/install.sh | sudo RESET_SECRETS=1 bash"
