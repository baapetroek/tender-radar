#!/usr/bin/env bash
# Установка робота «Тендерный радар» на Ubuntu/Debian.
# Репозиторий приватный, поэтому скрипт скачивается с токеном GitHub (право чтения/записи репозитория):
#   read -rs T; curl -fsSL -H "Authorization: Bearer $T" -H "Accept: application/vnd.github.raw+json" https://api.github.com/repos/baapetroek/tender-radar/contents/bot/install.sh | sudo GITHUB_TOKEN="$T" bash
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
# новая установка: $BASE сразу root:root 755 (код, окружение Python, служебные файлы автообновления — только root);
# робот пишет в $BASE/var и $BASE/repo. Прежнюю установку (папка принадлежит radar) переводит apply.sh — с переносом файлов.
# Новая установка не перепроверяется (метка .verified-v1, задача #29): src, releases и venv создаёт root с нуля.
[ -n "$(ls -A "$BASE")" ] || { chown root:root "$BASE"; chmod 755 "$BASE"; : > "$BASE/.verified-v1"; }
[ "$(stat -c %u "$BASE")" = 0 ] && [ ! -L "$BASE/var" ] && install -d -o radar -g radar -m 700 "$BASE/var"
# токен для приватного репозитория: из окружения, иначе из /etc/tender-radar.env, иначе спросить
TOK="${GITHUB_TOKEN:-}"
[ -z "$TOK" ] && [ -s "$ENVF" ] && TOK=$(grep '^GITHUB_TOKEN=' "$ENVF" | head -1 | cut -d= -f2-)
if [ -z "$TOK" ]; then
  echo "Вставьте токен GitHub с правом записи в $REPO_SLUG (символы не отображаются):"
  read -rs TOK </dev/tty; echo
fi
GH_AUTH="Authorization: Basic $(printf 'x-access-token:%s' "$TOK" | base64 -w0)"
gh_git() {  # $1=root|radar, далее аргументы git: токен через окружение (не виден в списке процессов)
  local who="$1"; shift
  if [ "$who" = radar ]; then
    GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraheader GIT_CONFIG_VALUE_0="$GH_AUTH" \
      sudo --preserve-env=GIT_CONFIG_COUNT,GIT_CONFIG_KEY_0,GIT_CONFIG_VALUE_0 -u radar git "$@"
  else
    GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraheader GIT_CONFIG_VALUE_0="$GH_AUTH" git "$@"
  fi
}
# $BASE/repo — папка робота (данные, подписью не проверена): git в ней — только от radar, иначе её настройки и хуки
# выполнились бы от root
if [ -d "$BASE/repo/.git" ]; then
  gh_git radar -C "$BASE/repo" fetch -q origin main && gh_git radar -C "$BASE/repo" reset -q --hard origin/main
else
  gh_git root clone -q "https://github.com/$REPO_SLUG.git" "$BASE/repo"
  chown -R radar:radar "$BASE/repo"   # только данные; код, venv и остальное — root (apply.sh)
fi
# Код для apply.sh (выполняется от root) — только из папок root, не из repo (задача #29):
#  - установка уже есть: проверенный подписью выпуск $BASE/code → releases/<коммит>;
#  - старая схема (code — клон git root, src ещё нет): он же, apply.sh перенесёт его в src;
#  - первая установка: клон src, который root делает сам с GitHub (apply.sh выпустит из него подписанную версию).
S="$BASE/src"; C="$BASE/code"
if [ -L "$C" ] && [ -f "$C/bot/system/apply.sh" ]; then
  AP="$C"
elif [ -d "$C/.git" ] && [ ! -L "$C" ] && [ ! -e "$S" ] && [ ! -L "$S" ]; then
  AP="$C"
else
  if [ ! -d "$S/.git" ] || [ -L "$S" ]; then
    rm -rf "$S"; gh_git root clone -q "https://github.com/$REPO_SLUG.git" "$S"
  fi
  chown -R root:root "$S"; chmod -R go-w "$S"
  AP="$S"
fi
# окружение Python (нужно для настройки Telegram ниже) — только если его нет, по requirements.txt из кода root;
# дальше его ведёт apply.sh
if [ ! -x "$BASE/venv/bin/python" ]; then
  python3 -m venv "$BASE/venv"
  "$BASE/venv/bin/python" -m pip install -q --upgrade pip
  "$BASE/venv/bin/python" -m pip install -q -r "$AP/bot/requirements.txt"
fi

