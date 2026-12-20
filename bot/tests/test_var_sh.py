"""Права на папку установки и перенос рабочих файлов робота в var (#28): функции bot/system/var.sh на временной папке.
chown/systemctl/владелец папки подменены (тест идёт не от root): проверяем порядок, перенос без потерь, повторный запуск,
отказ от переноса по подменённым ссылкам. Плюс bash -n для всех скриптов."""
import os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SYS = os.path.join(HERE, '..', 'system')
VAR_SH = os.path.join(SYS, 'var.sh')

for f in [os.path.join(SYS, n) for n in os.listdir(SYS) if n.endswith('.sh')] + [os.path.join(HERE, '..', 'install.sh')]:
    r = subprocess.run(['bash', '-n', f], capture_output=True, text=True)
    assert r.returncode == 0, (f, r.stderr)

# подмены: chown пишет в журнал и запоминает «root» для папки; владелец — 0 только после chown root:root
PRE = r'''
set -euo pipefail
. "%s"
LOG="$T/log"; : > "$LOG"
chown() { echo "chown $*" >> "$LOG"; local a; for a in "$@"; do [ "$a" = root:root ] && touch "$T/rootmark"; done
  [ "$*" = "-h radar:radar $B/var" ] && touch "$T/varmark"; return 0; }
owner_uid() { if [ "$1" = "$B" ] && [ -e "$T/rootmark" ]; then echo 0; else echo 1000; fi; }
owner_name() { if [ "$1" = "$B/var" ] && [ -e "$T/varmark" ]; then echo radar; else echo nobody; fi; }
systemctl() { echo "${STATE:-inactive}"; }
''' % VAR_SH


def sh(script, **env):
    t = tempfile.mkdtemp()
    b = os.path.join(t, 'base')
    os.mkdir(b)
    r = subprocess.run(['bash', '-c', 'T="$1"; B="$2"; ' + PRE + script, 'x', t, b], capture_output=True, text=True,
                       env={**os.environ, **env})
    return r, t, b


# 1) перенос: файлы робота (кэш Клода, геокодера, ключ сервера 600, cookie, журнал, probe/) → var, ничего не потеряно
r, t, b = sh(r'''
printf '{"k":1}' > "$B/deep-cache.json"; printf '{"a":1}' > "$B/geocache.json"
printf 'KEY' > "$B/server-key.pem"; chmod 600 "$B/server-key.pem"
printf 'fp' > "$B/server-pub.published"; printf '[]' > "$B/anubis-cookies.json"; printf 'log' > "$B/last-run.log"
printf '{"after":5}' > "$B/tg-offset.json"; printf '[]' > "$B/relay-seen.json"; printf 'PEM' > "$B/ca-bundle.pem"
mkdir "$B/probe"; printf 's' > "$B/probe/summary.txt"
: > "$B/run.lock"; : > "$B/tg.lock"; : > "$B/site.lock"; : > "$B/geocache.json.tmp"; : > "$B/.anubis-cookies.x.tmp"
mkdir -p "$B/releases/0123456789012345678901234567890123456789/bot" "$B/venv" "$B/src" "$B/repo"
ln -s "$B/releases/0123456789012345678901234567890123456789" "$B/code"
printf 'abc' > "$B/released"; printf 'abc' > "$B/applied"
radar_busy && { echo BUSY; exit 3; }
base_secured "$B" && { echo SECURED-TOO-EARLY; exit 4; }
make_var "$B" radar 2>/dev/null && { echo MAKE_VAR-BEFORE-ROOT; exit 5; }
secure_base "$B"
base_secured "$B" && { echo SECURED-WITHOUT-VAR; exit 7; }   # сбой между chown $BASE и make_var — повтор нужен
make_var "$B" radar; move_to_var "$B" radar
base_secured "$B" || { echo NOT-SECURED; exit 6; }
# повторный запуск — ничего не ломает
secure_base "$B"; make_var "$B" radar; move_to_var "$B" radar
''')
assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
v = os.path.join(b, 'var')
want = {'deep-cache.json': '{"k":1}', 'geocache.json': '{"a":1}', 'server-key.pem': 'KEY', 'server-pub.published': 'fp',
        'anubis-cookies.json': '[]', 'last-run.log': 'log', 'tg-offset.json': '{"after":5}', 'relay-seen.json': '[]',
        'ca-bundle.pem': 'PEM', 'probe/summary.txt': 's'}
