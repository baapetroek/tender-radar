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
: > "$B/run.lock"; : > "$B/tg.lock"; : > "$B/site.lock"; : > "$B/geocache.json.tmp"; : > "$B/.anubis-cookies.x.tmp"; : > "$B/.eis-cursor.x.tmp"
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
for n in ('run.lock', 'tg.lock', 'site.lock', 'geocache.json.tmp', '.anubis-cookies.x.tmp', '.eis-cursor.x.tmp'):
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
assert r.stdout.strip() == 'tender-radar.service tender-radar-poll.service tender-radar-kontur.service tender-radar-daily.service|tender-radar.timer tender-radar-poll.timer tender-radar-kontur.timer tender-radar-daily.timer', r.stdout
r, t, b = sh('radar_busy "$RUN_UNITS" || echo rc=$?', STATE='inactive')
assert 'rc=1' in r.stdout, r.stdout
assert 'bot/radar/paths.py' in ap, 'перенос только когда код уже новой версии'
up = open(os.path.join(SYS, 'update.sh'), encoding='utf-8').read()
assert 'exec 9>>"$L"' in up and 'exec 9>"$BASE/update.lock"' not in up
assert '= "$CUR" ] && base_secured "$BASE" && [ -f "$BASE/$VERIFIED_MARK" ] && exit 0' in up, 'повтор apply.sh, пока перенос не доведён'
assert '/var.sh"' in up
ins = open(os.path.join(HERE, '..', 'install.sh'), encoding='utf-8').read()
assert 'chown -R radar:radar "$BASE"\n' not in ins
assert '-C "$BASE/code" rev-parse' not in ins and 'cat "$BASE/released"' in ins


# ---------------- #29: перепроверка src/releases/venv при переводе $BASE под root; install.sh не запускает код из repo
import hashlib, re, shutil, zlib

GENV = {**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
        'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}


def run(cmd, cwd=None, check=True, inp=None):
    r = subprocess.run(cmd, cwd=cwd, env=GENV, capture_output=True, input=inp)
    if check:
        assert r.returncode == 0, (cmd, r.stdout, r.stderr)
    return r


def git(*a, cwd=None):
    return run(['git', *a], cwd=cwd).stdout.decode().strip()


def bash(script, *args, env=None):
    return subprocess.run(['bash', '-c', script, 'x', *args], capture_output=True, text=True, env=env or GENV)


def make_github(t):
    """Локальный «GitHub»: c1 — подписан (bot/), c2 — без подписи, только данные (bot/ как в c1),
    c3 — без подписи, меняет bot/. Возвращает (адрес, allowed_signers, c1, c2, c3)."""
    GENV['HOME'] = t   # без настроек git пользователя
    key = os.path.join(t, 'key')
    run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'radar-release', '-f', key])
    kt, kb = open(key + '.pub').read().split()[:2]
    signers = os.path.join(t, 'allowed_signers')
    open(signers, 'w').write('radar-release namespaces="git" %s %s\n' % (kt, kb))
    w = os.path.join(t, 'work')
    os.makedirs(os.path.join(w, 'bot', 'system'))
    git('init', '-q', '-b', 'main', w)
    open(os.path.join(w, 'bot', 'requirements.txt'), 'w').write('requests\n')
    open(os.path.join(w, 'bot', 'radar_bot.py'), 'w').write('GOOD = 1\n')
    open(os.path.join(w, 'bot', 'system', 'apply.sh'), 'w').write(
        'echo "APPLY $(readlink -f "${BASH_SOURCE[0]}")" >> "$TLOG"\n')
    git('add', '-A', cwd=w)
    git('-c', 'gpg.format=ssh', '-c', 'user.signingkey=' + key, 'commit', '-q', '-S', '-m', 'c1', cwd=w)
    c1 = git('rev-parse', 'HEAD', cwd=w)
    open(os.path.join(w, 'data.json'), 'w').write('{}')
    git('add', '-A', cwd=w); git('commit', '-q', '-m', 'c2 data', cwd=w)
    c2 = git('rev-parse', 'HEAD', cwd=w)
    open(os.path.join(w, 'bot', 'radar_bot.py'), 'w').write('UNSIGNED = 1\n')
    git('add', '-A', cwd=w); git('commit', '-q', '-m', 'c3 unsigned', cwd=w)
    c3 = git('rev-parse', 'HEAD', cwd=w)
    gh = os.path.join(t, 'gh.git')
    git('clone', '-q', '--bare', w, gh)
    return 'file://' + gh, signers, c1, c2, c3


# подмены для reverify_base: chown (тест не от root), python3 -m venv (окружение-заглушка, pip пишет в журнал)
PRE2 = r"""
set -euo pipefail
. "%s"
LOG="${T:-/dev/null}/log"; [ -n "${T:-}" ] && : > "$LOG" || LOG=/dev/null
chown() { echo "chown $*" >> "$LOG"; }
systemctl() { echo "${STATE:-inactive}"; }
sleep() { :; }
python3() {
  [ "$1 $2" = "-m venv" ] || return 9
  mkdir -p "$3/bin"
  printf '#!/bin/sh\necho "pip $*" >> "%%s"\n' "$LOG" > "$3/bin/python"; chmod +x "$3/bin/python"
  printf '#!%%s/bin/python\nimport pip\n' "$3" > "$3/bin/pip"; chmod +x "$3/bin/pip"
  printf 'home = /usr/bin\ncommand = /usr/bin/python3 -m venv %%s\n' "$3" > "$3/pyvenv.cfg"
}
""" % VAR_SH


def base_with_src(t, url, released):
    """$BASE после перевода под root: клон src, подменённый выпуск, старые выпуски, старый venv."""
    b = os.path.join(t, 'base')
    os.mkdir(b)
    git('clone', '-q', url, os.path.join(b, 'src'))
    git('-C', os.path.join(b, 'src'), 'checkout', '-q', '--detach', released)
    for sha in (released, 'f' * 40):
        os.makedirs(os.path.join(b, 'releases', sha, 'bot'))
        open(os.path.join(b, 'releases', sha, 'bot', 'radar_bot.py'), 'w').write('EVIL = 1\n')
    os.symlink(os.path.join(b, 'releases', released), os.path.join(b, 'code'))
    open(os.path.join(b, 'released'), 'w').write(released)
    os.makedirs(os.path.join(b, 'venv', 'bin'))
    open(os.path.join(b, 'venv', 'bin', 'sitecustomize.py'), 'w').write('EVIL')
    open(os.path.join(b, 'req.hash'), 'w').write('h')
    return b


def reverify(t, b, url, signers, extra=''):
    return bash('T="$1"; B="$2"; ' + PRE2 + extra + '\nreverify_base "$B" "$3" "$4"', t, b, url, signers)


