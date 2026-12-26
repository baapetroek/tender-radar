#!/usr/bin/env bash
# Тендерный радар: применить системные настройки (службы и расписание systemd, зависимости Python).
# Без вопросов и идемпотентно: меняет только то, что отличается. Запускают установщик и служба автообновления (от root).
set -euo pipefail
BASE=/opt/tender-radar
ENVF=/etc/tender-radar.env
R="$BASE/repo"          # данные (робот обновляет сам, без проверок)
C="$BASE/code"          # код, который запускается: меняет только root после проверки подписи (update.sh)
SIGNERS=/etc/tender-radar/allowed_signers
CHANGED=0
. "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/var.sh"   # права на папку установки: base_secured, secure_base, move_to_var, reverify_base
export GIT_NO_REPLACE_OBJECTS=1   # git от root не подменяет объекты по refs/replace (задача #29)
unit() {  # записать юнит, если текст изменился
  local f="/etc/systemd/system/$1" tmp; tmp=$(mktemp)
  cat > "$tmp"
  if ! cmp -s "$tmp" "$f"; then mv "$tmp" "$f"; chmod 644 "$f"; CHANGED=1; echo "   обновлено: $1"; else rm -f "$tmp"; fi
}

# доверенный ключ подписи обновлений кода (создаётся один раз; заменить можно только вручную от root)
mkdir -p /etc/tender-radar
if [ ! -s "$SIGNERS" ]; then
  echo 'radar-release namespaces="git" '"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFYYkfOin30klGSkEf0j/go8jKD5tzCNYyuFTTIjEfY2" > "$SIGNERS"
  chmod 644 "$SIGNERS"; echo "   записан доверенный ключ подписи обновлений"
fi
# --- права (один раз, задача #28): $BASE и всё, что использует root, — root; рабочие файлы робота — в $BASE/var (radar).
# Порядок: если идёт прогон (возможно, прежней версии кода со старыми путями) — отложить, ничего не трогая: update.sh
# повторит apply, пока перенос не сделан (base_secured) → остановить таймеры прогонов и бота (он мог остаться на прежней
# версии) → ещё раз проверить, что прогона нет → $BASE становится root (с этого момента робот ничего в нём не подменит,
# в том числе папку var по пути переноса — поэтому root раньше переноса) → папка var → перенос прежних файлов в var →
# таймеры и бот включаются в конце apply.sh (при ошибке — ловушкой EXIT).
# Код новой версии готов к этому в любой момент: пишет в var (пока $BASE его, создаёт var сам), читает файл из прежнего
# места, если в var его ещё нет, и учитывает прежний run.lock.
if id radar >/dev/null 2>&1; then
  if [ "$(owner_uid "$BASE")" = 0 ]; then
    # новая установка, перенос уже сделан или прерван после смены владельца — довести (повторный вызов ничего не меняет)
    base_secured "$BASE" || make_var "$BASE" radar
    move_to_var "$BASE" radar
  elif [ ! -f "$C/bot/radar/paths.py" ]; then   # установщик: указатель code ещё на прежней версии (её файлы — прямо в $BASE)
    echo "   перенос рабочих файлов в $BASE/var отложен до переключения кода на новую версию (update.sh)"
  elif BUSY=$(radar_busy "$RUN_UNITS"); then
    echo "   перенос рабочих файлов в $BASE/var отложен: идёт $BUSY (повторю при следующей проверке обновлений)"
  else
    RESUME=1
    trap '[ "${RESUME:-0}" = 1 ] && { systemctl enable --now $RADAR_TIMERS || systemctl enable --now $RADAR_TIMERS_CORE; systemctl start tender-radar-tg.service; } >/dev/null 2>&1; true' EXIT
    trap 'exit 1' TERM INT HUP   # остановка службы по тайм-ауту — ловушка EXIT всё равно вернёт таймеры и бота
    systemctl stop $RADAR_TIMERS tender-radar-tg.service >/dev/null 2>&1 || true
    if BUSY=$(radar_busy); then   # прогон успел начаться
      echo "   перенос рабочих файлов в $BASE/var отложен: идёт $BUSY (повторю при следующей проверке обновлений)"
    else
      secure_base "$BASE"
      make_var "$BASE" radar
      move_to_var "$BASE" radar
      echo "   папка $BASE теперь принадлежит root; рабочие файлы робота — в $BASE/var"
    fi
    # таймеры — сразу, не в конце apply.sh: pip install может идти минуты, а пропущенный xx:01 не догоняется.
    # Но если дальше перепроверка (после перевода метки нет — secure_base её удаляет), не включаем: она снова их
    # остановит; вернёт их она сама или ловушка EXIT
    if base_secured "$BASE" && [ -f "$BASE/$VERIFIED_MARK" ]; then
      { systemctl enable --now $RADAR_TIMERS || systemctl enable --now $RADAR_TIMERS_CORE; } >/dev/null 2>&1 || true
    fi
  fi