if [ ! -s "$ENVF" ] || [ "${RESET_SECRETS:-0}" = 1 ]; then
  echo
  echo "Введите пароль сайта радара (символы не отображаются):"
  read -rs RP </dev/tty; echo
  GT="$TOK"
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
    # от radar, не от root: код из $BASE/repo робот может менять, а файлы он пишет в свою папку var
    radar_py() { ( set -a; . "$ENVF"; set +a; cd "$BASE"; TG_REPO="$TGR" PYTHONDONTWRITEBYTECODE=1 sudo -E -u radar "$BASE/venv/bin/python" "$BASE/repo/bot/radar_bot.py" "$@" ); }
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
            echo "Сообщение не получено. Повторите позже: read -rs T; curl -fsSL -H \"Authorization: Bearer \$T\" -H \"Accept: application/vnd.github.raw+json\" https://api.github.com/repos/$REPO_SLUG/contents/bot/install.sh | sudo GITHUB_TOKEN=\"\$T\" TG_SETUP=1 bash"
          fi ;;
      *) echo "   ${CHK#ERR:}"
         echo "Telegram не настроен. Исправьте и повторите: read -rs T; curl -fsSL -H \"Authorization: Bearer \$T\" -H \"Accept: application/vnd.github.raw+json\" https://api.github.com/repos/$REPO_SLUG/contents/bot/install.sh | sudo GITHUB_TOKEN=\"\$T\" TG_SETUP=1 bash" ;;
    esac
  else
    echo "Хорошо, Telegram пропущен. Когда всё будет готово: read -rs T; curl -fsSL -H \"Authorization: Bearer \$T\" -H \"Accept: application/vnd.github.raw+json\" https://api.github.com/repos/$REPO_SLUG/contents/bot/install.sh | sudo GITHUB_TOKEN=\"\$T\" TG_SETUP=1 bash"
  fi
fi

if [ "${VAULT_SETUP:-0}" = 1 ]; then
  echo
  echo "Логины площадок: введите мастер-пароль хранилища (тот, что задавали на сайте в «Логины площадок»)."
  OKV=""
  for TRY in 1 2 3; do
    read -rsp "Мастер-пароль (символы не отображаются): " VP </dev/tty; echo
    CHK=$( set -a; . "$ENVF"; set +a; cd "$BASE"; VAULT_PASSWORD="$VP" RADAR_DIR="$BASE/repo" PYTHONDONTWRITEBYTECODE=1 sudo -E -u radar "$BASE/venv/bin/python" "$BASE/repo/bot/radar_bot.py" --vault-check || true)
    case "$CHK" in
      OK:*) echo "   Хранилище открыто: ${CHK#OK:}"
            grep -v '^VAULT_PASSWORD=' "$ENVF" > "$ENVF.tmp"; printf 'VAULT_PASSWORD=%s\n' "$VP" >> "$ENVF.tmp"; mv "$ENVF.tmp" "$ENVF"; chmod 600 "$ENVF"; OKV=1; break ;;
      *) echo "   ${CHK#ERR:}" ;;
    esac
  done
  unset VP
  [ -z "$OKV" ] && echo "Мастер-пароль не сохранён. Повторите: read -rs T; curl -fsSL -H \"Authorization: Bearer \$T\" -H \"Accept: application/vnd.github.raw+json\" https://api.github.com/repos/$REPO_SLUG/contents/bot/install.sh | sudo GITHUB_TOKEN=\"\$T\" VAULT_SETUP=1 bash"
fi

# та же блокировка, что у автообновления: apply.sh не идёт одновременно из update.sh (только когда $BASE уже root)
if [ "$(stat -c %u "$BASE")" = 0 ]; then
  L="$BASE/update.lock"
  if [ -L "$L" ] || { [ -e "$L" ] && [ ! -f "$L" ]; }; then rm -rf "$L"; fi
  exec 9>>"$L"; flock -w 900 9 || echo "   автообновление занято дольше 15 минут — продолжаю"
fi
bash "$AP/bot/system/apply.sh"
exec 9>&-
# применённая версия = выпущенная (в releases/<коммит> нет .git, поэтому не rev-parse в code)
REL=$(cat "$BASE/released" 2>/dev/null || git -c safe.directory="*" -C "$BASE/src" rev-parse HEAD)
echo "$REL" > "$BASE/applied"

echo
echo "== Проверка доступа к площадкам с этого сервера =="
( cd "$BASE"; sudo -u radar RADAR_DIR="$BASE/repo" PYTHONDONTWRITEBYTECODE=1 "$BASE/venv/bin/python" "$BASE/repo/bot/radar_bot.py" --probe ) || true
echo
echo "Готово. Робот обновляет закупки каждые 2 часа круглосуточно (01:01, 03:01 … 23:01 МСК); ночью (22–08 МСК) сообщения в Telegram без звука."
echo "Кнопка «Обновить» на сайте запускает робота в любое время (проверка раз в 2 минуты)."
echo "Обновления ставятся сами: раз в 5 минут сервер забирает новую версию с GitHub (журнал: journalctl -u tender-radar-update)."
echo "Запустить сейчас:   sudo systemctl start tender-radar"
echo "Смотреть журнал:    journalctl -u tender-radar -n 50 --no-pager"
echo "Настроить Telegram заново: read -rs T; curl -fsSL -H \"Authorization: Bearer \$T\" -H \"Accept: application/vnd.github.raw+json\" https://api.github.com/repos/$REPO_SLUG/contents/bot/install.sh | sudo GITHUB_TOKEN=\"\$T\" TG_SETUP=1 bash"
echo "Сменить пароль/токен: read -rs T; curl -fsSL -H \"Authorization: Bearer \$T\" -H \"Accept: application/vnd.github.raw+json\" https://api.github.com/repos/$REPO_SLUG/contents/bot/install.sh | sudo GITHUB_TOKEN=\"\$T\" RESET_SECRETS=1 bash"
