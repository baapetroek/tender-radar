"""Архив завершённых закупок и поиск закупки по номеру на площадках (по запросу с сайта).

archive.enc.json — закупки, которые выпали из актуального списка (подача закончилась): сайт ищет по ним, когда
в поиске введён номер или слова. Хранится до ARCHIVE_DAYS дней после окончания подачи, не больше ARCHIVE_MAX штук.
found.enc.json — закупки, найденные по запросу «Найти на площадках» (requests/find.json), включая завершённые.
Оба файла шифруются паролем сайта (как data.enc.json).
"""
import base64, datetime, json, logging, os, time
import requests

from .crypto import decrypt_obj, encrypt_obj

log = logging.getLogger('radar')
ARCHIVE_DAYS = 400
ARCHIVE_MAX = 20000
FOUND_MAX = 500
FIND = 'requests/find.json'
KEEP = ('id', 'number', 'title', 'customer', 'inn', 'price', 'currency', 'law', 'method', 'platform', 'deadline', 'published',
        'url', 'region', 'geo', 'templateIds', 'foundAt', 'result')


def _dt(s):
    try:
        d = datetime.datetime.fromisoformat(str(s).replace('Z', '+00:00'))
        return d if d.tzinfo else d.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=3)))
    except Exception:
        return None


def update(old_archive, old_tenders, new_tenders, stamp):
    """Новый архив: прежний + закупки, которые были в прошлом списке, а в новом их нет."""
    cur = {t['id'] for t in new_tenders}
    arc = {t['id']: t for t in old_archive if t['id'] not in cur}  # вернулась в список — из архива убираем
    added = 0
    for t in old_tenders:
        if t['id'] in cur:
            continue
        if t['id'] not in arc:
            added += 1
        arc[t['id']] = {**{k: t[k] for k in KEEP if t.get(k) not in (None, '', [])}, 'closedAt': arc.get(t['id'], {}).get('closedAt') or stamp}
    limit = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=ARCHIVE_DAYS)
    out = [t for t in arc.values() if (_dt(t.get('deadline')) or _dt(t.get('closedAt')) or limit) >= limit]
    out.sort(key=lambda t: t.get('deadline') or t.get('closedAt') or '', reverse=True)
    return out[:ARCHIVE_MAX], added


# ---------------------------------------------------------------- поиск по номеру (requests/find.json)
def _api(slug, path):
    return f'https://api.github.com/repos/{slug}/contents/{path}'


def _hdr():
    return {'Authorization': 'Bearer ' + os.environ.get('GITHUB_TOKEN', ''), 'Accept': 'application/vnd.github+json'}


def pending(slug):
    """Список номеров из requests/find.json или None."""
    try:
        r = requests.get(_api(slug, FIND), headers=_hdr(), params={'ref': 'main'}, timeout=20)
        if r.status_code != 200:
            return None
        j = r.json()
        req = json.loads(base64.b64decode(j['content']))
        return [str(n).strip() for n in req.get('numbers', []) if str(n).strip()][:10], j['sha']
    except Exception:
        return None


def lookup(slug, pw, numbers, sources, to_tender, eis_any_stage):
    """Ищет номера на площадках, дописывает найденное в found.enc.json, удаляет запрос."""
    found, s = {}, sources.session()
    for num in numbers:
        hits = []
        try:
            hits += [('ЕИС', it) for it in eis_any_stage(s, num) if it.get('n') == num]
        except Exception as e:
            log.warning('Поиск %s в ЕИС: %s', num, e)
        if not hits:
            for name, fn in sources.SOURCES.items():
                if name == 'ЕИС':
                    continue
                try:
                    hits += [(name, it) for it in fn(s, [num], [], []) if str(it.get('n') or '').strip() == num]
                except Exception as e:
                    log.warning('Поиск %s на %s: %s', num, name, e)
                if hits:
                    break
        for name, it in hits:
            t = to_tender(name, it, [], datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z'))
            t['searched'] = num
            found[t['id']] = {k: v for k, v in t.items() if v not in (None, '', [])}
        log.info('Поиск по номеру %s: найдено %d', num, len([1 for n, _ in hits]))
    # дописываем в found.enc.json
    r = requests.get(_api(slug, 'found.enc.json'), headers=_hdr(), params={'ref': 'main'}, timeout=30)
    prev, sha, salt = [], None, None
    if r.status_code == 200:
        j = r.json()
        sha = j['sha']
        E = json.loads(base64.b64decode(j['content']))
        salt = base64.b64decode(E['salt'])
        prev = decrypt_obj(E, pw).get('tenders', [])
    if salt is None:
        d = requests.get(_api(slug, 'data.enc.json'), headers=_hdr(), params={'ref': 'main'}, timeout=30).json()
        salt = base64.b64decode(json.loads(base64.b64decode(d['content']) if d.get('content') else
                                           requests.get(d['download_url'], timeout=60).content)['salt'])
    keep = [t for t in prev if t['id'] not in found]
    tenders = (list(found.values()) + keep)[:FOUND_MAX]
    misses = [n for n in numbers if not any(t.get('searched') == n for t in found.values())]
    body = {'tenders': tenders, 'notFound': misses, 'updated': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')}
    enc = json.dumps(encrypt_obj(body, pw, salt)).encode()
    req = {'message': f'Поиск по номеру: найдено {len(found)}', 'content': base64.b64encode(enc).decode(), 'branch': 'main'}
    if sha:
        req['sha'] = sha
    r = requests.put(_api(slug, 'found.enc.json'), headers=_hdr(), json=req, timeout=60)
    if r.status_code >= 300:
        raise RuntimeError(f'GitHub: HTTP {r.status_code} {r.text[:200]}')
    return len(found), misses