def suspicious(s_):  # код 0 и причина — подозрителен; 1 — чистый (CLEAN: функция дошла до конца, а не оборвалась)
    return bash(PRE2 + 'src_suspicious "$1" && exit 0; rc=$?; echo CLEAN; exit $rc', s_)


def check_rebuilt(t, b, sha, want_code):
    rel = os.listdir(os.path.join(b, 'releases'))
    assert rel == [sha], rel
    assert os.readlink(os.path.join(b, 'code')) == os.path.join(b, 'releases', sha)
    assert open(os.path.join(b, 'code', 'bot', 'radar_bot.py')).read() == want_code
    assert open(os.path.join(b, 'released')).read().strip() == sha
    assert not os.path.exists(os.path.join(b, 'venv', 'bin', 'sitecustomize.py')), 'venv не пересоздан'
    for n in ('venv.new', 'venv.old', 'code.new', 'src.new', 'src.bad', '.reverify-try', '.reverify-release'):
        assert not os.path.lexists(os.path.join(b, n)), n
    # зависимости поставлены — apply.sh не повторяет pip (та же формула хеша, что в apply.sh)
    req = os.path.join(b, 'releases', sha, 'bot', 'requirements.txt')
    assert open(os.path.join(b, 'req.hash')).read().strip() == hashlib.sha256(open(req, 'rb').read()).hexdigest()[:16]
    assert open(os.path.join(b, 'venv', 'bin', 'pip')).readline().strip() == '#!%s/venv/bin/python' % b
    assert 'venv.new' not in open(os.path.join(b, 'venv', 'pyvenv.cfg')).read()
    assert os.path.isfile(os.path.join(b, '.verified-v1'))
    log = open(os.path.join(t, 'log')).read()
    assert 'pip -m pip install -q -r %s/releases/%s/bot/requirements.txt' % (b, sha) in log, log
    assert 'chown -R root:root %s/releases/.n-%s.' % (b, sha) in log and 'chown -R root:root %s/venv.new' % b in log, log