for n, c in want.items():
    assert open(os.path.join(v, n)).read() == c, n
    assert not os.path.exists(os.path.join(b, n.split('/')[0])), 'осталось в $BASE: ' + n
assert oct(os.stat(os.path.join(v, 'server-key.pem')).st_mode & 0o777) == '0o600'
for n in ('run.lock', 'tg.lock', 'site.lock', 'geocache.json.tmp', '.anubis-cookies.x.tmp'):
    assert not os.path.exists(os.path.join(b, n)), n
assert os.path.islink(os.path.join(b, 'code')), 'указатель на выпуск должен остаться'
assert oct(os.stat(v).st_mode & 0o777) == '0o700'
log = open(os.path.join(t, 'log')).read().split('\n')
assert log[0] == 'chown root:root ' + b, log  # первым делом — сама папка
assert 'chown -h radar:radar ' + v in log, log
for n in ('releases', 'src', 'venv'):
    assert 'chown -R root:root %s/%s' % (b, n) in log, (n, log)
for n in ('released', 'applied'):
    assert 'chown root:root %s/%s' % (b, n) in log, (n, log)
assert '/repo' not in '\n'.join(log), 'repo остаётся за radar'
for n in ('deep-cache.json', 'server-key.pem', 'tg-offset.json'):  # перенесённое — роботу (файл мог создать root)
    assert 'chown -h radar:radar %s/%s' % (v, n) in log, (n, log)
assert 'chown -hR radar:radar %s/probe' % v in log, log

# 1б) подменённый venv → удалить и req.hash (окружение пересоздаётся); висячий указатель code — выпустить заново
r, t, b = sh(r'''
mkdir "$T/evil"; ln -s "$T/evil" "$B/venv"; printf 'h' > "$B/req.hash"
mkdir -p "$B/releases/0123456789012345678901234567890123456789"   # без bot/
ln -s "$B/releases/0123456789012345678901234567890123456789" "$B/code"
secure_base "$B"
''')
assert r.returncode == 0, (r.stdout, r.stderr)
for n in ('venv', 'req.hash', 'code'):
    assert not os.path.lexists(os.path.join(b, n)), n

# 2) в var уже есть файл (его записал новый код, прочитав прежний) — он новее, прежний не переносим поверх;
#    ключ сервера при этом сохраняется у root
r, t, b = sh(r'''
printf 'OLD' > "$B/deep-cache.json"; printf 'OLDKEY' > "$B/server-key.pem"
touch "$T/rootmark"; make_var "$B" radar
printf 'NEW' > "$B/var/deep-cache.json"; printf 'NEWKEY' > "$B/var/server-key.pem"
move_to_var "$B" radar
''')
assert r.returncode == 0, (r.stdout, r.stderr)
assert open(os.path.join(b, 'var', 'deep-cache.json')).read() == 'NEW'
assert open(os.path.join(b, 'var', 'server-key.pem')).read() == 'NEWKEY'
assert not os.path.exists(os.path.join(b, 'deep-cache.json'))
assert open(os.path.join(b, 'server-key.pem.pre-var')).read() == 'OLDKEY'

