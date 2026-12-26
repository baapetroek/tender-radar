#!/usr/bin/env python3
"""Смена пароля сайта (#18). Запуск на сервере (от root):

    sudo /opt/tender-radar/venv/bin/python /opt/tender-radar/code/bot/rekey.py            # смена пароля
    sudo /opt/tender-radar/venv/bin/python /opt/tender-radar/code/bot/rekey.py --dry-run  # только проверка

Что делает:
 1. Старый пароль берёт из /etc/tender-radar.env (RADAR_PASSWORD), новый спрашивает дважды (символы не видны).
 2. Берёт блокировку автообновления, затем останавливает расписание робота и службу Telegram-бота (ретранслятор).
 3. Читает свежий main через GitHub API, расшифровывает старым паролем 5 файлов сайта
    (data, archive, found, state, templates) и файлы протоколов protocols/*.enc.json (по одному, не держа все в памяти;
    если protocols/ больше 300 МБ — отказ ещё до остановки служб); если хоть один не открылся — ничего не меняет.
 4. Шифрует их новым паролем и НОВОЙ общей солью (по соли сайт и ретранслятор узнают о смене)
    и выкладывает одним коммитом; main переставляется только «вперёд» (если за это время кто-то записал
    файл — всё повторяется со свежими данными).
 5. Только после успешной записи на GitHub атомарно меняет строку RADAR_PASSWORD в /etc/tender-radar.env.
 6. Запускает службы обратно: бот перечитает пароль и соль и сам выложит новый ключ ретранслятора.
Пароли не печатаются, не пишутся в журнал и во временные файлы (кроме самого /etc/tender-radar.env).
Другие зашифрованные файлы (vault.enc.json, dev.enc.json, vault-access.json) — на других паролях, их не трогаем.
"""
import os, sys

BASE = '/opt/tender-radar'
VENV_PY = BASE + '/venv/bin/python'
try:
    import requests  # noqa: F401
    import cryptography  # noqa: F401
except ImportError:  # системный python3 без зависимостей — перезапуск в окружении робота
    if os.path.exists(VENV_PY) and os.path.realpath(sys.executable) != os.path.realpath(VENV_PY):
        os.execv(VENV_PY, [VENV_PY, os.path.realpath(__file__)] + sys.argv[1:])
    raise

import argparse, base64, fcntl, getpass, json, re, signal, subprocess, tempfile, time
import requests
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from radar.crypto import ITER, decrypt_obj, encrypt_obj

ENVF = '/etc/tender-radar.env'
LOCK = BASE + '/update.lock'
GH_API = 'https://api.github.com'
FILES = ('data.enc.json', 'archive.enc.json', 'found.enc.json', 'state.enc.json', 'templates.enc.json')
PROTO_DIR = 'protocols'  # файлы протоколов (робот, radar_bot.ProtoStore) — на пароле и соли сайта, перешифровываются вместе
PROTO_LIMIT = 300 * 1024 * 1024  # больше — отказ до начала (файлы перешифровываются по одному, но время и квота API растут)
MSG = 'Смена пароля сайта (#18)'
TIMERS = ('tender-radar.timer', 'tender-radar-poll.timer', 'tender-radar-kontur.timer', 'tender-radar-daily.timer')
RUNS = ('tender-radar.service', 'tender-radar-poll.service', 'tender-radar-kontur.service', 'tender-radar-daily.service')   # прогоны робота (oneshot)
TG = 'tender-radar-tg.service'
MIN_LEN = 12
# Строка KEY=VALUE читается и systemd (EnvironmentFile), и bash (set -a; . файл): пробелы, кавычки, \, $, `, ;, &, |,
# <, >, (, ), ~ в значении без кавычек ломают разбор или выполняются как команды. Разрешаем только безопасные символы.
SAFE_PW = re.compile(r'^[A-Za-z0-9А-Яа-яЁё!#%*+,\-./:=?@^_\[\]{}]+$')
LOCK_WAIT = 15 * 60  # автообновление может идти до 15 минут (TimeoutStartSec службы)
ATTEMPTS = 4
RECHECK_DELAY = 10  # повторная проверка соли после «старой соли» (таймаут мог примениться позже)