fi

# --- перепроверка (один раз после перевода $BASE под root, задача #29): пока папка была роботу, он мог подменить src,
# releases и venv. Поэтому, пока перепроверка не сделана, root ничего не берёт из них: ни git в src, ни выпуск, ни
# venv/bin/pip. Клон src проверяется (подозрительный — заново с GitHub), выпуск пересобирается из src по подписи,
# venv создаётся с нуля в venv.new и встаёт на место.
# Порядок: таймеры прогонов и бот останавливаются (иначе кнопка «Обновить» раз в 2 минуты откладывала бы перепроверку
# бесконечно) → ждём конца идущего прогона (до 8 минут: update.sh ограничен 15 минутами) → перепроверка (перед каждой
# заменой — ещё раз, не запущен ли код робота) → таймеры и бот возвращаются (ловушка EXIT).
# Отложено (прогон не кончился) или сбой (нет GitHub, pip) — выпуск, venv и службы не трогаем: выход с кодом 0 / 1,
# update.sh повторит. Попытки — не чаще раза в час (отметка .reverify-try), кроме случая, когда кода нет совсем.
if id radar >/dev/null 2>&1 && ! base_secured "$BASE"; then
  echo "   папка $BASE ещё не переведена под root: выпуск, окружение Python и службы не трогаю (повторю при следующей проверке)"
  exit 0
fi
if id radar >/dev/null 2>&1 && [ ! -f "$BASE/$VERIFIED_MARK" ]; then
  if [ -L "$C" ] && ! reverify_due "$BASE"; then
    echo "   перепроверка папки $BASE отложена: прошлая попытка меньше часа назад (выпуск, окружение Python и службы не трогаю)"
    exit 0
  fi
  date +%s > "$BASE/$REVERIFY_TRY"
  RESUME=1
  trap '[ "${RESUME:-0}" = 1 ] && { systemctl enable --now $RADAR_TIMERS || systemctl enable --now $RADAR_TIMERS_CORE; systemctl start tender-radar-tg.service; } >/dev/null 2>&1; true' EXIT
  trap 'exit 1' TERM INT HUP
  systemctl stop $RADAR_TIMERS tender-radar-tg.service >/dev/null 2>&1 || true
  if ! BUSY=$(wait_idle "$RUN_UNITS" 480); then
    echo "   перепроверка папки $BASE отложена: $BUSY идёт дольше 8 минут (выпуск, окружение Python и службы не трогаю)"
    exit 0
  fi
  # папка code старой схемы (не указатель) не проверена: не переносим в src, выпуск пересоберётся
  if [ -e "$C" ] && [ ! -L "$C" ]; then rm -rf "$C"; fi
  SLUG=$(sed -n 's/^RADAR_REPO=//p' "$ENVF" 2>/dev/null | head -1); SLUG=${SLUG:-baapetroek/tender-radar}
  RV=0; reverify_base "$BASE" "https://github.com/$SLUG.git" "$SIGNERS" || RV=$?
  if [ "$RV" = 2 ]; then
    echo "   перепроверка папки $BASE отложена: запущен код робота (выпуск, окружение Python и службы не трогаю)"; exit 0
  elif [ "$RV" != 0 ]; then
    echo "ОШИБКА: перепроверка папки $BASE не завершена (выпуск, окружение Python и службы не тронуты)"; exit 1
  fi
  { systemctl enable --now $RADAR_TIMERS || systemctl enable --now $RADAR_TIMERS_CORE; } >/dev/null 2>&1 || true   # бот — в конце apply.sh (или ловушкой)
fi

