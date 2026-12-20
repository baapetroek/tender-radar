"""Прохождение «Проверки браузера» Anubis (zakupki.gov.ru и другие сайты с Anubis).

Робот делает то же, что JavaScript страницы в браузере: находит nonce, при котором
SHA-256(randomData + nonce) начинается с нужного числа нулей, и отправляет ответ на
/.within.website/x/cmd/anubis/api/pass-challenge. Сайт ставит cookie на несколько дней;
cookie сохраняется в RADAR_VAR/anubis-cookies.json (по умолчанию RADAR_BASE/var), чтобы не решать проверку на каждом прогоне.
Ссылки-ловушки (honeypot) со страницы не открываются. Разрешено пользователем 16.12.2026."""
import hashlib, json, logging, os, re, tempfile, threading, time
from urllib.parse import urlsplit
from . import paths

log = logging.getLogger('radar')

_CHAL = re.compile(r'<script id="anubis_challenge" type="application/json">(.*?)</script>', re.S)
_PREFIX = re.compile(r'<script id="anubis_base_prefix" type="application/json">(.*?)</script>', re.S)
MAX_SECONDS = 240


def is_challenge(text):
    return bool(text) and 'id="anubis_challenge"' in text


def _cookie_file(read=False):
    return paths.read_path('anubis-cookies.json') if read else paths.path('anubis-cookies.json')


def load(s):
    """Подставить в сессию сохранённые cookie прошлых проверок."""
    try:
        with open(_cookie_file(read=True), encoding='utf-8') as f:
            for c in json.load(f):
                if c.get('expires') and c['expires'] < time.time():
                    continue
                s.cookies.set(c['name'], c['value'], domain=c['domain'], path=c.get('path') or '/', expires=c.get('expires'))
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning('Cookie проверки браузера не прочитаны: %s', e)


_save_lock = threading.Lock()  # площадки опрашиваются параллельно: файл cookie пишет один поток за раз


def save(s, host):
    """Сохранить cookie сайта host (вместе с прежними cookie других сайтов)."""
    with _save_lock:
        _save(s, host)


def _save(s, host):
    host = host.split(':')[0].lstrip('.')
    old = []
    try:
        with open(_cookie_file(read=True), encoding='utf-8') as f:
            old = [c for c in json.load(f) if not host.endswith(c['domain'].lstrip('.'))]
    except Exception:
        pass
    keep = old + [dict(name=c.name, value=c.value, domain=c.domain, path=c.path, expires=c.expires)
                  for c in s.cookies if host.endswith(c.domain.lstrip('.'))]
    tmp = None
    try:
        path = _cookie_file()
        # уникальное имя: тот же файл пишет и бот (другой процесс)
        fd, tmp = tempfile.mkstemp(prefix='.anubis-cookies.', suffix='.tmp', dir=os.path.dirname(path) or '.')
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(keep, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        tmp = None
    except Exception as e:
        log.warning('Cookie проверки браузера не сохранены: %s', e)
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def pow_solve(data, difficulty, limit=MAX_SECONDS):
    """Возвращает (nonce, hex-хеш) или None, если не уложились в limit секунд."""
    zero_bytes, odd = difficulty // 2, difficulty % 2 == 1
    want = bytes(zero_bytes)
    base = hashlib.sha256(data.encode())
    t_end = time.time() + limit
    nonce = 0
    while True:
        for _ in range(100_000):
            h = base.copy()
            h.update(str(nonce).encode())
            d = h.digest()
            if d[:zero_bytes] == want and (not odd or d[zero_bytes] >> 4 == 0):
                return nonce, d.hex()
            nonce += 1
        if time.time() > t_end:
            return None


def solve(s, resp, timeout=40):
    """Пройти проверку по странице resp. Возвращает (успех, пояснение для журнала)."""
    m = _CHAL.search(resp.text)
    if not m:
        return False, 'нет данных проверки на странице'
    try:
        info = json.loads(m.group(1))
        ch = info['challenge']
        rules = info.get('rules') or {}
        method = ch.get('method') or rules.get('algorithm') or 'fast'
        difficulty = int(ch.get('difficulty') or rules.get('difficulty') or 0)
        cid, data = ch['id'], ch['randomData']
    except Exception as e:
        return False, f'не разобраны данные проверки: {e}'
    prefix = ''
    mp = _PREFIX.search(resp.text)
    if mp:
        try:
            prefix = (json.loads(mp.group(1)) or '').rstrip('/')
        except Exception:
            pass
    sp = urlsplit(resp.url)
    api = f'{sp.scheme}://{sp.netloc}{prefix}/.within.website/x/cmd/anubis/api/pass-challenge'
    t0 = time.time()
    if method in ('fast', 'slow'):
        if difficulty > 8:
            return False, f'слишком высокая сложность {difficulty}'
        res = pow_solve(data, difficulty)
        if not res:
            return False, f'не решено за {MAX_SECONDS} с (сложность {difficulty})'
        nonce, digest = res
        params = {'id': cid, 'response': digest, 'nonce': str(nonce), 'redir': resp.url,
                  'elapsedTime': str(int((time.time() - t0) * 1000))}
    elif method == 'metarefresh':
        time.sleep(difficulty * 0.8 + 1)
        params = {'id': cid, 'challenge': data, 'redir': resp.url}
    else:
        return False, f'неизвестный тип проверки «{method}»'
    took = time.time() - t0
    r = None
    for attempt in range(3):  # без перехода по редиректу: сбой самой страницы сайта (502) — не провал проверки
        try:
            r = s.get(api, params=params, timeout=timeout, headers={'Referer': resp.url}, allow_redirects=False)
        except Exception as e:
            return False, f'ответ не отправлен: {type(e).__name__}: {e}'
        if r.status_code in (500, 502, 503, 504):
            time.sleep(3 * (attempt + 1))
            continue
        break
    if r.status_code in (301, 302, 303, 307, 308) or (r.status_code < 400 and not is_challenge(r.text)):
        save(s, sp.netloc)
        return True, f'пройдена за {took:.1f} с ({method}, сложность {difficulty})'
    return False, f'сайт не принял ответ (HTTP {r.status_code}, {method}, сложность {difficulty})'