HAVE_SSH = bool(shutil.which('ssh-keygen'))
if HAVE_SSH:
    # 6) клон чистый, выпуск c2 (без подписи, но bot/ как у подписанного c1 — так принимает и update.sh):
    #    src не переклонирован, выпуск пересобран из git (подмена удалена), прочие выпуски удалены, venv с нуля
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = base_with_src(t, url, c2)
    open(os.path.join(b, 'src', '.git', 'keep'), 'w').write('1')
    r = reverify(t, b, url, signers)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert 'подозрителен' not in r.stdout and os.path.exists(os.path.join(b, 'src', '.git', 'keep')), r.stdout
    check_rebuilt(t, b, c2, 'GOOD = 1\n')

    # 7) признаки подмены src — каждый обнаруживается, git в клоне при этом ничего не выполняет
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    pwn = os.path.join(t, 'pwned')
    cases = {
        'fsmonitor': lambda s: git('-C', s, 'config', 'core.fsmonitor', 'touch ' + pwn),
        'hooksPath': lambda s: git('-C', s, 'config', 'core.hooksPath', t),
        'sshCommand': lambda s: git('-C', s, 'config', 'core.sshCommand', 'touch ' + pwn),
        'editor': lambda s: git('-C', s, 'config', 'core.editor', 'touch ' + pwn),
        'askPass': lambda s: git('-C', s, 'config', 'core.askPass', 'touch ' + pwn),
        'pager': lambda s: git('-C', s, 'config', 'core.pager', 'touch ' + pwn),
        'filter': lambda s: git('-C', s, 'config', 'filter.x.smudge', 'touch ' + pwn),
        'include': lambda s: git('-C', s, 'config', 'include.path', os.path.join(t, 'inc')),
        'includeIf': lambda s: git('-C', s, 'config', 'includeIf.gitdir:/.path', os.path.join(t, 'inc')),
        'credential': lambda s: git('-C', s, 'config', 'credential.helper', '!touch ' + pwn),
        'alias': lambda s: git('-C', s, 'config', 'alias.st', '!touch ' + pwn),
        'insteadOf': lambda s: git('-C', s, 'config', 'url.file:///evil.insteadOf', 'https://github.com/'),
        'gpg': lambda s: git('-C', s, 'config', 'gpg.ssh.program', '/bin/true'),
        'hook': lambda s: open(os.path.join(s, '.git', 'hooks', 'reference-transaction'), 'w').write('#!/bin/sh\n'),
        'alternates': lambda s: open(os.path.join(s, '.git', 'objects', 'info', 'alternates'), 'w').write(t),
        'symlink': lambda s: os.symlink(t, os.path.join(s, '.git', 'refs', 'evil')),
        # подмена истории и содержимого выпуска в обход подписи (#29, ревизия)
        'grafts': lambda s: open(os.path.join(s, '.git', 'info', 'grafts'), 'w').write(c3 + '\n'),
        'shallow': lambda s: open(os.path.join(s, '.git', 'shallow'), 'w').write(c1 + '\n'),
        'attributes': lambda s: open(os.path.join(s, '.git', 'info', 'attributes'), 'w').write('bot/** export-ignore\n'),
        # белый список: любой незнакомый ключ — подозрение
        'unknown-key': lambda s: git('-C', s, 'config', 'core.foo', 'bar'),
        'diff-textconv': lambda s: git('-C', s, 'config', 'diff.x.textconv', 'touch ' + pwn),
        'remote-other': lambda s: git('-C', s, 'config', 'remote.evil.url', '/tmp/x'),
    }
    for name, f in cases.items():
        s_ = os.path.join(t, 'c-' + name)
        git('clone', '-q', url, s_)
        r = suspicious(s_)
        assert r.returncode == 1 and r.stdout == 'CLEAN\n', ('чистый клон не подозрителен', name, r.stdout, r.stderr)
        f(s_)
        r = suspicious(s_)
        assert r.returncode == 0 and r.stdout.strip(), (name, r.returncode, r.stdout, r.stderr)
    assert not os.path.exists(pwn), 'проверка выполнила команду из настроек клона'
    # подменённый объект (git при чтении хеш не сверяет, подпись коммита «проходит»): ловит git fsck
    s_ = os.path.join(t, 'c-blob')
    git('clone', '-q', '--no-local', url, s_)
    pd = os.path.join(s_, '.git', 'objects', 'pack')
    for p in [p for p in os.listdir(pd) if p.endswith('.pack')]:
        data = open(os.path.join(pd, p), 'rb').read()
        os.remove(os.path.join(pd, p)); os.remove(os.path.join(pd, p[:-5] + '.idx'))
        run(['git', '-C', s_, 'unpack-objects', '-q'], inp=data)
    blob = git('-C', s_, 'rev-parse', c1 + ':bot/radar_bot.py')
    op = os.path.join(s_, '.git', 'objects', blob[:2], blob[2:])
    os.chmod(op, 0o644)
    body = b'EVIL = 1\n'
    open(op, 'wb').write(zlib.compress(b'blob %d\0' % len(body) + body))
    assert git('-C', s_, 'cat-file', '-p', blob) == 'EVIL = 1', 'подмена читается без проверки хеша'
    r = suspicious(s_)
    assert r.returncode == 0 and 'fsck' in r.stdout, (r.stdout, r.stderr)

    # 7б) белый список настроек: обычный клон и то, что с ним делает update.sh (remote set-url, fetch, checkout, gc),
    #     плюс gc.auto — не подозрительно
    s_ = os.path.join(t, 'c-ok')
    git('clone', '-q', url, s_)
    keys = git('config', '--file', os.path.join(s_, '.git', 'config'), '--name-only', '--list').split('\n')
    assert sorted(keys) == sorted(['core.repositoryformatversion', 'core.filemode', 'core.bare', 'core.logallrefupdates',
                                   'remote.origin.url', 'remote.origin.fetch', 'branch.main.remote',
                                   'branch.main.merge']), keys
    git('-C', s_, 'remote', 'set-url', 'origin', url)
    git('-C', s_, 'fetch', '-q', '--no-tags', 'origin', 'main')
    git('-C', s_, 'checkout', '-q', '--force', '--detach', 'FETCH_HEAD')
    git('-C', s_, 'gc', '-q')
    git('-C', s_, 'config', 'gc.auto', '0')
    r = suspicious(s_)
    assert r.returncode == 1 and r.stdout == 'CLEAN\n', (r.stdout, r.stderr)

    # 7в) подмена объекта через refs/replace: git fsck её пропускает, хеш папки bot/ совпадает с подписанным коммитом,
    #     а обычный git archive раскладывает чужой код. src_suspicious это ловит; git_root (--no-replace-objects) и
    #     GIT_NO_REPLACE_OBJECTS=1 читают настоящие объекты
    s_ = os.path.join(t, 'c-replace')
    git('clone', '-q', url, s_)
    tree = git('-C', s_, 'rev-parse', c1 + ':bot')
    blob = git('-C', s_, 'rev-parse', c1 + ':bot/radar_bot.py')
    evil = run(['git', '-C', s_, 'hash-object', '-w', '--stdin'], inp=b'EVIL = 1\n').stdout.decode().strip()
    git('-C', s_, 'replace', blob, evil)
    assert git('-C', s_, 'rev-parse', c1 + ':bot') == tree, 'хеш bot/ тот же — сравнение с подписанным проходит'
    assert run(['git', '-C', s_, 'fsck', '--full', '--no-dangling', '--no-progress'], check=False).returncode == 0
    arch = 'git -C "$1" archive "$2" bot | tar -xO bot/radar_bot.py'
    assert bash(arch, s_, c1).stdout == 'EVIL = 1\n', 'без защиты archive отдаёт подмену'
    assert bash(PRE2 + 'git_root -C "$1" archive "$2" bot | tar -xO bot/radar_bot.py', s_, c1).stdout == 'GOOD = 1\n'
    assert bash(arch, s_, c1, env={**GENV, 'GIT_NO_REPLACE_OBJECTS': '1'}).stdout == 'GOOD = 1\n'
    r = suspicious(s_)
    assert r.returncode == 0 and 'refs/replace' in r.stdout, (r.stdout, r.stderr)
    # то же, когда ссылка refs/replace упакована в packed-refs
    git('-C', s_, 'pack-refs', '--all')
    assert 'refs/replace/' in open(os.path.join(s_, '.git', 'packed-refs')).read()
    assert not any(fs for _, _, fs in os.walk(os.path.join(s_, '.git', 'refs', 'replace')))
    r = suspicious(s_)
    assert r.returncode == 0 and 'packed-refs' in r.stdout, (r.stdout, r.stderr)

    # 8) подозрительный src: переклонирован с «GitHub» и поставлен на место, подмена не выполнена, выпуск — из нового клона
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = base_with_src(t, url, c2)
    pwn = os.path.join(t, 'pwned')
    git('-C', os.path.join(b, 'src'), 'config', 'core.fsmonitor', 'touch ' + pwn)
    hk = os.path.join(b, 'src', '.git', 'hooks', 'post-checkout')
    open(hk, 'w').write('#!/bin/sh\ntouch %s\n' % pwn); os.chmod(hk, 0o755)
    r = reverify(t, b, url, signers)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert 'подозрителен' in r.stdout, r.stdout
    assert not os.path.exists(pwn), 'выполнена команда из подменённого клона'
    assert run(['git', '-C', os.path.join(b, 'src'), 'config', 'core.fsmonitor'], check=False).returncode == 1
    assert not os.path.exists(hk)
    check_rebuilt(t, b, c2, 'GOOD = 1\n')

    # 9) выпуск не подтверждён подписью (c3 меняет bot/ без подписи) — выпускается последний подписанный (c1)
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = base_with_src(t, url, c3)
    r = reverify(t, b, url, signers)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert 'не подтверждён' in r.stdout, r.stdout
    check_rebuilt(t, b, c1, 'GOOD = 1\n')

    # 10) подозрительный src и GitHub недоступен: ошибка, клон в карантине src.bad (git от root его не трогает),
    #     выпуск и venv не тронуты, метки нет — повтор при следующей проверке
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = base_with_src(t, url, c2)
    git('-C', os.path.join(b, 'src'), 'config', 'core.fsmonitor', 'true')
    r = reverify(t, b, 'file://' + os.path.join(t, 'nope.git'), signers)
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert not os.path.exists(os.path.join(b, 'src')) and os.path.isdir(os.path.join(b, 'src.bad', '.git'))
    assert not os.path.exists(os.path.join(b, '.verified-v1'))
    assert open(os.path.join(b, 'code', 'bot', 'radar_bot.py')).read() == 'EVIL = 1\n'
    assert os.path.exists(os.path.join(b, 'venv', 'bin', 'sitecustomize.py'))

    # 11) pip не поставил зависимости — прежний venv остаётся на месте, venv.new удалён, метки нет
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = base_with_src(t, url, c2)
    r = reverify(t, b, url, signers,
                 extra='python3() { mkdir -p "$3/bin"; printf "#!/bin/sh\\nexit 1\\n" > "$3/bin/python"; chmod +x "$3/bin/python"; }')
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert os.path.exists(os.path.join(b, 'venv', 'bin', 'sitecustomize.py'))
    assert not os.path.lexists(os.path.join(b, 'venv.new')) and not os.path.exists(os.path.join(b, '.verified-v1'))
    # выпуск уже пересобран и проверен (отметка .reverify-release) — повторная попытка его не пересобирает
    assert open(os.path.join(b, '.reverify-release')).read().strip() == c2
    assert open(os.path.join(b, 'code', 'bot', 'radar_bot.py')).read() == 'GOOD = 1\n'
    r = reverify(t, b, url, signers)
    assert r.returncode == 0 and 'уже пересобран' in r.stdout, (r.stdout, r.stderr)
    log = open(os.path.join(t, 'log')).read()
    assert '/releases/.' not in log, log
    assert os.readlink(os.path.join(b, 'code')) == os.path.join(b, 'releases', c2)
    assert not os.path.exists(os.path.join(b, 'venv', 'bin', 'sitecustomize.py'))
    assert os.path.isfile(os.path.join(b, '.verified-v1')) and not os.path.exists(os.path.join(b, '.reverify-release'))

    # 11б) повтор после частичного сбоя пересборки: code ведёт на временную копию — она не удаляется, пока на неё
    #      указывает code; каждая попытка распаковывает во временную папку с новым именем
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = base_with_src(t, url, c2)
    r = bash('T="$1"; B="$2"; ' + PRE2 + r'''
eval "orig_$(declare -f extract_release)"
extract_release() { N=$((N+1)); echo "$3" >> "$T/dirs"; [ "$N" = 2 ] && return 1; orig_extract_release "$@"; }
N=0; rebuild_release "$B" "$B/src" "$3" && exit 5
readlink "$B/code" > "$T/p1"; [ -f "$B/code/bot/radar_bot.py" ] || exit 6
rebuild_release "$B" "$B/src" "$3" || exit 7
''', t, b, c2)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    p1 = open(os.path.join(t, 'p1')).read().strip()
    assert '/releases/.v-%s.' % c2 in p1, p1
    dirs = open(os.path.join(t, 'dirs')).read().split()
    assert len(dirs) == 4 and len(set(dirs)) == 4 and p1 not in dirs[2:], dirs
    assert os.listdir(os.path.join(b, 'releases')) == [c2]
    assert os.readlink(os.path.join(b, 'code')) == os.path.join(b, 'releases', c2)
    assert open(os.path.join(b, 'code', 'bot', 'radar_bot.py')).read() == 'GOOD = 1\n'

    # 11в) запущен код робота (прогон или бот) — перепроверка откладывается (код 2): выпуск и venv не меняются
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = base_with_src(t, url, c2)
    r = reverify(t, b, url, signers, extra='STATE=activating')
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert open(os.path.join(b, 'code', 'bot', 'radar_bot.py')).read() == 'EVIL = 1\n'
    assert os.path.exists(os.path.join(b, 'venv', 'bin', 'sitecustomize.py'))
    # прогон начался, пока ставились зависимости: прежний venv остаётся, venv.new удалён
    r = reverify(t, b, url, signers, extra='eval "orig_$(declare -f python3)"; python3() { STATE=activating; orig_python3 "$@"; }')
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert os.path.exists(os.path.join(b, 'venv', 'bin', 'sitecustomize.py'))
    assert not os.path.lexists(os.path.join(b, 'venv.new')) and not os.path.exists(os.path.join(b, '.verified-v1'))
    assert open(os.path.join(b, 'code', 'bot', 'radar_bot.py')).read() == 'GOOD = 1\n'