class Abort(Exception):
    """Остановка без изменений (сообщение — пользователю)."""


# ------------------------------------------------------------------ /etc/tender-radar.env
def read_env(path):
    """(строки файла с переводами строк, словарь значений). Значения в кавычках раскрываются, как у systemd/bash."""
    with open(path, encoding='utf-8') as fh:
        lines = fh.readlines()
    vals = {}
    for ln in lines:
        s = ln.rstrip('\r\n')
        if not s or s.lstrip().startswith('#') or '=' not in s:
            continue
        k, v = s.split('=', 1)
        if len(v) >= 2 and v[0] == v[-1] and v[0] in '\'"':
            v = v[1:-1]
        vals[k.strip()] = v
    return lines, vals


def replace_line(lines, key, value):
    """Те же строки, но key=… заменено на key=value (все вхождения); если ключа не было — добавлено в конец."""
    out, done = [], False
    for ln in lines:
        if ln.split('=', 1)[0].strip() == key and '=' in ln:
            nl = ln[len(ln.rstrip('\r\n')):] or '\n'
            out.append(f'{key}={value}{nl}')
            done = True
        else:
            out.append(ln)
    if not done:
        if out and not out[-1].endswith('\n'):
            out[-1] += '\n'
        out.append(f'{key}={value}\n')
    return out


def prepare_env(path, lines, new_pw):
    """Временный файл рядом с env (та же папка → os.replace атомарен), права 600, владелец root. Возвращает путь."""
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(path) + '.', dir=d)  # mkstemp: права 600
    try:
        os.fchmod(fd, 0o600)
        if os.geteuid() == 0:
            os.fchown(fd, 0, 0)
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.writelines(replace_line(lines, 'RADAR_PASSWORD', new_pw))
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return tmp


def commit_env(tmp, path):
    os.replace(tmp, path)
    try:
        dfd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def check_new_pw(new, again, old):
    if new != again:
        return 'Пароли не совпадают'
    if len(new) < MIN_LEN:
        return f'Слишком короткий пароль: нужно не меньше {MIN_LEN} символов'
    if new == old:
        return 'Новый пароль совпадает со старым'
    if not SAFE_PW.match(new):
        return ('Недопустимые символы. Можно: буквы (латиница, кириллица), цифры и ! # % * + , - . / : = ? @ ^ _ [ ] { } '
                '(без пробелов, кавычек, \\ $ ` ; & | < > ( ) ~)')
    return None


def ask_new_pw(old, tries=3):
    for _ in range(tries):
        new = getpass.getpass('Новый пароль сайта (символы не отображаются): ')
        again = getpass.getpass('Повторите новый пароль: ')
        err = check_new_pw(new, again, old)
        if not err:
            return new
        print(err)
    raise Abort('Новый пароль не задан — ничего не изменено')


# ------------------------------------------------------------------ службы
def systemctl(*args):
    return subprocess.run(['systemctl', *args], capture_output=True, text=True)


BUSY = ('activating', 'active', 'deactivating', 'reloading')  # oneshot-прогон во время работы — activating


def unit_state(unit):
    """ActiveState юнита (у oneshot-службы во время прогона — activating; is-active --quiet его не видит)."""
    r = systemctl('show', '-p', 'ActiveState', '--value', unit)
    st = (r.stdout or '').strip()
    if r.returncode != 0 or not st:  # состояние неизвестно — не считаем «свободно»
        raise Abort(f'Не удалось узнать состояние {unit} (systemctl show) — смена отменена, ничего не изменено')
    return st


def is_busy(unit):
    return unit_state(unit) in BUSY


def is_enabled(unit):
    return systemctl('is-enabled', '--quiet', unit).returncode == 0


def take_lock(path, wait=LOCK_WAIT):
    """Блокировка автообновления (та же, что у update.sh: flock на update.lock). Ждём, если обновление идёт."""
    fh = open(path, 'a')
    end = time.time() + wait
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except BlockingIOError:
            if time.time() > end:
                fh.close()
                raise Abort('Идёт автообновление робота — повторите через несколько минут. Ничего не изменено')
            time.sleep(2)


