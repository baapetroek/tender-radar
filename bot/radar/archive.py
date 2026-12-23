"""Архив завершённых закупок и поиск закупки по номеру на площадках (по запросу с сайта).

archive.enc.json — закупки, которые выпали из актуального списка (подача закончилась): сайт ищет по ним, когда
в поиске введён номер или слова. Хранится до ARCHIVE_DAYS дней после окончания подачи, не больше ARCHIVE_MAX штук.
found.enc.json — закупки, найденные по запросу «Найти на площадках» (requests/find.json), включая завершённые.
Оба файла шифруются паролем сайта (как data.enc.json).
"""
import base64, datetime, json, logging, os, time
import requests

from .crypto import decrypt_obj, encrypt_obj
from . import docs, itogi

log = logging.getLogger('radar')
ARCHIVE_DAYS = 400
ARCHIVE_MAX = 20000
FOUND_MAX = 1000
FIND = 'requests/find.json'
KEEP = ('id', 'number', 'title', 'customer', 'inn', 'price', 'currency', 'law', 'method', 'platform', 'deadline', 'published',
        'url', 'etp', 'eisUrl', 'region', 'geo', 'templateIds', 'foundAt', 'result')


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
    from .notify import GH_API
    return f'{GH_API}/repos/{slug}/contents/{path}'


def _hdr():
    return {'Authorization': 'Bearer ' + os.environ.get('GITHUB_TOKEN', ''), 'Accept': 'application/vnd.github+json'}


_etag = {}


def pending(slug, conditional=False):
    """(номера, слова, sha, id закупок для «Документации», отметка времени запроса, id закупок для «Итогов») из requests/find.json или None.
    conditional=True — запрос с If-None-Match: если файл не менялся, GitHub отвечает 304 и это не тратит лимит API."""
    h = _hdr()
    if conditional and _etag.get(FIND):
        h['If-None-Match'] = _etag[FIND]
    try:
        r = requests.get(_api(slug, FIND), headers=h, params={'ref': 'main'}, timeout=15)
        if r.status_code in (200, 404) and r.headers.get('ETag'):
            _etag[FIND] = r.headers['ETag']
        if r.status_code != 200:
            return None
        j = r.json()
        req = json.loads(base64.b64decode(j['content']))
        nums = [str(n).strip() for n in req.get('numbers', []) if str(n).strip()][:10]
        qs = [' '.join(str(q).split())[:100] for q in req.get('queries', []) if len(str(q).strip()) >= 3][:3]
        ids = [i for i in (str(x) for x in req.get('docs', []) if isinstance(x, str)) if docs.ID_RE.fullmatch(i)][:docs.IDS_MAX]
        itogi = [i for i in (str(x) for x in req.get('itogi', []) if isinstance(x, str)) if docs.ID_RE.fullmatch(i)][:docs.IDS_MAX]
        return (nums, qs, j['sha'], ids, str(req.get('at') or '')[:40], itogi) if nums or qs or ids or itogi else None
    except Exception:
        return None


def done(slug, sha):
    try:
        requests.delete(_api(slug, FIND), headers=_hdr(), json={'message': 'Поиск по номеру выполнен', 'sha': sha, 'branch': 'main'}, timeout=30)
    except requests.RequestException:
        pass


def search_number(sources, num, budget=12):
    """Поиск номера сразу на всех площадках параллельно (ЕИС — на любом этапе, включая завершённые).
    Возвращает [(площадка, запись)] как только что-то найдено, но не позже чем через budget секунд."""
    import concurrent.futures as cf
    num = str(num).strip()

    def eis():
        return [('ЕИС', it) for it in sources.eis_any_stage(sources.session(), num) if it.get('n') == num]

    def one(name, fn):
        return [(name, it) for it in fn(sources.session(), [num], [], [])
                if str(it.get('n') or '').strip() == num or str(it.get('eis') or '').strip() == num]

    ex = cf.ThreadPoolExecutor(max_workers=len(sources.SOURCES))
    futs = {ex.submit(eis): 'ЕИС'}
    for name, fn in sources.SOURCES.items():
        if name != 'ЕИС':
            futs[ex.submit(one, name, fn)] = name
    hits, t0 = [], time.time()
    try:
        for f in cf.as_completed(futs, timeout=budget):
            try:
                r = f.result()
            except Exception as e:
                log.info('Поиск %s на %s: %s', num, futs[f], str(e)[:150])
                continue
            if r:
                hits = r
                break
    except cf.TimeoutError:
        log.info('Поиск %s: за %d с ответили не все площадки', num, budget)
    ex.shutdown(wait=False, cancel_futures=True)
    log.info('Поиск по номеру %s: %s за %.1f с', num, ', '.join(sorted({n for n, _ in hits})) or 'не найдено', time.time() - t0)
    return hits


