"""Кнопка «Итоги» на сайте: итоговые документы и протоколы любой закупки (не только отслеживаемой), собранные по нажатию.

Запрос идёт как у «Документации»: сайт дописывает id закупки в поле itogi файла requests/find.json, archive.serve_site забирает
запрос и передаёт сюда (фоновый поток). Робот берёт закупку из пула (tgbot._pool: радар, найденные, архив — чужой id отбрасывается),
запрашивает протоколы (sources.result_for), раскрывает страницы ЕИС (radar_bot.eis_expand — тот же разбор, что у отслеживаемых
закупок; функция приходит через tgbot.CTX), скачивает файлы через notify.fetch (проверка адреса и переадресаций, лимиты, срок)
и собирает zip в памяти.

ШИФРОВАНИЕ (правило проекта: протоколы публикуются только зашифрованными). Архив кладётся в {'name', 'type', 'b64'} и шифруется
crypto.encrypt_obj паролем сайта с солью data.enc.json — так же, как protocols/*.enc.json; сайт расшифровывает тем же decObj.
Файл i<hash>.enc.json лежит в ветке docs (не в main: история с архивами в main недопустима), рядом открытый статус i<hash>.json:
только числа, коды и время ({'v', 'ok', 'at', 'req', 'n', 'size'} или {..., 'err'}), без номеров, названий и адресов.
hash = sha256(id + '|itogi|' + соль данных)[:20] — отличается от doc_hash (там '|docs|'). Готовый архив моложе docs.CACHE_HOURS
отдаётся повторно; очистка — docs.cleanup (общая ветка, 7 дней). В журнал (публичный) идут только числа и коды."""
import base64, hashlib, io, json, logging, os, queue, re, threading, time, zipfile
from urllib.parse import urlsplit

from . import docs, notify
from .crypto import encrypt_obj

log = logging.getLogger('radar')

MAX_LINKS = 10           # протоколов-ссылок на закупку, с которыми работаем
MAX_FILES = 12
MAX_FILE = 10 * 1024 * 1024
MAX_TOTAL = 15 * 1024 * 1024   # в ветке файл ~1,8 раза больше (base64 дважды), а contents API берёт base64 ещё раз
PAGES = 6                # страниц ЕИС на закупку при раскрытии
SECONDS = 150
PAUSE = 0.5
RETRY_PAUSE = docs.RETRY_PAUSE
QUEUE_MAX = 10
OPEN_STAGE = re.compile(r'подач[аи]\s+заяв|приём\s+заяв|прием\s+заяв', re.I)

_jobs = queue.Queue(maxsize=QUEUE_MAX)
_lock = threading.Lock()
_busy = set()
_last_fail = {}
_worker = [None]


def itogi_hash(tender_id, salt_b64):
    """Имя файлов: 'i' + sha256(id + '|itogi|' + соль данных в base64)[:20]. Сайт считает так же (itogiHash)."""
    return 'i' + hashlib.sha256((str(tender_id) + '|itogi|' + str(salt_b64)).encode('utf-8')).hexdigest()[:20]


def _is_open(t, stage=''):
    from . import sources as S
    return bool(t.get('deadline')) and S.is_open(t['deadline']) or bool(OPEN_STAGE.search(stage or ''))


def _name(f, label, used):
    name = f['name']
    if not f.get('named') and label:
        name = label if re.search(r'\.(?=[0-9]*[A-Za-z])[A-Za-z0-9]{1,5}$', label) else label + os.path.splitext(name)[1]
    return docs._safe_name(name, used)


