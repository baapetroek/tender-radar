#!/usr/bin/env bash
# Тендерный радар: автообновление (служба tender-radar-update, раз в 5 минут, от root).
# Забирает новую версию с GitHub; во время прогона робота ничего не трогает; затем применяет системные настройки.
set -uo pipefail
BASE=/opt/tender-radar
R="$BASE/repo"
exec 9>"$BASE/update.lock"; flock -n 9 || exit 0
g() { sudo -u radar git -C "$R" "$@"; }
g fetch -q origin main 2>/dev/null || { echo "GitHub недоступен — попробую позже"; exit 0; }
HEAD=$(g rev-parse HEAD); NEW=$(g rev-parse origin/main)
[ "$HEAD" = "$NEW" ] && [ "$(cat "$BASE/applied" 2>/dev/null || true)" = "$NEW" ] && exit 0
exec 8>>"$BASE/run.lock"
if ! flock -n 8; then echo "Идёт прогон робота — обновлю после него"; exit 0; fi
g reset -q --hard origin/main
flock -u 8
echo "Версия ${NEW:0:7}: $(g log -1 --format=%s | cut -c1-120)"
if bash "$R/bot/system/apply.sh"; then echo "$NEW" > "$BASE/applied"; echo "Применено"; else echo "Ошибка применения — повторю через 5 минут"; fi