# Код хранится по версиям: $BASE/releases/<коммит>, указатель $BASE/code переключается на новую версию мгновенно,
# а идущий прогон дорабатывает на старой. $BASE/src — клон GitHub (только root), откуда update.sh проверяет подписи.
S="$BASE/src"
release() {  # $1 = коммит из $S → releases/<коммит>, указатель code
  local sha="$1" d="$BASE/releases/$1"
  mkdir -p "$BASE/releases"
  if [ ! -d "$d/bot" ]; then
    rm -rf "$d.tmp"; mkdir -p "$d.tmp"
    git_root -C "$S" archive --prefix=bot/ "$sha:bot" | tar -x -C "$d.tmp"
    chown -R root:root "$d.tmp"; chmod -R go-w "$d.tmp"
    rm -rf "$d"; mv "$d.tmp" "$d"
  fi
  ln -sfn "$d" "$BASE/code.new" && mv -T "$BASE/code.new" "$BASE/code"
  echo "$sha" > "$BASE/released"
  ls -1dt "$BASE"/releases/*/ 2>/dev/null | tail -n +4 | xargs -r rm -rf   # храним 3 последних
}
if [ -d "$C/.git" ] && [ ! -L "$C" ]; then mv "$C" "$S"; echo "   перенос папки кода в src"; fi   # со старой схемы
if [ -e "$C" ] && [ ! -L "$C" ]; then  # обычная папка code (не git) мешает переключить указатель: mv -T не перезапишет папку
  rm -rf "$C.old"; mv "$C" "$C.old"; echo "   старая папка code перенесена в code.old"
fi
if [ ! -d "$S/.git" ]; then
  # клон только с GitHub: локальный $R — папка робота, git от root её не трогает. Нет GitHub — ждём
  SLUG=$(sed -n 's/^RADAR_REPO=//p' "$ENVF" 2>/dev/null | head -1); SLUG=${SLUG:-baapetroek/tender-radar}
  rm -rf "$S"
  if ! git_root clone -q "https://github.com/$SLUG.git" "$S" 2>/dev/null; then
    rm -rf "$S"; echo "   GitHub недоступен: клон для проверки подписей $S не создан — повторю при следующей проверке"
    [ -L "$C" ] && exit 0; exit 1
  fi
  echo "   создан клон для проверки подписей $S"
fi
chown -R root:root "$S"
if [ ! -L "$C" ]; then
  # первый выпуск — только последний коммит, подписанный доверенным ключом (как в update.sh), а не просто HEAD
  FIRST=""
  for c in $(git_root -C "$S" rev-list --max-count=400 HEAD); do
    if git_root -C "$S" -c gpg.format=ssh -c gpg.ssh.program=ssh-keygen \
         -c gpg.ssh.allowedSignersFile="$SIGNERS" verify-commit "$c" >/dev/null 2>&1; then FIRST=$c; break; fi
  done
  if [ -z "$FIRST" ]; then
    echo "ОШИБКА: на GitHub нет коммита, подписанного ключом radar-release (или нет ssh-keygen: apt-get install openssh-client)"; exit 1
  fi
  release "$FIRST"; echo "   код версии ${FIRST:0:7} (подпись проверена): $C → releases"
fi

# зависимости Python — только если изменился requirements.txt
REQ=$(sha256sum "$C/bot/requirements.txt" | cut -c1-16)
if [ "$(cat "$BASE/req.hash" 2>/dev/null || true)" != "$REQ" ]; then
  [ -x "$BASE/venv/bin/pip" ] || python3 -m venv "$BASE/venv"
  "$BASE/venv/bin/pip" install -q --upgrade pip
  "$BASE/venv/bin/pip" install -q -r "$C/bot/requirements.txt"
  echo "$REQ" > "$BASE/req.hash"; echo "   обновлены зависимости Python"
fi
# окружение Python тоже только для чтения роботу (иначе через него можно подменить код в обход подписи)
chown -R root:root "$BASE/venv"; chmod -R go-w "$BASE/venv"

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
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$BASE/venv/bin/python $C/bot/radar_bot.py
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
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$BASE/venv/bin/python $C/bot/radar_bot.py --if-requested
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
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$BASE/venv/bin/python $C/bot/radar_bot.py --tg-loop
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
UNIT

# Сверка с Контур.Закупками: закупки радара за 2 суток — файл sheet/kontur-radar.json в закрытом TG_REPO (в Google сервер
# не ходит; файл забирает проект бота в Google, radar.gs, в 08:20 МСК). Выгрузку из Контура делает ПК пользователя. 07:50 — после прогона 07:01.
unit tender-radar-kontur.service <<UNIT
[Unit]
Description=Тендерный радар — закупки радара для сверки с Контуром (файл в TG_REPO)
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=radar
EnvironmentFile=$ENVF
WorkingDirectory=$BASE
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$BASE/venv/bin/python $C/bot/radar_bot.py --kontur-sheet
TimeoutStartSec=10min
Nice=10
UNIT

unit tender-radar-kontur.timer <<UNIT
[Unit]
Description=Тендерный радар — сверка с Контуром раз в сутки (07:50 МСК)

[Timer]
OnCalendar=*-*-* 07:50:00 Europe/Moscow
Persistent=true

[Install]
WantedBy=timers.target
UNIT

# Новые за сутки закупки файлом Excel (лист на шаблон) в служебную группу, 11:00 МСК (08:00 UTC). Только читает данные.
unit tender-radar-daily.service <<UNIT
[Unit]
Description=Тендерный радар — новые за сутки закупки (Excel в служебную группу)
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=radar
EnvironmentFile=$ENVF
WorkingDirectory=$BASE
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=$BASE/venv/bin/python $C/bot/radar_bot.py --daily-xlsx
TimeoutStartSec=10min
Nice=10
UNIT

unit tender-radar-daily.timer <<UNIT
[Unit]
Description=Тендерный радар — выгрузка новых закупок раз в сутки (11:00 МСК)

[Timer]
OnCalendar=*-*-* 08:00:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
UNIT

# Автообновление: раз в 5 минут забирать новую версию с GitHub и применять (этот же файл)
unit tender-radar-update.service <<UNIT
[Unit]
Description=Тендерный радар — автообновление с GitHub
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash $C/bot/system/update.sh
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

# --- защита сервера (один раз): брандмауэр, fail2ban против перебора паролей SSH, автообновления безопасности
if [ ! -f "$BASE/.hardened-v1" ]; then
  echo "   защита сервера: брандмауэр, fail2ban, автообновления безопасности Ubuntu"
  export DEBIAN_FRONTEND=noninteractive
  apt-get install -y -qq ufw fail2ban unattended-upgrades python3-systemd >/dev/null 2>&1 || apt-get install -y -qq ufw fail2ban unattended-upgrades >/dev/null 2>&1 || true
  SSHP=$(sshd -T 2>/dev/null | awk '/^port /{print $2}' | sort -un); [ -z "$SSHP" ] && SSHP=22
  if command -v ufw >/dev/null 2>&1; then
    # всё, что сейчас слушает извне (не только SSH), оставляем открытым — чтобы не сломать другие сервисы сервера
    LP() { ss -Hl"$1"n 2>/dev/null | awk '{print $4}' | grep -vE '^(127\.|\[::1\]|\[::ffff:127\.)' | sed -E 's/.*:([0-9]+)$/\1/' | grep -E '^[0-9]+$' | sort -un || true; }
    TCP=$(LP t); UDP=$(LP u)
    for p in $SSHP $TCP; do ufw allow "$p/tcp" >/dev/null; done
    for p in $UDP; do ufw allow "$p/udp" >/dev/null; done
    ufw default deny incoming >/dev/null; ufw default allow outgoing >/dev/null
    ufw --force enable >/dev/null && echo "   брандмауэр включён; открыто TCP: $(echo $SSHP $TCP | tr ' ' '\n' | sort -un | tr '\n' ' ')${UDP:+; UDP: $(echo $UDP)}"
  fi
  if [ -d /etc/fail2ban ]; then
    BACKEND=auto; [ -f /var/log/auth.log ] || BACKEND=systemd
    printf '[sshd]\nenabled = true\nport = %s\nbackend = %s\nmaxretry = 5\nfindtime = 10m\nbantime = 1h\n' "$(echo $SSHP | tr ' ' ',')" "$BACKEND" > /etc/fail2ban/jail.d/tender-radar.local
    systemctl enable fail2ban >/dev/null 2>&1; systemctl restart fail2ban >/dev/null 2>&1 && echo "   fail2ban: 5 неверных входов по SSH за 10 мин — блок на 1 час"
  fi
  mkdir -p /etc/apt/apt.conf.d; printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' > /etc/apt/apt.conf.d/20auto-upgrades || true
  touch "$BASE/.hardened-v1"
fi

[ "$CHANGED" = 1 ] && systemctl daemon-reload
systemctl enable --now tender-radar.timer tender-radar-poll.timer tender-radar-update.timer tender-radar-kontur.timer tender-radar-daily.timer >/dev/null 2>&1
systemctl enable tender-radar-tg.service >/dev/null 2>&1
systemctl restart tender-radar-tg.service   # бот команд — сразу на новом коде
RESUME=0
chown -R radar:radar "$BASE/repo" 2>/dev/null || true