def make(sess, t, until=None, expand=None):
    """Сбор итогов закупки t (запись пула). -> {'ok': True, 'zip', 'n', 'size', ...} или {'ok': False, 'err': код, ...}.
    Коды: 'open' (подача ещё идёт), 'none' (протоколов нет), 'login' (площадка отдаёт вход/403 вместо файлов),
    'size' (все файлы больше лимита), 'net' (сеть, время, сбой площадки). expand(sess, url, pages, deadline, first_html) -> [{'name','url'}]."""
    from . import sources as S
    until = until or time.time() + SECONDS
    stat = {'links': 0, 'errs': {}}
    if _is_open(t):
        return {'ok': False, 'err': 'open', **stat}
    try:  # адрес страницы закупки — тоже через _vet: result_for ходит на него напрямую, а запрос теперь по любой закупке пула
        if notify._vet(str(t.get('url') or '')) is None:
            log.warning('Итоги: адрес страницы закупки отклонён проверкой')
            return {'ok': False, 'err': 'net', **stat}
    except OSError:
        return {'ok': False, 'err': 'net', **stat}
    try:
        r = S.result_for(sess, t, deadline=until, tries=2)
    except Exception as e:
        log.warning('Итоги: страница закупки не открылась (%s)', type(e).__name__)
        return {'ok': False, 'err': 'net', **stat}
    todo = []
    for p in (r.get('protocols') or [])[:MAX_LINKS]:
        u = str(p.get('url') or '')
        try:
            ok = urlsplit(u).scheme in ('http', 'https')
        except ValueError:
            ok = False
        if ok and u not in [x[1] for x in todo]:
            todo.append((p.get('name') or '', u))
    stat['links'] = len(todo)
    if not todo:
        return {'ok': False, 'err': 'open' if _is_open(t, r.get('stage')) else 'none', **stat}
    errs, used, total, n, pages, expanded = stat['errs'], set(), 0, 0, [PAGES], set()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        i = 0
        while i < len(todo) and n < MAX_FILES:
            label, url = todo[i]
            i += 1
            if time.time() > until:
                errs['time'] = errs.get('time', 0) + 1
                break
            eis = S.is_eis_url(url) and url not in expanded
            room = MAX_TOTAL - total
            f = notify.fetch(sess, url, max_bytes=min(MAX_FILE, room) if room > 0 else 0, until=until, want_html=eis,
                             html_ok=S.is_eis_url if eis else None)
            time.sleep(PAUSE)
            if 'html' in f and eis and expand:  # страница ЕИС вместо файла: вложения с неё
                expanded.add(url)
                for sf in expand(sess, url, pages, deadline=until, first_html=f['html']):
                    if sf['url'] not in [x[1] for x in todo]:
                        todo.append((sf['name'] or label, sf['url']))
                        expanded.add(sf['url'])  # вложение — файл; страницей не разбираем
                continue
            if 'html' in f:
                f = {'err': 'html'}
            if 'err' in f:
                errs[f['err']] = errs.get(f['err'], 0) + 1
                continue
            name = _name(f, label, used)
            comp = zipfile.ZIP_STORED if name.lower().endswith(docs.PACKED) else zipfile.ZIP_DEFLATED
            z.writestr(zipfile.ZipInfo(name, time.localtime(time.time())[:6]), f['data'], compress_type=comp)
            total += len(f['data'])
            n += 1
    stat['links'] = len(todo)
    if not n:
        if set(errs) & {'html', 'http', 'blocked', 'markup'}:
            err = 'login'
        elif errs and set(errs) <= {'size'}:
            err = 'size'
        elif errs:
            err = 'net'
        else:
            err = 'none'  # страницы ЕИС открылись, вложений нет
        return {'ok': False, 'err': err, **stat}
    return {'ok': True, 'zip': buf.getvalue(), 'n': n, 'size': len(buf.getvalue()), **stat}


def seal(res, pw, salt):
    """Зашифрованный файл архива (байты JSON) в формате protocols/*.enc.json: {'name', 'type', 'b64'}."""
    E = encrypt_obj({'name': 'Итоги.zip', 'type': 'application/zip', 'b64': base64.b64encode(res['zip']).decode()}, pw, salt)
    return json.dumps(E).encode()


def lookup(pw, tender_id):
    """-> (запись закупки из пула или None, соль данных bytes или None)."""
    from . import tgbot
    ctx = {}
    _d, salt = tgbot._data(pw, ctx)
    for t, _w in tgbot._pool(pw, ctx):
        if t.get('id') == tender_id:
            return t, salt
    return None, salt


def _status_bytes(**kw):
    return json.dumps({'v': 1, **kw}).encode()