# ------------------------------------------------------------------ GitHub (Git Data API: один коммит, main — только вперёд)
class GitHub:
    def __init__(self, slug, token, http=requests):
        self.slug, self.http = slug, http
        self.h = {'Authorization': 'Bearer ' + token, 'X-GitHub-Api-Version': '2022-11-28', 'Accept': 'application/vnd.github+json'}

    def _u(self, p):
        return f'{GH_API}/repos/{self.slug}/{p}'

    def _ok(self, r, what):
        if r.status_code >= 300:
            raise RuntimeError(f'GitHub: {what}: HTTP {r.status_code}')
        return r.json()

    def head(self):
        return self._ok(self.http.get(self._u('git/ref/heads/main'), headers=self.h, timeout=30), 'чтение main')['object']['sha']

    def read(self, path, ref):
        r = self.http.get(self._u('contents/' + path), headers={**self.h, 'Accept': 'application/vnd.github.raw+json'},
                          params={'ref': ref}, timeout=120)
        if r.status_code == 404:
            return None
        if r.status_code >= 300:
            raise RuntimeError(f'GitHub: чтение {path}: HTTP {r.status_code}')
        return r.content

    def list(self, path, ref):
        """{имя: размер в байтах} файлов в папке репозитория (пусто, если папки нет)."""
        r = self.http.get(self._u('contents/' + path), headers=self.h, params={'ref': ref}, timeout=60)
        if r.status_code == 404:
            return {}
        j = self._ok(r, 'список ' + path)
        if not isinstance(j, list):
            raise RuntimeError(f'GitHub: {path} — не папка')
        if len(j) >= 1000:  # больше 1000 GitHub в этом запросе не отдаёт — часть файлов осталась бы на старом пароле
            raise RuntimeError(f'GitHub: в {path} 1000 файлов и больше — перешифровка этим способом не поддерживается')
        return {x['name']: int(x.get('size') or 0) for x in j if x.get('type') == 'file'}

    def blob(self, data):
        """Записать blob (содержимое файла) заранее — для коммита по одному файлу, не держа все в памяти. Возвращает sha."""
        return self._ok(self.http.post(self._u('git/blobs'), headers=self.h, timeout=120,
                                       json={'content': base64.b64encode(data).decode(), 'encoding': 'base64'}), 'запись файла')['sha']

    def commit(self, base, files, msg, blobs=None):
        """Коммит поверх base с заменой файлов {путь: bytes} и {путь: sha уже записанного blob} (blobs).
        Возвращает sha коммита (main не двигает)."""
        tree = self._ok(self.http.get(self._u('git/commits/' + base), headers=self.h, timeout=30), 'чтение коммита')['tree']['sha']
        items = [{'path': path, 'mode': '100644', 'type': 'blob', 'sha': sha} for path, sha in (blobs or {}).items()]
        for path, data in files.items():
            b = self._ok(self.http.post(self._u('git/blobs'), headers=self.h, timeout=120,
                                        json={'content': base64.b64encode(data).decode(), 'encoding': 'base64'}), 'запись ' + path)
            items.append({'path': path, 'mode': '100644', 'type': 'blob', 'sha': b['sha']})
        t = self._ok(self.http.post(self._u('git/trees'), headers=self.h, timeout=60, json={'base_tree': tree, 'tree': items}), 'дерево')
        c = self._ok(self.http.post(self._u('git/commits'), headers=self.h, timeout=60, json={
            'message': msg, 'tree': t['sha'], 'parents': [base],
            'author': {'name': 'tender-radar-bot', 'email': '369544106+baapetroek@users.noreply.github.com'}}), 'коммит')
        return c['sha']

    def move_main(self, sha):
        """True — main указывает на sha; False — main ушёл вперёд (кто-то записал), нужно повторить."""
        r = self.http.patch(self._u('git/refs/heads/main'), headers=self.h, timeout=60, json={'sha': sha, 'force': False})
        if r.status_code < 300:
            return True
        if r.status_code in (409, 422):
            return False
        raise RuntimeError(f'GitHub: перенос main: HTTP {r.status_code}')