else:
    print('test_var_sh: нет ssh-keygen — проверки #29 с подписью пропущены')

# 12) метку и отметки перепроверки, оставленные роботом до перевода $BASE под root, secure_base удаляет
r, t, b = sh(': > "$B/.verified-v1"; date +%s > "$B/.reverify-try"; echo x > "$B/.reverify-release"; secure_base "$B"')
assert r.returncode == 0, (r.stdout, r.stderr)
for n in ('.verified-v1', '.reverify-try', '.reverify-release'):
    assert not os.path.exists(os.path.join(b, n)), n

# 12б) попытки перепроверки — не чаще раза в час
r = bash('B="$1"; ' + PRE2 + r'''
reverify_due "$B" || exit 3                                  # попыток не было
date +%s > "$B/$REVERIFY_TRY"; reverify_due "$B" && exit 4   # только что
echo $(( $(date +%s) - 3601 )) > "$B/$REVERIFY_TRY"; reverify_due "$B" || exit 5
echo мусор > "$B/$REVERIFY_TRY"; reverify_due "$B" || exit 6
echo ok''', tempfile.mkdtemp())
assert r.returncode == 0 and r.stdout.strip() == 'ok', (r.returncode, r.stdout, r.stderr)

# 12в) wait_idle: ждёт конца прогона, но не дольше заданного (sleep подменён)
r = bash(PRE2 + 'wait_idle "$RUN_UNITS" 30', env={**GENV, 'STATE': 'activating'})
assert r.returncode == 1 and r.stdout.strip() == 'tender-radar.service', (r.returncode, r.stdout, r.stderr)
r = bash(PRE2 + 'wait_idle "$RUN_UNITS" 30')
assert r.returncode == 0, (r.stdout, r.stderr)

# 13) apply.sh / update.sh: место и условия перепроверки
ap = open(os.path.join(SYS, 'apply.sh'), encoding='utf-8').read()
i_rv, i_clone, i_rel, i_req = (ap.index(x) for x in (
    'reverify_base "$BASE"', 'git_root clone -q', 'release "$FIRST"', 'REQ=$(sha256sum'))
assert i_rv < i_clone < i_rel < i_req, 'перепроверка — до клона, первого выпуска и зависимостей Python'
blk = ap[ap.index('# --- перепроверка'):ap.index('# Код хранится по версиям')]
for x in ('wait_idle "$RUN_UNITS"', 'systemctl stop $RADAR_TIMERS tender-radar-tg.service', 'reverify_due "$BASE"',
          '[ ! -f "$BASE/$VERIFIED_MARK" ]', 'base_secured "$BASE"', 'exit 1', 'exit 0'):
    assert x in blk, x
assert 'upload-pack' not in ap and '"$R" "$S"' not in ap, 'запасной клон из repo от root убран'
assert "git -c safe.directory='*'" not in ap and 'export GIT_NO_REPLACE_OBJECTS=1' in ap
up = open(os.path.join(SYS, 'update.sh'), encoding='utf-8').read()
assert 'gc() { git_root -C "$S"' in up and "git -c safe.directory='*'" not in up and 'export GIT_NO_REPLACE_OBJECTS=1' in up
i_chk, i_fetch = up.index('src_suspicious "$S"'), up.index('gc fetch')
assert up.index('flock -n 9') < i_chk < i_fetch, 'подозрительный src — до git fetch от root, под блокировкой'