def process(slug, pw, tender_id, sources, tender_of=None, req='', expand=None):
    """Один запрос с сайта. Код итога для журнала: 'ok', 'cache', 'wait', 'unknown', 'open', 'none', 'login', 'size', 'net'."""
    t, salt = (tender_of or lookup)(pw, tender_id)
    salt_b64 = base64.b64encode(salt).decode() if salt else ''
    h = itogi_hash(tender_id, salt_b64)
    st, _ = docs._status(slug, h + '.json')
    if docs.fresh(st):
        log.info('Итоги: готовый архив отдан повторно (%d файлов)', st.get('n', 0))
        if st.get('req') != req:
            docs._put(slug, h + '.json', json.dumps({**st, 'req': req}).encode(), 'Итоги: статус')
        return 'cache'
    now = time.time()
    if now - _last_fail.get(h, 0) < RETRY_PAUSE:
        docs._put(slug, h + '.json', _status_bytes(ok=False, at=now, err='wait', req=req), 'Итоги: статус')
        return 'wait'
    if expand is None:
        from . import tgbot
        expand = tgbot.CTX.get('eis_expand')
    if not t or not salt:
        res = {'ok': False, 'err': 'unknown'}
    else:
        t0 = time.time()
        try:
            res = make(sources.session(), t, expand=expand)
        except Exception as e:
            log.warning('Итоги: сбой сбора (%s)', type(e).__name__)
            res = {'ok': False, 'err': 'net'}
        log.info('Итоги: ссылок %s, файлов %s, МБ %.1f, ошибки %s, итог %s, за %.0f с', res.get('links', 0), res.get('n', 0),
                 res.get('size', 0) / 1048576, json.dumps(res.get('errs') or {}), 'ok' if res['ok'] else res['err'], time.time() - t0)
    meta = {'ok': res['ok'], 'at': time.time(), 'req': req, **({'n': res['n'], 'size': res['size']} if res['ok'] else {'err': res['err']})}
    if res['ok']:
        try:
            blob = seal(res, pw, salt)
        except Exception as e:
            log.warning('Итоги: шифрование не удалось (%s)', type(e).__name__)
            blob = None
        with docs.WLOCK:  # очистка ветки не должна встать между файлом и статусом
            if not (blob and docs._put(slug, h + '.enc.json', blob, 'Итоги: архив')):
                meta = {'ok': False, 'at': time.time(), 'err': 'net', 'req': req}
            docs._put(slug, h + '.json', _status_bytes(**meta), 'Итоги: статус')
    else:
        docs._put(slug, h + '.json', _status_bytes(**meta), 'Итоги: статус')
    if not meta['ok']:
        _last_fail[h] = time.time()
    return 'ok' if meta['ok'] else meta['err']


def _run(slug, pw, sources):
    while True:
        try:
            tid, req = _jobs.get(timeout=300)
        except queue.Empty:
            with _lock:
                if _jobs.empty():
                    _worker[0] = None
                    return
            continue
        try:
            process(slug, pw, tid, sources, req=req)
            if time.time() - docs._clean[0] > docs.CLEAN_EVERY:
                docs._clean[0] = time.time()
                n = docs.cleanup(slug)
                if n:
                    log.info('Документация: удалено старых архивов %d', n)
        except Exception as e:
            log.warning('Итоги: запрос не выполнен (%s)', type(e).__name__)
        finally:
            _busy.discard(tid)


def submit(slug, pw, ids, sources, req='', known_of=None):
    """Поставить запросы в очередь (id в работе игнорируется; неизвестный закупке id отбрасывается; очередь до QUEUE_MAX)."""
    ids = ids[:docs.IDS_MAX]
    ok = (known_of or docs.known_ids)(pw, ids)
    skipped = len(ids) - len(ok)
    with _lock:
        for tid in ok:
            if tid in _busy:
                continue
            try:
                _jobs.put_nowait((tid, str(req)[:40]))
                _busy.add(tid)
            except queue.Full:
                skipped += 1
        if _worker[0] is None or not _worker[0].is_alive():
            _worker[0] = threading.Thread(target=_run, args=(slug, pw, sources), daemon=True)
            _worker[0].start()
    if skipped:
        log.info('Итоги: пропущено запросов %d (неизвестная закупка или очередь полна)', skipped)
