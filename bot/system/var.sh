# Тендерный радар: права на папку установки (подключается из apply.sh; функции, без побочных действий при подключении).
#
# $BASE (/opt/tender-radar) — root:root 755: код (code → releases/<коммит>), src, venv и служебные файлы
# update.sh/apply.sh (released, applied, rejected, req.hash, .hardened-v1, update.lock) использует root, поэтому
# пользователь radar (службы робота) не должен их переименовывать или подменять.
# Робот пишет только в $BASE/var (radar:radar 700) и в рабочую копию $BASE/repo (radar).

# рабочие файлы робота, которые раньше лежали прямо в $BASE (переносятся в var с сохранением владельца и прав)
VAR_FILES="deep-cache.json geocache.json anubis-cookies.json server-key.pem server-pub.published ca-bundle.pem tg-offset.json relay-seen.json last-run.log"
VAR_DIRS="probe"
# блокировки и недописанные временные файлы — не переносим (робот создаст заново в var)
VAR_JUNK="run.lock tg.lock site.lock geocache.json.tmp"
# файлы root в $BASE: только обычные файлы root (подмену — удаляем; update.sh/apply.sh пересоздадут)
ROOT_FILES="released applied rejected req.hash .hardened-v1 update.lock code.new"
# службы, в которых работает код робота (на время переноса — ни одна не должна выполняться)
RUN_UNITS="tender-radar.service tender-radar-poll.service"   # прогоны (oneshot)
RADAR_UNITS="$RUN_UNITS tender-radar-tg.service"
RADAR_TIMERS="tender-radar.timer tender-radar-poll.timer"

owner_uid() { stat -c %u "$1"; }
owner_name() { stat -c %U "$1"; }

base_secured() {  # $1=BASE [$2=пользователь]: папка принадлежит root, рабочая папка var — настоящая папка этого пользователя
  [ "$(owner_uid "$1")" = 0 ] && [ -d "$1/var" ] && [ ! -L "$1/var" ] && [ "$(owner_name "$1/var")" = "${2:-radar}" ]
}

radar_busy() {  # [$1=службы] идёт ли код робота (oneshot-служба во время прогона — в состоянии activating)
  local u st
  for u in ${1:-$RADAR_UNITS}; do
    st=$(systemctl show -p ActiveState --value "$u" 2>/dev/null || true)
    case "$st" in active|activating|deactivating|reloading) echo "$u"; return 0 ;; esac
  done
  return 1
}

make_var() {  # $1=BASE $2=пользователь: папка рабочих файлов робота. Только когда $BASE уже принадлежит root
  local V="$1/var"
  [ "$(owner_uid "$1")" = 0 ] || { echo "make_var: $1 не принадлежит root"; return 1; }
  if [ -L "$V" ] || { [ -e "$V" ] && [ ! -d "$V" ]; }; then rm -f "$V"; fi
  mkdir -p "$V"
  chown -h "$2:$2" "$V"; chmod 700 "$V"
}

secure_base() {  # $1=BASE: папка установки и всё, что использует root, — root:root, без записи для других
  local B="$1" n p
  chown root:root "$B"; chmod 755 "$B"
  for n in $ROOT_FILES; do
    p="$B/$n"
    if [ -L "$p" ] || { [ -e "$p" ] && [ ! -f "$p" ]; }; then
      rm -rf "$p"; echo "   удалён подменённый служебный файл $n"
    elif [ -f "$p" ]; then
      chown root:root "$p"; chmod go-w "$p"
    fi
  done
  for n in releases src venv code.old; do
    p="$B/$n"
    if [ -L "$p" ]; then
      rm -f "$p"; echo "   удалена ссылка вместо папки $n"
      [ "$n" = venv ] && rm -f "$B/req.hash"   # apply.sh создаст окружение Python заново
      continue
    fi
    [ -d "$p" ] || continue
    chown -R root:root "$p"; chmod -R go-w "$p"   # -R без -L: по ссылкам внутри не ходит
  done
  # указатель кода — только на выпуск в releases (иначе apply.sh выпустит последнюю подписанную версию заново)
  if [ -L "$B/code" ] && { ! readlink "$B/code" | grep -qxE "$B/releases/[0-9a-f]{40}" || [ ! -d "$B/code/bot" ]; }; then
    rm -f "$B/code"; echo "   указатель code вёл не в выпуск releases — будет выпущен заново"
  fi
}

move_to_var() {  # $1=BASE $2=пользователь: перенести прежние рабочие файлы в var (повторный вызов ничего не меняет).
  # Вызывать, когда $BASE уже root (не подменить по пути)
  local B="$1" U="$2" V="$1/var" n p moved=""
  for n in $VAR_FILES $VAR_DIRS; do
    p="$B/$n"
    if [ -L "$p" ]; then rm -f "$p"; continue; fi   # ссылка вместо файла робота — не наша, не переносим
    [ -e "$p" ] || continue
    if [ -e "$V/$n" ] || [ -L "$V/$n" ]; then
      # в var уже есть: его записал новый код робота, прочитав прежний файл (запасное чтение), — он новее
      if [ "$n" = server-key.pem ]; then   # ключ на всякий случай сохраняем (только root)
        mv -T -f "$p" "$B/server-key.pem.pre-var"; chown root:root "$B/server-key.pem.pre-var"; chmod 600 "$B/server-key.pem.pre-var"
      else
        rm -rf "$p"
      fi
    elif mv -T "$p" "$V/$n"; then   # -T: не «внутрь», если в var что-то подменили; rename сохраняет права
      # владелец — робот (файл мог создать root, например установщик): -h — ссылки не разыменовываем
      if [ -L "$V/$n" ]; then :; elif [ -d "$V/$n" ]; then chown -hR "$U:$U" "$V/$n"; else chown -h "$U:$U" "$V/$n"; fi
      moved="$moved $n"
    else
      echo "   не перенесён $n (остался в $B, робот прочитает его оттуда)"
    fi
  done
  for n in $VAR_JUNK; do rm -f "$B/$n"; done
  rm -f "$B"/.anubis-cookies.*.tmp
  [ -n "$moved" ] && echo "   рабочие файлы робота перенесены в $V:$moved"
  return 0
}
