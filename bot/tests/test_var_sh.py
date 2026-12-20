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
assert '= "$CUR" ] && base_secured "$BASE" && [ -f "$BASE/$VERIFIED_MARK" ] && exit 0' in up, 'повтор apply.sh, пока перенос не доведён'
assert '/var.sh"' in up
ins = open(os.path.join(HERE, '..', 'install.sh'), encoding='utf-8').read()
assert 'chown -R radar:radar "$BASE"\n' not in ins
assert '-C "$BASE/code" rev-parse' not in ins and 'cat "$BASE/released"' in ins


# ---------------- #29: перепроверка src/releases/venv при переводе $BASE под root; install.sh не запускает код из repo
import shutil, zlib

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
    for n in ('venv.new', 'venv.old', 'req.hash', 'code.new', 'src.new', 'src.bad'):
        assert not os.path.lexists(os.path.join(b, n)), n
    assert open(os.path.join(b, 'venv', 'bin', 'pip')).readline().strip() == '#!%s/venv/bin/python' % b
    assert 'venv.new' not in open(os.path.join(b, 'venv', 'pyvenv.cfg')).read()
    assert os.path.isfile(os.path.join(b, '.verified-v1'))
    log = open(os.path.join(t, 'log')).read()
    assert 'pip -m pip install -q -r %s/releases/%s/bot/requirements.txt' % (b, sha) in log, log
    assert 'chown -R root:root %s/releases/%s' % (b, sha) in log and 'chown -R root:root %s/venv.new' % b in log, log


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
else:
    print('test_var_sh: нет ssh-keygen — проверки #29 с подписью пропущены')

# 12) метку перепроверки, оставленную роботом до перевода $BASE под root, secure_base удаляет
r, t, b = sh(': > "$B/.verified-v1"; secure_base "$B"')
assert r.returncode == 0 and not os.path.exists(os.path.join(b, '.verified-v1')), (r.stdout, r.stderr)

# 13) apply.sh / update.sh: место и условия перепроверки
ap = open(os.path.join(SYS, 'apply.sh'), encoding='utf-8').read()
i_rel, i_rv, i_req = ap.index('release "$FIRST"'), ap.index('reverify_base "$BASE"'), ap.index('REQ=$(sha256sum')
assert i_rel < i_rv < i_req, 'перепроверка — после выпуска и до зависимостей Python'
blk = ap[ap.index('# --- перепроверка'):i_req]
assert 'radar_busy "$RUN_UNITS"' in blk and '[ ! -f "$BASE/$VERIFIED_MARK" ]' in blk and 'base_secured "$BASE"' in blk
assert 'exit 1' in blk
up = open(os.path.join(SYS, 'update.sh'), encoding='utf-8').read()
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
stat() { if [ "${@: -1}" = "$BASE_T" ]; then [ -e "$TMARK" ] && echo 0 || echo 1000; else command stat "$@"; fi; }
sudo() { local as=root; while [ "${1#-}" != "$1" ]; do [ "$1" = -u ] && { as=$2; shift; }; shift; done
  SUDO_AS=$as "$@"; }
git() { echo "git ${SUDO_AS:-root} $* ${GIT_CONFIG_KEY_0:-}" >> "$TLOG"; local a=() x
  for x in "$@"; do [[ "$x" == https://github.com/* ]] && x="$TGH"; a+=("$x"); done
  GIT_CONFIG_COUNT= GIT_CONFIG_KEY_0= GIT_CONFIG_VALUE_0= command git "${a[@]}"; }
python3() { echo "python3 $*" >> "$TLOG"; mkdir -p "$3/bin"
  printf '#!/bin/sh\necho "venv-python $*" >> "%s"\n' "$TLOG" > "$3/bin/python"; chmod +x "$3/bin/python"; }
export -f apt-get useradd flock id chown install stat sudo git python3
"""


def run_install(t, b, gh):
    src = open(INS, encoding='utf-8').read().replace('BASE=/opt/tender-radar', 'BASE=' + b) \
        .replace('ENVF=/etc/tender-radar.env', 'ENVF=' + os.path.join(t, 'env'))
    f = os.path.join(t, 'install.sh')
    open(f, 'w').write(src)
    open(os.path.join(t, 'env'), 'w').write('GITHUB_TOKEN=x\nTELEGRAM_CHAT_ID=1\n')
    log = os.path.join(t, 'ilog')
    open(log, 'w').close()
    env = {**GENV, 'TLOG': log, 'TGH': gh, 'BASE_T': b, 'TMARK': os.path.join(t, 'rootmark')}
    r = bash(MOCK + '\nbash "$1"', f, env=env)
    return r, open(log).read()


if HAVE_SSH:
    # повторный запуск: установка есть (code → releases, src), repo — папка робота с подменённым apply.sh
    t = tempfile.mkdtemp()
    url, signers, c1, c2, c3 = make_github(t)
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

ins = open(INS, encoding='utf-8').read()
assert 'bash "$BASE/repo/bot/system/apply.sh"' not in ins and '"$BASE/repo/bot/requirements.txt"' not in ins
assert 'git -C "$BASE/repo"' not in ins
print('test_var_sh: OK')
