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
# плюс по шаблону (имя со случайной частью — временные файлы атомарной записи): .anubis-cookies.*.tmp, .eis-cursor.*.tmp — см. move_to_var
# файлы root в $BASE: только обычные файлы root (подмену — удаляем; update.sh/apply.sh пересоздадут)
ROOT_FILES="released applied rejected req.hash .hardened-v1 update.lock code.new"
# службы, в которых работает код робота (на время переноса — ни одна не должна выполняться)
RUN_UNITS="tender-radar.service tender-radar-poll.service tender-radar-kontur.service tender-radar-daily.service"   # прогоны (oneshot)
RADAR_UNITS="$RUN_UNITS tender-radar-tg.service"
RADAR_TIMERS_CORE="tender-radar.timer tender-radar-poll.timer"
# таймеры сверки с Контуром и суточной выгрузки: их юниты пишутся позже в apply.sh — если его ещё нет, systemctl enable всего списка
# откажет, поэтому apply.sh тогда включает хотя бы RADAR_TIMERS_CORE
RADAR_TIMERS="$RADAR_TIMERS_CORE tender-radar-kontur.timer tender-radar-daily.timer"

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
  # метку и отметки перепроверки мог оставить робот (папка была его) — содержимое ещё не проверено (reverify_base)
  rm -rf "$B/$VERIFIED_MARK" "$B/$REVERIFY_TRY" "$B/$REVERIFY_REL"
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
  rm -f "$B"/.anubis-cookies.*.tmp "$B"/.eis-cursor.*.tmp
  [ -n "$moved" ] && echo "   рабочие файлы робота перенесены в $V:$moved"
  return 0
}

# --- перепроверка содержимого при переводе $BASE под root (один раз, задача #29).
# Пока $BASE принадлежал radar, робот мог подменить src (настройки и хуки git, объекты), releases и venv: их владелец
# root, но папку-родителя робот переименовывал. После перевода под root (secure_base) всё это перепроверяется:
# подозрительный src клонируется заново с GitHub, выпуск пересобирается из src по подписи, venv создаётся с нуля.
# Сделано — метка $BASE/.verified-v1 (только root; secure_base удаляет метку, оставленную роботом).
# Служебные отметки перепроверки (только root): .reverify-try — время последней попытки (не чаще раза в час),
# .reverify-release — коммит выпуска, уже пересобранного и проверенного (повторная попытка его не пересобирает).
VERIFIED_MARK=.verified-v1
REVERIFY_TRY=.reverify-try
REVERIFY_REL=.reverify-release
REVERIFY_EVERY=3600
# белый список ключей настроек клона src: только то, что пишут git clone и update.sh (remote set-url).
# Любой другой ключ (хуки, fsmonitor, фильтры, include, url.*.insteadOf, gpg.* …) — подозрение. Без учёта регистра
GIT_OK_KEYS='core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode)|remote\.origin\.(url|fetch)|branch\..+\.(remote|merge)|gc\.auto'

# git от root по клону src: хуки и fsmonitor выключены поверх любых настроек репозитория, подмена объектов через
# refs/replace не действует — git читает настоящие объекты (клон с refs/replace, info/grafts, shallow отклоняет src_suspicious)
git_root() { git --no-replace-objects -c safe.directory='*' -c core.fsmonitor=false -c core.hooksPath=/dev/null "$@"; }

src_suspicious() {  # $1=папка клона. Код 0 и причина — если клону нельзя доверять. Сам git в клоне не запускает,
  # пока не проверены настройки (git config --file читает файл, ничего не выполняя)
  local S="$1" G="$1/.git" k keys bad
  { [ -L "$S" ] || [ ! -d "$G" ] || [ -L "$G" ]; } && { echo "нет папки .git"; return 0; }
  { [ ! -f "$G/config" ] || [ -L "$G/config" ]; } && { echo "нет файла настроек"; return 0; }
  for k in commondir config.worktree objects/info/alternates objects/info/http-alternates; do
    if [ -e "$G/$k" ] || [ -L "$G/$k" ]; then echo ".git/$k"; return 0; fi
  done
  [ -n "$(find "$G" -type l -print -quit 2>/dev/null)" ] && { echo "ссылки внутри .git"; return 0; }
  if [ -e "$G/hooks" ] || [ -L "$G/hooks" ]; then
    k=$(find "$G/hooks" -mindepth 1 ! -name '*.sample' -printf '%P ' 2>/dev/null | cut -c1-200 || true)
    [ -n "$k" ] && { echo "хуки: $k"; return 0; }
  fi
  # подмена объектов и истории в обход проверки подписи (refs/replace, info/grafts, shallow) и атрибуты для git archive
  for k in info/grafts shallow info/attributes; do
    if [ -e "$G/$k" ] || [ -L "$G/$k" ]; then echo ".git/$k"; return 0; fi
  done
  [ -n "$(find "$G/refs/replace" -mindepth 1 -print -quit 2>/dev/null)" ] && { echo "refs/replace"; return 0; }
  if [ -f "$G/packed-refs" ] && grep -q 'refs/replace' "$G/packed-refs"; then echo "refs/replace в packed-refs"; return 0; fi
  # перевод строки в имени подраздела дробит имя на строки — каждая обязана быть из белого списка
  keys=$(git config --no-includes --file "$G/config" --name-only --list 2>/dev/null) || { echo "файл настроек не читается"; return 0; }
  bad=$(printf '%s\n' "$keys" | grep -viE "^($GIT_OK_KEYS)$" | grep -v '^$' | head -5 | tr '\n' ' ' || true)
  [ -n "$bad" ] && { echo "настройки: $bad"; return 0; }
  # объекты: git при чтении хеш не сверяет, подменённый объект прошёл бы проверку подписи
  git_root -C "$S" fsck --full --no-dangling --no-progress >/dev/null 2>&1 || { echo "git fsck: объекты повреждены"; return 0; }
  return 1
}