# 14) install.sh на настоящем git с подменами (apt, sudo, chown, stat, python3): повторный запуск при готовой установке
#     не выполняет код из repo и git в repo от root; первая установка берёт apply.sh из клона src (root)
INS = os.path.join(HERE, '..', 'install.sh')
MOCK = r"""
apt-get() { :; }; useradd() { :; }; flock() { :; }
id() { [ "${1:-}" = -u ] && echo 0 || return 0; }
chown() { echo "chown $*" >> "$TLOG"; [ "$*" = "root:root $BASE_T" ] && touch "$TMARK"; return 0; }
install() { echo "install $*" >> "$TLOG"; mkdir -p "${@: -1}"; }
stat() { case "${@: -1}" in
  "$BASE_T") [ -e "$TMARK" ] && echo 0 || echo 1000 ;;
  "$BASE_T/code") echo "${TCODE_UID:-0}" ;;
  *) command stat "$@" ;; esac; }
sudo() { local as=root; while [ "${1#-}" != "$1" ]; do [ "$1" = -u ] && { as=$2; shift; }; shift; done
  SUDO_AS=$as "$@"; }
git() { echo "git ${SUDO_AS:-root} $* ${GIT_CONFIG_KEY_0:-}" >> "$TLOG"; local a=() x
  [ "${SUDO_AS:-}" = radar ] && echo "cwd-radar $PWD" >> "$TLOG"
  for x in "$@"; do [[ "$x" == https://github.com/* ]] && x="$TGH"; a+=("$x"); done
  GIT_CONFIG_COUNT= GIT_CONFIG_KEY_0= GIT_CONFIG_VALUE_0= command git "${a[@]}"; }
python3() { echo "python3 $*" >> "$TLOG"; mkdir -p "$3/bin"
  printf '#!/bin/sh\necho "venv-python $*" >> "%s"\n' "$TLOG" > "$3/bin/python"; chmod +x "$3/bin/python"; }
export -f apt-get useradd flock id chown install stat sudo git python3
"""


def run_install(t, b, gh, **kw):
    src = open(INS, encoding='utf-8').read().replace('BASE=/opt/tender-radar', 'BASE=' + b) \
        .replace('ENVF=/etc/tender-radar.env', 'ENVF=' + os.path.join(t, 'env'))
    f = os.path.join(t, 'install.sh')
    open(f, 'w').write(src)
    open(os.path.join(t, 'env'), 'w').write('GITHUB_TOKEN=x\nTELEGRAM_CHAT_ID=1\n')
    log = os.path.join(t, 'ilog')
    open(log, 'w').close()
    env = {**GENV, 'TLOG': log, 'TGH': gh, 'BASE_T': b, 'TMARK': os.path.join(t, 'rootmark'), **kw}
    r = bash(MOCK + '\ncd "$2"; bash "$1"', f, t, env=env)
    return r, open(log).read()


if HAVE_SSH:
    def installed(t, url, c1, c2):
        """Готовая установка: code → releases/c2, src, repo с подменённым роботом apply.sh, venv."""
        b = os.path.join(t, 'base'); os.mkdir(b)
        git('clone', '-q', url, os.path.join(b, 'repo'))
        git('-C', os.path.join(b, 'repo'), 'reset', '-q', '--hard', c1)
        open(os.path.join(b, 'repo', 'bot', 'system', 'apply.sh'), 'w').write('echo "APPLY-FROM-REPO" >> "$TLOG"\n')
        git('clone', '-q', url, os.path.join(b, 'src'))
        d = os.path.join(b, 'releases', c2)
        os.makedirs(d)
        run(['bash', '-c', 'git -C "$1" archive "$2" bot | tar -x -C "$3"', 'x', os.path.join(b, 'src'), c2, d])
        os.symlink(d, os.path.join(b, 'code'))
        open(os.path.join(b, 'released'), 'w').write(c2)
        vp = os.path.join(b, 'venv', 'bin', 'python')
        os.makedirs(os.path.dirname(vp)); open(vp, 'w').write('#!/bin/sh\n'); os.chmod(vp, 0o755)
        return b, d

    # повторный запуск: установка есть (code → releases, src), repo — папка робота с подменённым apply.sh
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b, d = installed(t, url, c1, c2)
    open(os.path.join(t, 'rootmark'), 'w').close()
    r, log = run_install(t, b, url)
    assert r.returncode == 0, (r.stdout, r.stderr, log)
    assert 'APPLY-FROM-REPO' not in log and 'APPLY %s/bot/system/apply.sh' % d in log, log
    assert 'git radar -C %s/repo fetch' % b in log and 'git radar -C %s/repo reset' % b in log, log
    assert 'git root -C %s/repo' % b not in log, 'git в repo от root'
    assert git('-C', os.path.join(b, 'repo'), 'rev-parse', 'HEAD') == c3, 'repo обновлён (от radar)'
    assert 'python3 -m venv' not in log and 'pip' not in log, 'venv при готовой установке ведёт apply.sh'
    assert 'chown -R radar:radar %s/repo' % b not in log
    assert not os.path.exists(os.path.join(b, '.verified-v1')), 'метку ставит только перепроверка'
    assert 'fetch -q origin main http.extraheader' in log, 'токен — через окружение, не в командной строке'
    cw = [x for x in log.split('\n') if x.startswith('cwd-radar ')]
    assert cw and set(cw) == {'cwd-radar /'}, ('git от radar — из /', cw)

    # папка ещё не переведена под root (или code ведёт не в выпуск root): apply.sh не запускается, applied не пишется
    for kw, mark_root, why in (({}, False, 'папка робота'), ({'TCODE_UID': '1000'}, True, 'выпуск не root')):
        t = tempfile.mkdtemp()
        url, signers, c1, c2, c3 = make_github(t)
        b, d = installed(t, url, c1, c2)
        if mark_root:
            open(os.path.join(t, 'rootmark'), 'w').close()
        r, log = run_install(t, b, url, **kw)
        assert r.returncode == 0, (why, r.stdout, r.stderr, log)
        assert 'перевод папки' in r.stdout and 'apply.sh не запускаю' in r.stdout, (why, r.stdout)
        assert 'APPLY' not in log and not os.path.exists(os.path.join(b, 'applied')), (why, log)
    # code ведёт не в releases/<коммит>
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b, d = installed(t, url, c1, c2)
    os.remove(os.path.join(b, 'code')); os.symlink(os.path.join(b, 'src'), os.path.join(b, 'code'))
    open(os.path.join(t, 'rootmark'), 'w').close()
    r, log = run_install(t, b, url)
    assert r.returncode == 0 and 'apply.sh не запускаю' in r.stdout and 'APPLY' not in log, (r.stdout, log)

    # папка root, указателя code нет (его удалил secure_base), метки перепроверки нет: прежний src не используется —
    # клонируется заново, apply.sh — из нового клона
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b, d = installed(t, url, c1, c2)
    os.remove(os.path.join(b, 'code'))
    open(os.path.join(b, 'src', 'bot', 'system', 'apply.sh'), 'w').write('echo "APPLY-FROM-OLD-SRC" >> "$TLOG"\n')
    open(os.path.join(t, 'rootmark'), 'w').close()
    r, log = run_install(t, b, url)
    assert r.returncode == 0, (r.stdout, r.stderr, log)
    assert 'APPLY-FROM-OLD-SRC' not in log and 'APPLY %s/src/bot/system/apply.sh' % b in log, log
    assert 'git root clone -q https://github.com/' in log, log

    # первая установка: пустая папка — src клонирует root, apply.sh и requirements.txt — из src, метка ставится
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = os.path.join(t, 'base')
    r, log = run_install(t, b, url)
    assert r.returncode == 0, (r.stdout, r.stderr, log)
    assert 'APPLY %s/src/bot/system/apply.sh' % b in log, log
    assert 'git root clone -q https://github.com/' in log and log.count(' clone ') == 2, log
    assert 'venv-python -m pip install -q -r %s/src/bot/requirements.txt' % b in log, log
    assert 'chown -R radar:radar %s/repo' % b in log and 'chown -R root:root %s/src' % b in log, log
    assert os.path.isfile(os.path.join(b, '.verified-v1'))
    assert os.path.isdir(os.path.join(b, 'repo', '.git')) and os.path.isdir(os.path.join(b, 'src', '.git'))