def search_words(sources, q, budget=30, per_source=40, total=200):
    """Поиск по словам сразу на всех площадках параллельно (ЕИС — на любом этапе, две страницы).
    Через budget секунд берём то, что успели вернуть площадки. Возвращает [(площадка, запись)]."""
    import concurrent.futures as cf
    q = ' '.join(str(q).split())

    def eis():
        s = sources.session()
        out = sources._eis_page(s, q, 1, any_stage=True)
        if len(out) >= 50:
            out += sources._eis_page(s, q, 2, any_stage=True)
        return [('ЕИС', it) for it in out]

    def one(name, fn):
        return [(name, it) for it in fn(sources.session(), [q], [], [])]

    ex = cf.ThreadPoolExecutor(max_workers=len(sources.SOURCES))
    futs = {ex.submit(eis): 'ЕИС'}
    for name, fn in sources.SOURCES.items():
        if name != 'ЕИС':
            futs[ex.submit(one, name, fn)] = name
    hits, seen, per, t0 = [], set(), {}, time.time()
    try:
        for f in cf.as_completed(futs, timeout=budget):
            try:
                r = f.result()
            except Exception as e:
                log.info('Поиск «%s» на %s: %s', q, futs[f], str(e)[:150])
                continue
            for name, it in r:
                key = str(it.get('n') or '').strip()
                if not key or key in seen or per.get(name, 0) >= per_source:
                    continue
                seen.add(key)
                per[name] = per.get(name, 0) + 1
                hits.append((name, it))
    except cf.TimeoutError:
        log.info('Поиск «%s»: за %d с ответили не все площадки', q, budget)
    ex.shutdown(wait=False, cancel_futures=True)
    log.info('Поиск по словам «%s»: %s за %.1f с', q, ', '.join(f'{k} {v}' for k, v in per.items()) or 'не найдено', time.time() - t0)
    return hits[:total]


def load_found(slug, pw):
    """(список, sha, соль) из found.enc.json."""
    r = requests.get(_api(slug, 'found.enc.json'), headers=_hdr(), params={'ref': 'main'}, timeout=30)
    if r.status_code != 200:
        return [], None, None
    j = r.json()
    E = json.loads(base64.b64decode(j['content']) if j.get('content') else requests.get(j['download_url'], timeout=60).content)
    return decrypt_obj(E, pw).get('tenders', []), j['sha'], base64.b64decode(E['salt'])


def save_found(slug, pw, new, misses=(), salt=None):
    """Дописать найденные закупки в начало found.enc.json (повтор при одновременной записи)."""
    for attempt in range(3):
        prev, sha, fsalt = load_found(slug, pw)
        salt2 = fsalt or salt
        if salt2 is None:
            d = requests.get(_api(slug, 'data.enc.json'), headers=_hdr(), params={'ref': 'main'}, timeout=30).json()
            salt2 = base64.b64decode(json.loads(base64.b64decode(d['content']) if d.get('content') else
                                                requests.get(d['download_url'], timeout=60).content)['salt'])
        ids = {t['id'] for t in new}
        tenders = (list(new) + [t for t in prev if t['id'] not in ids])[:FOUND_MAX]
        body = {'tenders': tenders, 'notFound': list(misses), 'updated': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')}
        enc = json.dumps(encrypt_obj(body, pw, salt2)).encode()
        req = {'message': f'Поиск по номеру: найдено {len(new)}', 'content': base64.b64encode(enc).decode(), 'branch': 'main'}
        if sha:
            req['sha'] = sha
        r = requests.put(_api(slug, 'found.enc.json'), headers=_hdr(), json=req, timeout=60)
        if r.status_code < 300:
            return True
        if r.status_code not in (409, 422):
            raise RuntimeError(f'GitHub: HTTP {r.status_code} {r.text[:200]}')
    return False


def as_found(name, it, num, to_tender):
    t = to_tender(name, it, [], datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z'))
    t['searched'] = num
    return {k: v for k, v in t.items() if v not in (None, '', [])}


def lookup(slug, pw, numbers, sources, to_tender, eis_any_stage=None, queries=()):
    """Ищет номера и слова на площадках (параллельно), дописывает найденное в found.enc.json."""
    found = {}
    for num in numbers:
        for name, it in search_number(sources, num):
            t = as_found(name, it, num, to_tender)
            found[t['id']] = t
    for q in queries:
        for name, it in search_words(sources, q):
            t = as_found(name, it, q, to_tender)
            found.setdefault(t['id'], t)
    misses = [n for n in list(numbers) + list(queries) if not any(t.get('searched') == n for t in found.values())]
    save_found(slug, pw, list(found.values()), misses)
    return len(found), misses


def serve_site(slug, sources, to_tender, conditional=True):
    """Запрос «Найти на площадках» и «Документация» с сайта: проверить requests/find.json, найти, ответить, удалить запрос."""
    pw = os.environ.get('RADAR_PASSWORD')
    pf = pending(slug, conditional) if pw else None
    if not pf:
        return
    nums, qs, sha, ids, at, itg = pf
    try:
        if nums or qs:
            n, miss = lookup(slug, pw, nums, sources, to_tender, queries=qs)
            log.info('Поиск с сайта %s: найдено %d, не найдено %s', ', '.join(nums + [f'«{q}»' for q in qs]), n, ', '.join(miss) or '—')
    except Exception as e:
        log.warning('Поиск по номеру не удался: %s', str(e)[:300])
    done(slug, sha)
    if ids:  # «Документация»: сбор до 3 минут — в фоновом потоке, запрос из очереди уже удалён
        log.info('Запрос документации с сайта: закупок %d', len(ids))
        docs.submit(slug, pw, ids, sources, req=at)
    if itg:  # «Итоги»: то же, отдельная очередь, архив зашифрован
        log.info('Запрос итогов с сайта: закупок %d', len(itg))
        itogi.submit(slug, pw, itg, sources, req=at)