src_reclone() {  # $1=папка клона $2=адрес GitHub: новый клон рядом, затем замена. Не вышло — прежний клон в карантин
  local S="$1" n="$1.new"
  rm -rf "$n" "$S.bad"
  if git_root clone -q "$2" "$n" >/dev/null 2>&1 && [ -d "$n/.git" ]; then
    chown -R root:root "$n"; chmod -R go-w "$n"
    if [ -e "$S" ] || [ -L "$S" ]; then mv -T "$S" "$S.bad"; fi
    mv -T "$n" "$S"; rm -rf "$S.bad"
    return 0
  fi
  rm -rf "$n"
  # git от root этот клон больше не трогает (update.sh без src вызовет apply.sh, тот склонирует заново)
  if [ -e "$S" ] || [ -L "$S" ]; then mv -T "$S" "$S.bad"; chmod 700 "$S.bad" 2>/dev/null || true; fi
  return 1
}

last_signed() {  # $1=клон $2=allowed_signers $3=коммит: последний коммит в его истории с подписью доверенного ключа
  local c
  for c in $(git_root -C "$1" rev-list --max-count=400 "$3" 2>/dev/null); do
    if git_root -C "$1" -c gpg.format=ssh -c gpg.ssh.program=ssh-keygen -c gpg.ssh.allowedSignersFile="$2" \
         verify-commit "$c" >/dev/null 2>&1; then echo "$c"; return 0; fi
  done
  return 1
}

release_verified() {  # $1=клон $2=allowed_signers $3=коммит: подтверждён так же, как в update.sh — папка bot/ совпадает
  # с последним подписанным коммитом в его истории
  local sg t
  t=$(git_root -C "$1" rev-parse -q --verify "$3:bot" 2>/dev/null) || return 1
  sg=$(last_signed "$1" "$2" "$3") || return 1
  [ "$(git_root -C "$1" rev-parse "$sg:bot")" = "$t" ]
}

extract_release() {  # $1=клон $2=коммит $3=пустая папка: папка bot/ коммита (root, только чтение)
  chmod 755 "$3"
  # архив дерева bot/, а не коммита: корневой .gitattributes (вне подписанного дерева bot/) не влияет (export-ignore,
  # export-subst)
  git_root -C "$1" archive --prefix=bot/ "$2:bot" | tar -x -C "$3" || return 1
  [ -d "$3/bot" ] || return 1
  chown -R root:root "$3"; chmod -R go-w "$3"
}