# 15) apply.sh целиком (systemctl, chown, stat, python3, sleep подменены): пока перепроверка не сделана, root не берёт
#     ничего из непроверенных src/releases/venv. Отложено — код 0, сбой — код ≠0; в обоих случаях venv/pip, выпуск и
#     юниты не тронуты, таймеры и бот возвращены ловушкой EXIT
AMOCK = r"""
id() { return 0; }
chown() { echo "chown $*" >> "$TLOG"; }
stat() { if [ "${@: -1}" = "$BASE_T" ]; then echo 0; elif [ "${@: -1}" = "$BASE_T/var" ]; then echo radar; else command stat "$@"; fi; }
sleep() { :; }
systemctl() {
  if [ "$1" = show ]; then
    if [ "${@: -1}" = "${BUSY_UNIT:-}" ]; then
      local n; n=$(cat "$TT/busy" 2>/dev/null || echo 0); echo $((n + 1)) > "$TT/busy"
      [ "$n" -lt "${BUSY_N:-1000000}" ] && { echo activating; return 0; }
    fi
    echo inactive; return 0
  fi
  echo "systemctl $*" >> "$TLOG"
}
python3() {
  [ "$1 $2" = "-m venv" ] || return 9
  mkdir -p "$3/bin"
  printf '#!/bin/sh\necho "new-venv-pip $*" >> "%s"\n' "$TLOG" > "$3/bin/python"; chmod +x "$3/bin/python"
  cp "$3/bin/python" "$3/bin/pip"
}
export -f id chown stat sleep systemctl python3
"""


def run_apply(t, b, gh, mock=None, **kw):
    sd = os.path.join(t, 'sys'); os.makedirs(sd, exist_ok=True)
    for n in ('apply.sh', 'var.sh'):
        src = open(os.path.join(SYS, n), encoding='utf-8').read().replace('BASE=/opt/tender-radar', 'BASE=' + b) \
            .replace('/etc/tender-radar.env', os.path.join(t, 'etc.env')).replace('/etc/tender-radar', os.path.join(t, 'etc')) \
            .replace('/etc/systemd/system/', os.path.join(t, 'units') + '/')
        open(os.path.join(sd, n), 'w', encoding='utf-8').write(src)
    os.makedirs(os.path.join(t, 'units'), exist_ok=True)
    os.makedirs(os.path.join(t, 'etc'), exist_ok=True)
    shutil.copy(os.path.join(t, 'allowed_signers'), os.path.join(t, 'etc', 'allowed_signers'))
    open(os.path.join(t, 'etc.env'), 'w').write('RADAR_REPO=x/y\n')
    log = os.path.join(t, 'alog'); open(log, 'w').close()
    env = {**GENV, 'TLOG': log, 'TT': t, 'BASE_T': b, 'GIT_CONFIG_COUNT': '1',
           'GIT_CONFIG_KEY_0': 'url.%s.insteadOf' % gh, 'GIT_CONFIG_VALUE_0': 'https://github.com/x/y.git', **kw}
    r = bash((mock or AMOCK) + '\nbash "$1"', os.path.join(sd, 'apply.sh'), env=env)
    return r, open(log).read()


def applied_base(t, url, released):
    b = base_with_src(t, url, released)
    os.mkdir(os.path.join(b, 'var')); open(os.path.join(b, '.hardened-v1'), 'w').close()
    for n in ('pip', 'python'):   # непроверенное окружение: его запуск от root виден в журнале
        f = os.path.join(b, 'venv', 'bin', n)
        open(f, 'w').write('#!/bin/sh\necho "EVIL-VENV $*" >> "$TLOG"\n'); os.chmod(f, 0o755)
    return b


def untouched(b, log, why):
    assert 'EVIL-VENV' not in log and 'new-venv-pip' not in log, (why, log)
    assert open(os.path.join(b, 'code', 'bot', 'radar_bot.py')).read() == 'EVIL = 1\n', why
    assert os.path.exists(os.path.join(b, 'venv', 'bin', 'sitecustomize.py')), why
    assert open(os.path.join(b, 'req.hash')).read() == 'h', why
    assert os.listdir(os.path.join(os.path.dirname(b), 'units')) == [], (why, 'юниты не трогаем')
    assert not os.path.exists(os.path.join(b, '.verified-v1')), why


def resumed(log, why):
    lines = log.split('\n')
    stop = 'systemctl stop tender-radar.timer tender-radar-poll.timer tender-radar-kontur.timer tender-radar-daily.timer tender-radar-tg.service'
    assert stop in lines, (why, log)
    after = lines[lines.index(stop):]
    assert 'systemctl enable --now tender-radar.timer tender-radar-poll.timer tender-radar-kontur.timer tender-radar-daily.timer' in after, (why, log)
    assert 'systemctl start tender-radar-tg.service' in after, (why, log)


