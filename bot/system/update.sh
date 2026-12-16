#!/usr/bin/env bash
# Тендерный радар: автообновление (служба tender-radar-update, раз в 5 минут, от root).
#  - $BASE/repo — данные: робот сам их обновляет и отправляет (подпись не нужна).
#  - $BASE/code — код, который реально запускается. Меняется только здесь и только если папка bot/
#    новой версии совпадает с версией, подписанной доверенным ключом (/etc/tender-radar/allowed_signers).
#    Неподписанное изменение кода (например, при утечке токена GitHub) не применяется — в Telegram уходит тревога.
#  Во время прогона робота ничего не трогает; после переключения кода применяет системные настройки.
set -uo pipefail
BASE=/opt/tender-radar
R="$BASE/repo"; C="$BASE/code"
SIGNERS=/etc/tender-radar/allowed_signers
exec 9>"$BASE/update.lock"; flock -n 9 || exit 0
[ -d "$C/.git" ] && [ -s "$SIGNERS" ] || { echo "Нет папки кода или ключа подписи — запустите установщик"; exit 1; }
SLUG=$(sed -n 's/^RADAR_REPO=//p' /etc/tender-radar.env 2>/dev/null | head -1); SLUG=${SLUG:-baapetroek/tender-radar}
gc() { git -c safe.directory='*' -C "$C" "$@"; }
gv() { gc -c gpg.format=ssh -c gpg.ssh.program=ssh-keygen -c gpg.ssh.allowedSignersFile="$SIGNERS" verify-commit "$1" >/dev/null 2>&1; }
alert() {  # одна тревога на каждую отклонённую версию
  [ "$(cat "$BASE/rejected" 2>/dev/null)" = "$NEW" ] && return
  echo "$NEW" > "$BASE/rejected"
  ( set -a; . /etc/tender-radar.env; set +a; cd "$BASE"; PYTHONDONTWRITEBYTECODE=1 sudo -E -u radar "$BASE/venv/bin/python" "$C/bot/radar_bot.py" --alert "$1" ) >/dev/null 2>&1 || true
}

# данные — как раньше (только когда робот не работает)
sudo -u radar git -C "$R" fetch -q origin main 2>/dev/null || { echo "GitHub недоступен — попробую позже"; exit 0; }

# код — напрямую с GitHub в папку root
gc remote set-url origin "https://github.com/$SLUG.git"
gc fetch -q --no-tags origin main 2>/dev/null || { echo "GitHub недоступен — попробую позже"; exit 0; }
CUR=$(gc rev-parse HEAD); NEW=$(gc rev-parse FETCH_HEAD)
if [ "$(gc rev-parse "$CUR:bot")" = "$(gc rev-parse "$NEW:bot")" ]; then   # код не менялся (робот публикует только данные)
  [ "$(cat "$BASE/applied" 2>/dev/null)" = "$CUR" ] && exit 0
  bash "$C/bot/system/apply.sh" && echo "$CUR" > "$BASE/applied" && echo "Применено (повтор)"; exit 0
fi

# ищем последнюю подписанную версию в истории новой
S=""
for c in $(gc rev-list --max-count=400 "$NEW"); do
  if gv "$c"; then S=$c; break; fi
done
if [ -z "$S" ] || [ "$(gc rev-parse "$S:bot")" != "$(gc rev-parse "$NEW:bot")" ]; then
  echo "ОТКЛОНЕНО: код версии ${NEW:0:7} не подписан доверенным ключом — оставляю ${CUR:0:7}"
  alert "Тендерный радар: на GitHub появилось изменение кода робота без подписи (${NEW:0:7}). Сервер его НЕ применил и работает на прежней версии. Если это не вы — смените токен GitHub."
  exit 0
fi
if ! gc merge-base --is-ancestor "$CUR" "$S"; then
  echo "ОТКЛОНЕНО: подписанная версия ${S:0:7} не новее текущей ${CUR:0:7} (откат) — оставляю как есть"
  alert "Тендерный радар: на GitHub код робота откатили на старую версию (${S:0:7}). Сервер откат не применил."
  exit 0
fi

exec 8>>"$BASE/run.lock"
if ! flock -n 8; then echo "Идёт прогон робота — обновлю после него"; exit 0; fi
gc checkout -q --force --detach "$NEW" && gc clean -qfdx
chown -R root:root "$C"; chmod -R go-w "$C"
sudo -u radar git -C "$R" reset -q --hard origin/main 2>/dev/null || true
flock -u 8
rm -f "$BASE/rejected"
echo "Версия ${NEW:0:7} (подпись ${S:0:7} проверена): $(gc log -1 --format=%s "$S" | cut -c1-120)"
if bash "$C/bot/system/apply.sh"; then echo "$NEW" > "$BASE/applied"; echo "Применено"; else echo "Ошибка применения — повторю через 5 минут"; fi