rebuild_release() {  # $1=BASE $2=клон $3=коммит: releases/<коммит> заново из клона, прочие выпуски удалить.
  # Указатель code всё время ведёт на полную копию: сначала на временную, потом на пересобранную. Временные папки —
  # каждый раз с новым именем: после частичного сбоя code может указывать на прежнюю временную, её не трогаем
  local B="$1" d="$1/releases/$3" a b o x
  mkdir -p "$B/releases"
  a=$(mktemp -d "$B/releases/.v-$3.XXXXXX") || return 1
  extract_release "$2" "$3" "$a" || { rm -rf "$a"; return 1; }
  ln -sfn "$a" "$B/code.new" && mv -T "$B/code.new" "$B/code"
  b=$(mktemp -d "$B/releases/.n-$3.XXXXXX") || return 1
  extract_release "$2" "$3" "$b" || { rm -rf "$b"; return 1; }
  if [ -e "$d" ] || [ -L "$d" ]; then
    o=$(mktemp -u "$B/releases/.o-$3.XXXXXX"); mv -T "$d" "$o"
  fi
  mv -T "$b" "$d"
  ln -sfn "$d" "$B/code.new" && mv -T "$B/code.new" "$B/code"
  echo "$3" > "$B/released"
  for x in "$B"/releases/* "$B"/releases/.[!.]*; do
    { [ -e "$x" ] || [ -L "$x" ]; } && [ "$x" != "$d" ] && rm -rf "$x"
  done
  return 0
}

rebuild_venv() {  # $1=BASE $2=requirements.txt: окружение Python с нуля в venv.new, затем на место.
  # Код 2 — к моменту замены запущен код робота (прежнее окружение остаётся)
  local B="$1" n="$1/venv.new"
  rm -rf "$n"
  python3 -m venv "$n" || { rm -rf "$n"; return 1; }
  { "$n/bin/python" -m pip install -q --upgrade pip && "$n/bin/python" -m pip install -q -r "$2"; } || { rm -rf "$n"; return 1; }
  # пути venv.new внутри окружения (первая строка скриптов bin/, activate, pyvenv.cfg) → venv
  { grep -rlIZ -F "$n" "$n/bin" "$n/pyvenv.cfg" 2>/dev/null || true; } | xargs -0 -r sed -i "s|${n//./\\.}|$B/venv|g"
  chown -R root:root "$n"; chmod -R go-w "$n"
  if radar_busy >/dev/null; then rm -rf "$n"; return 2; fi
  # папку на непустую mv -T не ставит: старую — в сторону, новую — на место (между ними доли миллисекунды)
  rm -rf "$B/venv.old"
  if [ -e "$B/venv" ] || [ -L "$B/venv" ]; then mv -T "$B/venv" "$B/venv.old"; fi
  mv -T "$n" "$B/venv"
  rm -rf "$B/venv.old"
  # зависимости поставлены по этому requirements.txt: apply.sh не повторяет pip (та же формула, что в apply.sh)
  sha256sum "$2" | cut -c1-16 > "$B/req.hash"
}

reverify_due() {  # $1=BASE: пора ли пробовать перепроверку (последняя попытка — больше часа назад или её не было)
  local t; t=$(cat "$1/$REVERIFY_TRY" 2>/dev/null || true)
  [[ "$t" =~ ^[0-9]+$ ]] || return 0
  [ $(( $(date +%s) - t )) -ge "$REVERIFY_EVERY" ] || [ "$t" -gt "$(date +%s)" ]
}

wait_idle() {  # $1=службы $2=секунд: дождаться конца прогона. 0 — прогона нет; 1 — идёт дольше (имя службы)
  local n=$(( ($2 + 9) / 10 )) u
  while u=$(radar_busy "$1"); do
    [ "$n" -gt 0 ] || { echo "$u"; return 1; }
    n=$((n - 1)); sleep 10
  done
  return 0
}

reverify_base() {  # $1=BASE $2=адрес GitHub $3=allowed_signers. Вызывать, когда $BASE уже root (base_secured),
  # таймеры прогонов и бот остановлены. Код: 0 — сделано, 1 — сбой, 2 — отложено (запущен код робота)
  local B="$1" S="$1/src" why cur t u
  if why=$(src_suspicious "$S"); then
    echo "   клон $S подозрителен ($why) — клонирую заново с GitHub"
    src_reclone "$S" "$2" || { echo "   GitHub недоступен: прежний клон убран в $S.bad, повторю при следующей проверке"; return 1; }
  fi
  cur=$(cat "$B/released" 2>/dev/null || true)
  if [[ "$cur" =~ ^[0-9a-f]{40}$ ]] && release_verified "$S" "$3" "$cur"; then
    t=$cur
  else
    t=$(last_signed "$S" "$3" HEAD) || { echo "   нет коммита с подписью доверенного ключа"; return 1; }
    echo "   выпуск ${cur:0:7} не подтверждён подписью — выпускаю ${t:0:7}"
  fi
  if [ "$(cat "$B/$REVERIFY_REL" 2>/dev/null || true)" = "$t" ] && [ "$(readlink "$B/code")" = "$B/releases/$t" ] \
     && [ -d "$B/releases/$t/bot" ]; then
    echo "   выпуск ${t:0:7} уже пересобран и проверен"
  else
    if u=$(radar_busy); then echo "   идёт $u — выпуск не меняю"; return 2; fi
    rebuild_release "$B" "$S" "$t" || { echo "   не удалось пересобрать выпуск ${t:0:7}"; return 1; }
    echo "$t" > "$B/$REVERIFY_REL"
  fi
  if u=$(radar_busy); then echo "   идёт $u — окружение Python не меняю"; return 2; fi
  u=0; rebuild_venv "$B" "$B/releases/$t/bot/requirements.txt" || u=$?
  [ "$u" = 2 ] && { echo "   запущен код робота — окружение Python не меняю"; return 2; }
  [ "$u" = 0 ] || { echo "   не удалось создать окружение Python"; return 1; }
  : > "$B/$VERIFIED_MARK"
  rm -f "$B/$REVERIFY_TRY" "$B/$REVERIFY_REL"
  echo "   перепроверено: клон src, выпуск ${t:0:7} (подпись), окружение Python создано заново"
}