# ------------------------------------------------------------------ перешифровка
def decrypt_all(gh, ref, pw, salts=None):
    """{имя: расшифрованный объект} для файлов, которые есть в ref (salts — сюда соли файлов). Любой сбой — Abort."""
    out = {}
    for name in FILES:
        obj = _decrypt_one(gh, name, ref, pw, salts)
        if obj is not None:
            out[name] = obj
    if 'data.enc.json' not in out:
        raise Abort('На GitHub нет data.enc.json — ничего не изменено')
    return out


def _decrypt_one(gh, name, ref, pw, salts=None):
    raw = gh.read(name, ref)
    if raw is None:
        return None
    try:
        E = json.loads(raw)
        obj = decrypt_obj(E, pw)
        if salts is not None:
            salts[name] = E['salt']
        return obj
    except Exception:
        raise Abort(f'{name} не расшифровывается текущим паролем из {ENVF} — ничего не изменено')


def proto_list(gh, ref):
    """Пути файлов протоколов в ref. Общий объём больше PROTO_LIMIT — Abort (до остановки служб и любых записей)."""
    sizes = {n: sz for n, sz in gh.list(PROTO_DIR, ref).items() if n.endswith('.enc.json')}
    total = sum(sizes.values())
    if total > PROTO_LIMIT:
        raise Abort(f'Файлы протоколов ({PROTO_DIR}/) занимают {total / 1048576:.0f} МБ — больше {PROTO_LIMIT // 1048576} МБ: '
                    f'перешифровка займёт слишком долго. Ничего не изменено. Сообщите разработчику (нужно почистить {PROTO_DIR}/)')
    return [PROTO_DIR + '/' + n for n in sorted(sizes)]


def rekey_protos(gh, ref, names, old_pw, new_pw, salt, upload=True):
    """Перешифровать файлы протоколов по одному (в памяти — один файл): прочитать, расшифровать старым паролем,
    зашифровать новым, проверить; upload — сразу записать blob на GitHub. Возвращает {путь: sha blob} (без upload — {путь: None}).
    Любой сбой — Abort; записанные до сбоя blob ни на что не ссылаются (коммита нет) — ничего не изменено."""
    out = {}
    for name in names:
        obj = _decrypt_one(gh, name, ref, old_pw)
        if obj is None:
            continue
        data = encrypt_all({name: obj}, new_pw, salt)[name]
        del obj
        out[name] = gh.blob(data) if upload else None
    return out


def encrypt_all(objs, pw, salt):
    out = {}
    for name, obj in objs.items():
        E = encrypt_obj(obj, pw, salt)
        if decrypt_obj(E, pw) != obj:  # самопроверка до отправки
            raise Abort(f'Самопроверка шифрования {name} не прошла — ничего не изменено')
        out[name] = json.dumps(E).encode()
    return out


class Unknown(Abort):
    """Ответ GitHub потерян, и проверить не удалось: неизвестно, прошла ли смена. args: (текст, sha, новая соль, старая соль)."""


def salt_verdict(gh, new_salt, old_salt):
    """После сбоя переноса main: соль data.enc.json на текущем main. Новая (случайная, её больше никто записать не мог) —
    смена прошла (True); старая — не прошла (False); сбой чтения или чужая соль — None (неизвестно)."""
    try:
        raw = gh.read('data.enc.json', gh.head())
        cur = json.loads(raw)['salt']
    except Exception:
        return None
    return True if cur == new_salt else False if cur == old_salt else None