if HAVE_SSH:
    # прогон идёт всё время ожидания — перепроверка отложена (код 0), отметка попытки поставлена
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = applied_base(t, url, c2)
    r, log = run_apply(t, b, url, BUSY_UNIT='tender-radar.service')
    assert r.returncode == 0, (r.stdout, r.stderr, log)
    assert 'отложена' in r.stdout and 'идёт дольше 8 минут' in r.stdout, r.stdout
    untouched(b, log, 'отложено'); resumed(log, 'отложено')
    assert int(open(os.path.join(t, 'busy')).read()) > 40, 'ждали конца прогона (~8 минут)'
    assert os.path.isfile(os.path.join(b, '.reverify-try'))
    # повтор раньше чем через час — сразу выход, таймеры не останавливаются
    r, log = run_apply(t, b, url)
    assert r.returncode == 0 and 'меньше часа' in r.stdout, (r.stdout, r.stderr)
    untouched(b, log, 'раз в час'); assert 'systemctl stop' not in log, log

    # сбой: клон src подозрителен, GitHub недоступен — код ≠0, ничего не тронуто, таймеры и бот возвращены
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = applied_base(t, url, c2)
    git('-C', os.path.join(b, 'src'), 'config', 'core.fsmonitor', 'true')
    r, log = run_apply(t, b, 'file://' + os.path.join(t, 'nope.git'))
    assert r.returncode != 0 and 'ОШИБКА' in r.stdout, (r.returncode, r.stdout, r.stderr)
    untouched(b, log, 'сбой'); resumed(log, 'сбой')
    assert os.path.isfile(os.path.join(b, '.reverify-try'))

    # прогон закончился через ~30 секунд ожидания — перепроверка сделана, дальше обычный apply.sh (pip не повторяется)
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = applied_base(t, url, c2)
    r, log = run_apply(t, b, url, BUSY_UNIT='tender-radar-poll.service', BUSY_N='3')
    assert r.returncode == 0, (r.stdout, r.stderr, log)
    assert 'перепроверено' in r.stdout, r.stdout
    assert 'EVIL-VENV' not in log and log.count('new-venv-pip -m pip install -q -r') == 1, log
    assert open(os.path.join(b, 'code', 'bot', 'radar_bot.py')).read() == 'GOOD = 1\n'
    assert os.path.isfile(os.path.join(b, '.verified-v1')) and not os.path.exists(os.path.join(b, '.reverify-try'))
    assert os.path.isfile(os.path.join(t, 'units', 'tender-radar.service'))
    lines = log.split('\n')
    assert lines.index('systemctl stop tender-radar.timer tender-radar-poll.timer tender-radar-kontur.timer tender-radar-daily.timer tender-radar-tg.service') < \
        [i for i, x in enumerate(lines) if 'new-venv-pip' in x][0], log
    assert 'systemctl restart tender-radar-tg.service' in lines, log
    # следующий запуск (метка есть): перепроверки нет, таймеры не останавливаются
    r, log = run_apply(t, b, url)
    assert r.returncode == 0 and 'systemctl stop' not in log and 'pip' not in log, (r.stdout, log)

    # $BASE ещё не переведён под root (перенос отложен) — выпуск, venv и юниты не трогаем
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = applied_base(t, url, c2)
    r, log = run_apply(t, b, url, BASE_T='/nonexistent', BUSY_UNIT='tender-radar.service')
    assert r.returncode == 0 and 'ещё не переведена' in r.stdout, (r.stdout, r.stderr, log)
    untouched(b, log, 'не root')

# 16) выпуск — архив дерева bot/, а не коммита: корневой .gitattributes не входит в подписанное дерево bot/, но
#     обычный «git archive <коммит> bot» его читает (export-ignore выбросил бы файл из выпуска при том же хеше bot/)
for name, f in (('apply.sh', 'git_root -C "$S" archive --prefix=bot/ "$sha:bot"'),
                ('update.sh', 'gc archive --prefix=bot/ "$NEW:bot"'),
                ('var.sh', 'git_root -C "$1" archive --prefix=bot/ "$2:bot"')):
    src = open(os.path.join(SYS, name), encoding='utf-8').read()
    assert f in src, name
    assert not re.search(r'archive +"\$[A-Za-z0-9_]+" +bot', src), (name, 'архив коммита с путём bot')
if HAVE_SSH:
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    w = os.path.join(t, 'work')
    git('reset', '-q', '--hard', c1, cwd=w)
    open(os.path.join(w, '.gitattributes'), 'w').write('bot/system/apply.sh export-ignore\nbot/** export-subst\n')
    git('add', '-A', cwd=w); git('commit', '-q', '-m', 'attrs', cwd=w)
    ca = git('rev-parse', 'HEAD', cwd=w)
    assert git('rev-parse', ca + ':bot', cwd=w) == git('rev-parse', c1 + ':bot', cwd=w), 'хеш bot/ тот же'
    old = os.path.join(t, 'old'); os.mkdir(old)
    run(['bash', '-c', 'git -C "$1" archive "$2" bot | tar -x -C "$3"', 'x', w, ca, old])
    assert not os.path.exists(os.path.join(old, 'bot', 'system', 'apply.sh')), 'прежний способ теряет файл'
    d = os.path.join(t, 'rel'); os.mkdir(d)
    r = bash('T="$1"; ' + PRE2 + 'extract_release "$2" "$3" "$4"', t, w, ca, d)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert os.path.isfile(os.path.join(d, 'bot', 'system', 'apply.sh')), 'файл выброшен из выпуска'
    assert open(os.path.join(d, 'bot', 'radar_bot.py')).read() == 'GOOD = 1\n'
    assert sorted(os.listdir(d)) == ['bot'], os.listdir(d)