# 3) подмены от radar: ссылки вместо служебных файлов root и вместо var/файлов — удаляются, ничего не уходит «по ссылке»
r, t, b = sh(r'''
mkdir "$T/evil"
ln -s "$T/evil/x" "$B/released"; ln -s "$T/evil/y" "$B/update.lock"; mkdir "$B/applied"
ln -s "$T/evil" "$B/venv"; ln -s "$T/evil" "$B/var"; ln -s "$T/evil" "$B/code"
ln -s "$T/evil/k" "$B/server-key.pem"; printf 'C' > "$B/deep-cache.json"
secure_base "$B"; make_var "$B" radar
ln -s "$T/evil" "$B/var/deep-cache.json"   # «внутрь» по ссылке переносить нельзя
ln -s "$T/evil" "$B/var/geocache.json.x"; printf 'G' > "$B/geocache.json"
move_to_var "$B" radar
''')
assert r.returncode == 0, (r.stdout, r.stderr)
for n in ('released', 'update.lock', 'applied', 'venv', 'code', 'server-key.pem'):
    assert not os.path.lexists(os.path.join(b, n)), n
assert os.path.isdir(os.path.join(b, 'var')) and not os.path.islink(os.path.join(b, 'var'))
assert os.listdir(os.path.join(t, 'evil')) == [], os.listdir(os.path.join(t, 'evil'))
assert os.path.islink(os.path.join(b, 'var', 'deep-cache.json')) and not os.path.exists(os.path.join(b, 'deep-cache.json'))
log = open(os.path.join(t, 'log')).read()
assert 'var/deep-cache.json' not in log, 'по ссылке в var chown не делаем'
assert 'chown -h radar:radar %s/var/geocache.json' % b in log, log

# 4) идёт прогон — radar_busy видит oneshot-службу в состоянии activating
r, t, b = sh('radar_busy', STATE='activating')
assert r.returncode == 0 and r.stdout.strip() == 'tender-radar.service', (r.stdout, r.stderr)
r, t, b = sh('radar_busy', STATE='inactive')
assert r.returncode == 1, r.stdout

# 5) apply.sh и update.sh: порядок и условия
ap = open(os.path.join(SYS, 'apply.sh'), encoding='utf-8').read()
blk = ap[ap.index('# --- права'):ap.index('# Код хранится по версиям')]
i_b1, i_stop, i_b2, i_sec, i_var, i_mv = (blk.index(x) for x in (
    'BUSY=$(radar_busy "$RUN_UNITS")', 'systemctl stop $RADAR_TIMERS tender-radar-tg.service', 'BUSY=$(radar_busy)',
    'secure_base "$BASE"', '      make_var "$BASE" radar', '      move_to_var "$BASE" radar'))
assert i_b1 < i_stop < i_b2 < i_sec < i_var < i_mv, \
    'порядок: прогон? → стоп таймеров и бота → прогон? → $BASE root → var → перенос'
assert 'systemctl enable --now $RADAR_TIMERS' in blk.split('trap', 1)[1].split('EXIT', 1)[0], 'ловушка возвращает таймеры'
uroot = blk[blk.index('if [ "$(owner_uid "$BASE")" = 0 ]'):blk.index('elif')]
assert 'make_var' in uroot and 'move_to_var "$BASE" radar' in uroot, 'ветка «уже root» доводит перенос'
# ловушка и RUN_UNITS — из var.sh
r, t, b = sh('echo "$RUN_UNITS|$RADAR_TIMERS"')
assert r.stdout.strip() == 'tender-radar.service tender-radar-poll.service|tender-radar.timer tender-radar-poll.timer', r.stdout
r, t, b = sh('radar_busy "$RUN_UNITS" || echo rc=$?', STATE='inactive')
assert 'rc=1' in r.stdout, r.stdout
assert 'bot/radar/paths.py' in ap, 'перенос только когда код уже новой версии'
up = open(os.path.join(SYS, 'update.sh'), encoding='utf-8').read()
assert 'exec 9>>"$L"' in up and 'exec 9>"$BASE/update.lock"' not in up
assert '= "$CUR" ] && base_secured "$BASE" && exit 0' in up, 'повтор apply.sh, пока перенос не доведён'
assert '/var.sh"' in up
ins = open(os.path.join(HERE, '..', 'install.sh'), encoding='utf-8').read()
assert 'chown -R radar:radar "$BASE"\n' not in ins
assert '-C "$BASE/code" rev-parse' not in ins and 'cat "$BASE/released"' in ins
print('test_var_sh: OK')