def rekey_remote(gh, old_pw, new_pw, salt, on_moved, attempts=ATTEMPTS):
    """Перешифровать файлы на GitHub одним коммитом. После переноса main сразу вызывает on_moved(sha)
    (запись env) — Ctrl+C на это время отключён. Возвращает (sha коммита, список файлов) или бросает Abort/Unknown."""
    for i in range(attempts):
        base = gh.head()
        salts = {}
        files = encrypt_all(decrypt_all(gh, base, old_pw, salts), new_pw, salt)
        blobs = rekey_protos(gh, base, proto_list(gh, base), old_pw, new_pw, salt)  # по одному, сразу на GitHub
        new_b64, old_b64 = base64.b64encode(salt).decode(), salts['data.enc.json']
        new = gh.commit(base, files, MSG, blobs=blobs)
        print('Отправляю на GitHub и меняю пароль на сервере — не прерывайте (Ctrl+C на несколько секунд отключён)…')
        prev = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            try:
                moved = gh.move_main(new)
            except Exception as e:  # ответ мог потеряться, а main уже переставлен (и даже ушёл дальше)
                v = salt_verdict(gh, new_b64, old_b64)
                if v is False:  # запрос мог примениться на GitHub позже проверки (таймаут) — ещё раз через 10 с
                    time.sleep(RECHECK_DELAY)
                    v = salt_verdict(gh, new_b64, old_b64)
                if v is None:
                    raise Unknown(f'Неизвестно, прошла ли смена на GitHub: ответ потерян ({str(e)[:120]}), '
                                  f'проверить соль data.enc.json не удалось', new, new_b64, old_b64)
                if not v:
                    raise Abort(f'GitHub не принял изменения ({str(e)[:120]}) — пароль не сменён, ничего не изменено')
                moved = True
            if moved:
                on_moved(new)
                return new, sorted(list(files) + list(blobs))
        finally:
            signal.signal(signal.SIGINT, prev)
        print(f'   за это время на GitHub появились новые записи — повторяю со свежими данными ({i + 2}/{attempts})')
        time.sleep(2 + 3 * i)
    raise Abort('GitHub всё время менялся во время смены — пароль не сменён, ничего не изменено. Повторите позже')


# ------------------------------------------------------------------ главная
DONE = ('Подождите 2–3 минуты, пока обновится сайт (GitHub Pages), затем на сайте нажмите «Выйти» и войдите '
        'с новым паролем; ключ ретранслятора обновится сам в течение минуты.')