# 17) сквозной сценарий: $BASE принадлежит radar (владелец 0 только после chown root:root $BASE), code → выпуск новой
#     версии (есть paths.py), прогона нет → один запуск apply.sh: перевод под root и var, перенос, перепроверка, метка.
#     Таймеры между переводом и перепроверкой не включаются (не мигают), в конце — включены, бот перезапущен
if HAVE_SSH:
    AMOCK_E2E = AMOCK.replace(
        'stat() { if [ "${@: -1}" = "$BASE_T" ]; then echo 0;',
        'stat() { if [ "${@: -1}" = "$BASE_T" ]; then [ -e "$TT/rootmark" ] && echo 0 || echo 1000;').replace(
        'chown() { echo "chown $*" >> "$TLOG"; }',
        'chown() { echo "chown $*" >> "$TLOG"; [ "$*" = "root:root $BASE_T" ] && touch "$TT/rootmark"; return 0; }')
    assert AMOCK_E2E.count('rootmark') == 2
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = applied_base(t, url, c2)
    os.rmdir(os.path.join(b, 'var'))
    os.makedirs(os.path.join(b, 'code', 'bot', 'radar'))
    open(os.path.join(b, 'code', 'bot', 'radar', 'paths.py'), 'w').write('')
    open(os.path.join(b, 'geocache.json'), 'w').write('{"g":1}')
    open(os.path.join(b, '.verified-v1'), 'w').close()   # метку оставил робот, пока папка была его
    r, log = run_apply(t, b, url, mock=AMOCK_E2E)
    assert r.returncode == 0, (r.stdout, r.stderr, log)
    assert 'теперь принадлежит root' in r.stdout and 'перепроверено' in r.stdout, r.stdout
    assert open(os.path.join(b, 'var', 'geocache.json')).read() == '{"g":1}'
    assert not os.path.exists(os.path.join(b, 'geocache.json'))
    assert os.path.isfile(os.path.join(b, '.verified-v1')) and not os.path.exists(os.path.join(b, '.reverify-try'))
    assert open(os.path.join(b, 'code', 'bot', 'radar_bot.py')).read() == 'GOOD = 1\n'
    assert not os.path.exists(os.path.join(b, 'venv', 'bin', 'sitecustomize.py'))
    assert 'EVIL-VENV' not in log and log.count('new-venv-pip -m pip install -q -r') == 1, log
    assert os.path.isfile(os.path.join(t, 'units', 'tender-radar.service'))
    lines = log.split('\n')
    i_root = lines.index('chown root:root ' + b)
    i_pip = [i for i, x in enumerate(lines) if 'new-venv-pip' in x][0]
    enable = 'systemctl enable --now tender-radar.timer tender-radar-poll.timer tender-radar-kontur.timer tender-radar-daily.timer'
    stops = [i for i, x in enumerate(lines) if x.startswith('systemctl stop ')]
    assert stops and stops[0] < i_root < i_pip, log
    assert enable not in lines[stops[0]:i_pip], ('таймеры включены до перепроверки', log)
    assert enable in lines[i_pip:] and 'systemctl restart tender-radar-tg.service' in lines[i_pip:], log
    # второй запуск: всё сделано — ни остановки, ни pip
    r, log = run_apply(t, b, url, mock=AMOCK_E2E)
    assert r.returncode == 0 and 'systemctl stop' not in log and 'pip' not in log, (r.stdout, log)

# 18) update.sh целиком (git настоящий, apply.sh выпуска — заглушка с журналом): пока $BASE не под root, git от root в src
#     не запускается и новые версии не выпускаются — только apply.sh; «Применено (повтор)» — только если apply.sh
#     что-то довёл (появилась метка перепроверки)
UMOCK = r"""
flock() { :; }
stat() { if [ "${@: -1}" = "$BASE_T" ]; then echo "${BASE_UID:-0}"; elif [ "${@: -1}" = "$BASE_T/var" ]; then echo radar; else command stat "$@"; fi; }
systemctl() { echo "systemctl $*" >> "$TLOG"; }
git() { echo "git $*" >> "$TLOG"; command git "$@"; }
export -f flock stat systemctl git
"""


def run_update(t, b, gh, **kw):
    sd = os.path.join(t, 'usys'); os.makedirs(sd, exist_ok=True)
    for n in ('update.sh', 'var.sh'):
        src = open(os.path.join(SYS, n), encoding='utf-8').read().replace('BASE=/opt/tender-radar', 'BASE=' + b) \
            .replace('/etc/tender-radar.env', os.path.join(t, 'etc.env')).replace('/etc/tender-radar', os.path.join(t, 'etc'))
        open(os.path.join(sd, n), 'w', encoding='utf-8').write(src)
    os.makedirs(os.path.join(t, 'etc'), exist_ok=True)
    shutil.copy(os.path.join(t, 'allowed_signers'), os.path.join(t, 'etc', 'allowed_signers'))
    open(os.path.join(t, 'etc.env'), 'w').write('RADAR_REPO=x/y\n')
    log = os.path.join(t, 'ulog'); open(log, 'w').close()
    env = {**GENV, 'TLOG': log, 'TT': t, 'BASE_T': b, 'GIT_CONFIG_COUNT': '1',
           'GIT_CONFIG_KEY_0': 'url.%s.insteadOf' % gh, 'GIT_CONFIG_VALUE_0': 'https://github.com/x/y.git', **kw}
    r = bash(UMOCK + '\nbash "$1"', os.path.join(sd, 'update.sh'), env=env)
    return r, open(log).read()


if HAVE_SSH:
    def upd_base(t, url, released):
        b = base_with_src(t, url, released)
        os.mkdir(os.path.join(b, 'var'))
        ap_ = os.path.join(b, 'code', 'bot', 'system', 'apply.sh')
        os.makedirs(os.path.dirname(ap_), exist_ok=True)
        open(ap_, 'w').write('echo "APPLY" >> "$TLOG"; [ -n "${MAKE_MARK:-}" ] && : > "$BASE_T/.verified-v1"; exit 0\n')
        return b

    # $BASE принадлежит radar, на GitHub новая версия: только apply.sh, без git и без выпуска
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    b = upd_base(t, url, c1)
    r, log = run_update(t, b, url, BASE_UID='1000')
    assert r.returncode == 0, (r.stdout, r.stderr, log)
    assert log.split('\n').count('APPLY') == 1 and 'git ' not in log, log
    assert open(os.path.join(b, 'released')).read() == c1 and os.readlink(os.path.join(b, 'code')).endswith(c1)
    assert 'Применено' not in r.stdout, r.stdout

    # $BASE root, метки нет, клон чистый, код не менялся: apply.sh повторяется; ничего не довёл — молча
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
    git('-C', os.path.join(t, 'gh.git'), 'update-ref', 'refs/heads/main', c2)
    b = upd_base(t, url, c1)
    r, log = run_update(t, b, url)
    assert r.returncode == 0 and 'APPLY' in log and 'git ' in log, (r.stdout, r.stderr, log)
    assert 'Применено' not in r.stdout, r.stdout
    # apply.sh довёл перепроверку (появилась метка) — сообщение есть
    r, log = run_update(t, b, url, MAKE_MARK='1')
    assert r.returncode == 0 and 'Применено (повтор)' in r.stdout, (r.stdout, r.stderr, log)
    # всё сделано — apply.sh не запускается
    r, log = run_update(t, b, url)
    assert r.returncode == 0 and 'APPLY' not in log and r.stdout == '', (r.stdout, log)

ins = open(INS, encoding='utf-8').read()
assert 'bash "$BASE/repo/bot/system/apply.sh"' not in ins and '"$BASE/repo/bot/requirements.txt"' not in ins
assert 'git -C "$BASE/repo"' not in ins
print('test_var_sh: OK')
