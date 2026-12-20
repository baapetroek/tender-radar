#!/usr/bin/env bash
# Тендерный радар: автообновление (служба tender-radar-update, раз в 5 минут, от root).
#  - $BASE/repo — данные: робот сам их обновляет и отправляет (подпись не нужна).
#  - код запускается из $BASE/code → releases/<коммит>. Новая версия появляется только если папка bot/ совпадает
#    с коммитом, подписанным доверенным ключом (/etc/tender-radar/allowed_signers). Неподписанное изменение
#    или откат не применяются — в Telegram уходит тревога.
#  - Прогон робота не ждём: указатель code переключается мгновенно, идущий прогон дорабатывает на старой версии
#    (она остаётся в releases), следующий прогон и служба бота стартуют уже на новой.
set -uo pipefail
BASE=/opt/tender-radar
R="$BASE/repo"; C="$BASE/code"; S="$BASE/src"
SIGNERS=/etc/tender-radar/allowed_signers
. "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/var.sh"   # base_secured, src_suspicious (права на папку установки, #28, #29)
export GIT_NO_REPLACE_OBJECTS=1   # git от root не подменяет объекты по refs/replace (#29)
# $BASE принадлежит root (apply.sh, задача #28), поэтому подменить update.lock ссылкой робот не может. Подмену, оставшуюся
# со старой схемы (папка принадлежала radar), удаляем, а файл открываем без обрезки. Ту же блокировку берёт bot/rekey.py.
L="$BASE/update.lock"
if [ -L "$L" ] || { [ -e "$L" ] && { [ ! -f "$L" ] || [ "$(stat -c %u "$L")" != 0 ]; }; }; then rm -rf "$L"; fi
exec 9>>"$L"; flock -n 9 || exit 0
if [ -L "$C" ] && [ -s "$SIGNERS" ] && [ -f "$C/bot/system/apply.sh" ] && { [ ! -d "$S/.git" ] || ! base_secured "$BASE" || \
     { [ ! -f "$BASE/$VERIFIED_MARK" ] && src_suspicious "$S" >/dev/null; }; }; then
  # $BASE ещё не под root (src мог подменить робот) или клон src убран в карантин, или ещё не перепроверен и подозрителен
  # (задача #29): git от root его не трогает и новые версии не выпускаются — только apply.sh (перевод под root,
  # перепроверка, новый клон)
  bash "$C/bot/system/apply.sh"; exit $?
fi
[ -d "$S/.git" ] && [ -L "$C" ] && [ -s "$SIGNERS" ] || { echo "Нет папки кода или ключа подписи — запустите установщик"; exit 1; }
SLUG=$(sed -n 's/^RADAR_REPO=//p' /etc/tender-radar.env 2>/dev/null | head -1); SLUG=${SLUG:-baapetroek/tender-radar}
gc() { git_root -C "$S" "$@"; }   # без хуков, fsmonitor и refs/replace (var.sh)
gv() { gc -c gpg.format=ssh -c gpg.ssh.program=ssh-keygen -c gpg.ssh.allowedSignersFile="$SIGNERS" verify-commit "$1" >/dev/null 2>&1; }
alert() {  # одна тревога на каждую отклонённую версию
  [ "$(cat "$BASE/rejected" 2>/dev/null)" = "$NEW" ] && return
  echo "$NEW" > "$BASE/rejected"
  ( set -a; . /etc/tender-radar.env; set +a; cd "$BASE"; PYTHONDONTWRITEBYTECODE=1 sudo -E -u radar "$BASE/venv/bin/python" "$C/bot/radar_bot.py" --alert "$1" ) >/dev/null 2>&1 || true
}

gc remote set-url origin "https://github.com/$SLUG.git"
gc fetch -q --no-tags origin main 2>/dev/null || { echo "GitHub недоступен — попробую позже"; exit 0; }
CUR=$(cat "$BASE/released" 2>/dev/null || gc rev-parse HEAD); NEW=$(gc rev-parse FETCH_HEAD)
if [ "$(gc rev-parse "$CUR:bot" 2>/dev/null)" = "$(gc rev-parse "$NEW:bot")" ]; then   # код не менялся (робот публикует только данные)
  # повторяем apply.sh, пока $BASE не принадлежит root с папкой var робота и не перепроверен: перенос и перепроверка
  # откладываются, если идёт прогон
  [ "$(cat "$BASE/applied" 2>/dev/null)" = "$CUR" ] && base_secured "$BASE" && [ -f "$BASE/$VERIFIED_MARK" ] && exit 0
  # «Применено (повтор)» — только если apply.sh что-то довёл (появилась метка перепроверки, $BASE стал root), иначе молча
  st() { base_secured "$BASE" && echo s; [ -f "$BASE/$VERIFIED_MARK" ] && echo m; true; }
  B0=$(st)
  if bash "$C/bot/system/apply.sh"; then
    echo "$CUR" > "$BASE/applied"
    [ "$(st)" != "$B0" ] && echo "Применено (повтор)"
  fi
  exit 0
fi

# последняя подписанная версия в истории новой
SG=""
for c in $(gc rev-list --max-count=400 "$NEW"); do
  if gv "$c"; then SG=$c; break; fi
done
if [ -z "$SG" ] || [ "$(gc rev-parse "$SG:bot")" != "$(gc rev-parse "$NEW:bot")" ]; then
  echo "ОТКЛОНЕНО: код версии ${NEW:0:7} не подписан доверенным ключом — оставляю ${CUR:0:7}"
  alert "Тендерный радар: на GitHub появилось изменение кода робота без подписи (${NEW:0:7}). Сервер его НЕ применил и работает на прежней версии. Если это не вы — смените токен GitHub."
  exit 0
fi
if ! gc merge-base --is-ancestor "$CUR" "$SG"; then
  echo "ОТКЛОНЕНО: подписанная версия ${SG:0:7} не новее текущей ${CUR:0:7} (откат) — оставляю как есть"
  alert "Тендерный радар: на GitHub код робота откатили на старую версию (${SG:0:7}). Сервер откат не применил."
  exit 0
fi

# применяем: выпускаем версию (без ожидания прогона), перезапускаем службу бота, обновляем системные настройки
gc checkout -q --force --detach "$NEW"
rm -f "$BASE/rejected"
echo "Версия ${NEW:0:7} (подпись ${SG:0:7} проверена): $(gc log -1 --format=%s "$SG" | cut -c1-120)"
if bash "$C/bot/system/apply.sh"; then   # старая apply.sh: если указатель ещё на прежней версии — переключим ниже
  :
fi
if [ "$(cat "$BASE/released" 2>/dev/null)" != "$NEW" ]; then
  # выпуск версии (функция та же, что в apply.sh)
  d="$BASE/releases/$NEW"
  if [ ! -d "$d/bot" ]; then
    rm -rf "$d.tmp"; mkdir -p "$d.tmp"
    gc archive --prefix=bot/ "$NEW:bot" | tar -x -C "$d.tmp"; chown -R root:root "$d.tmp"; chmod -R go-w "$d.tmp"
    rm -rf "$d"; mv "$d.tmp" "$d"
  fi
  ln -sfn "$d" "$BASE/code.new" && mv -T "$BASE/code.new" "$C"; echo "$NEW" > "$BASE/released"
  ls -1dt "$BASE"/releases/*/ 2>/dev/null | tail -n +4 | xargs -r rm -rf
  bash "$C/bot/system/apply.sh" || true   # настройки уже новой версии
fi
systemctl restart tender-radar-tg 2>/dev/null || true
echo "$NEW" > "$BASE/applied"; echo "Применено"