def run(dry_run=False, envf=ENVF, lock=LOCK, gh=None, salt=None):
    if os.geteuid() != 0:
        raise Abort('Запустите через sudo (нужен доступ к /etc/tender-radar.env и службам)')
    lines, env = read_env(envf)
    old = env.get('RADAR_PASSWORD', '')
    if not old:
        raise Abort(f'В {envf} нет RADAR_PASSWORD')
    if gh is None:
        if not env.get('GITHUB_TOKEN'):
            raise Abort(f'В {envf} нет GITHUB_TOKEN')
        gh = GitHub(env.get('RADAR_REPO') or 'baapetroek/tender-radar', env['GITHUB_TOKEN'])

    proto_list(gh, 'main')  # объём protocols/ — до остановки служб и вопроса о пароле: при превышении отказ сразу
    if dry_run:
        base = gh.head()
        protos = proto_list(gh, base)
        objs = decrypt_all(gh, base, old)
        encrypt_all(objs, os.urandom(18).hex(), os.urandom(16))  # проверка шифрования (пароль-пустышка, в памяти)
        np = len(rekey_protos(gh, base, protos, old, os.urandom(18).hex(), os.urandom(16), upload=False))
        os.unlink(prepare_env(envf, lines, 'x' * MIN_LEN))       # в /etc можно создать файл с правами 600
        main_ = sorted(objs)
        print(f'Проверка пройдена: текущий пароль открывает {len(main_)} файла(ов): {", ".join(main_)}'
              f'{f" и файлы протоколов ({np})" if np else ""}.')
        print('Пароль не менялся, на GitHub ничего не отправлено, службы не останавливались.')
        return 0

    new = ask_new_pw(old)
    salt = salt or os.urandom(16)
    lk, tmp, was, tg_back = None, None, {}, False
    hold = False  # исход неясен или env не заменён: робот и бот остаются остановленными (старым паролем не писать)
    # обрыв SSH (SIGHUP) или kill не должны прервать смену на полпути и оставить службы остановленными
    saved = {sg: signal.signal(sg, signal.SIG_IGN) for sg in (signal.SIGHUP, signal.SIGTERM)}
    try:
        # сначала блокировка автообновления: иначе apply.sh внутри идущего update.sh включит таймеры обратно
        lk = take_lock(lock)
        print('Останавливаю расписание робота и бота Telegram на время смены…')
        was = {u: is_busy(u) for u in TIMERS}
        tg_back = is_enabled(TG) or is_busy(TG)  # в auto-restart бот — activating, его тоже вернуть
        for u in TIMERS:
            systemctl('stop', u)
        busy = [u for u in RUNS if is_busy(u)]
        if busy:
            raise Abort('Сейчас идёт прогон робота — повторите после его окончания (journalctl -u tender-radar -f). Ничего не изменено')
        systemctl('stop', TG)
        def back_cmd():
            return ' '.join([u for u in TIMERS if was.get(u)] + ([TG] if tg_back else [])) or TG

        tmp = prepare_env(envf, lines, new)  # заранее: после записи на GitHub останется только переименовать
        print(f'Новый {envf} подготовлен во временном файле {tmp} (удалится сам).')

        def on_moved(sha):
            nonlocal tmp, hold
            try:
                commit_env(tmp, envf)
            except Exception as e:  # данные уже на новом пароле: временный файл с готовым env не удаляем
                keep, tmp, hold = tmp, None, True
                raise Abort(f'ВНИМАНИЕ: файлы на GitHub уже на новом пароле ({sha[:7]}), но {envf} не заменён ({e}). '
                            f'Выполните: sudo mv {keep} {envf} && sudo systemctl start {back_cmd()}')
            tmp = None
        try:
            sha, files = rekey_remote(gh, old, new, salt, on_moved)
        except Unknown as e:
            keep, tmp, hold = tmp, None, True
            sha, nsalt, osalt = e.args[1], e.args[2], e.args[3]
            slug = getattr(gh, 'slug', None) or env.get('RADAR_REPO') or 'baapetroek/tender-radar'
            raise Abort(f'{e.args[0]}. Проверьте соль data.enc.json на GitHub (соль не секрет):\n'
                        f"  curl -fsSL -H 'Accept: application/vnd.github.raw+json' "
                        f"'https://api.github.com/repos/{slug}/contents/data.enc.json?ref=main' | "
                        f"python3 -c 'import json,sys;print(json.load(sys.stdin)[\"salt\"][:8])'\n"
                        f'  выведено {nsalt[:8]} (новая соль, коммит {sha[:7]}) — смена прошла: '
                        f'sudo mv {keep} {envf} && sudo systemctl start {back_cmd()}\n'
                        f'  выведено {osalt[:8]} (старая соль) — смена не прошла, пароль прежний: '
                        f'sudo rm {keep} && sudo systemctl start {back_cmd()}\n'
                        f'  другое или ошибка — повторите проверку через минуту')
        print(f'Готово: {len(files)} файла(ов) перешифрованы новым паролем с новой солью и отправлены на GitHub '
              f'одним коммитом ({sha[:7]}); пароль в {envf} заменён.')
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        if hold:  # робот со старым паролем не должен писать поверх новых данных — запуск вручную после проверки
            print('Робот и бот Telegram оставлены остановленными до выполнения команд выше.')
        else:
            for u in TIMERS:
                if was.get(u):
                    systemctl('start', u)
            if tg_back:
                systemctl('start', TG)  # бот перечитает /etc/tender-radar.env и соль data.enc.json
        if lk:
            lk.close()
        for sg, h in saved.items():
            signal.signal(sg, h)
    print(DONE)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description='Смена пароля сайта «Тендерный радар»')
    ap.add_argument('--dry-run', action='store_true', help='только проверить, что текущий пароль открывает все файлы')
    a = ap.parse_args(argv)
    try:
        return run(dry_run=a.dry_run)
    except Abort as e:
        print(str(e))
        return 1
    except (requests.RequestException, RuntimeError) as e:
        print(f'Ошибка связи с GitHub: {str(e)[:200]} — пароль не сменён')
        return 1
    except KeyboardInterrupt:
        print('\nПрервано. Если отправка на GitHub не успела пройти — пароль прежний')
        return 1


if __name__ == '__main__':
    sys.exit(main())
