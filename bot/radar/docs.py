"""Кнопка «Документация» на сайте: архив (zip) со всеми файлами документации закупки, собранный по нажатию.

Запрос идёт тем же путём, что «Найти на площадках»: сайт дописывает id закупки в поле docs файла requests/find.json
(через ретранслятор или токен), archive.serve_site в службе tender-radar-tg забирает запрос и передаёт сюда (фоновый поток:
сбор занимает до 8 минут, а служба в это время должна отвечать на команды).

Робот открывает страницу закупки (notify.fetch: проверка адреса и переадресаций, лимиты, срок), собирает ссылки на файлы
(klod.doc_links — тот же сбор, что у Клода, список расширений шире; для ЕИС ещё вкладка документов и sources.eis_files;
у РАД страница пустая без JavaScript — список файлов берётся из JSON API площадки, rad_files),
скачивает их через notify.fetch и кладёт в zip в памяти (zip/rar внутри документации — как есть). Если что-то не вошло (размер,
время, ошибка площадки), в zip добавляется «Не вошли в архив.txt» с причинами и прямыми ссылками.
Результат — по решению пользователя 22.12 БЕЗ шифрования: <hash>.zip и рядом <hash>.json в ВЕТКЕ docs (не main: сервер клонирует
только main, а история с десятками МБ архивов в main недопустима; ветка пересоздаётся orphan-коммитом, см. cleanup) (число файлов, размер, время,
код ошибки). hash = sha256(id закупки + соль данных)[:20], номера закупки в именах нет. Сайт читает их с raw.githubusercontent.com
(файл больше 25 МБ Cloudflare Pages не отдаёт; сборка сайта берёт только main, ветка docs в неё не входит).
Пишет архивы сервер с токеном через contents API (branch=docs), а не сайт через ретранслятор: белый список ретранслятора не затронут.
Готовый архив моложе CACHE_HOURS отдаётся повторно без скачивания; старше KEEP_DAYS — удаляется вместе с .json.
В журнал (публичный) идут только числа и коды: ни номеров закупок, ни адресов."""
import base64, hashlib, io, json, logging, os, queue, re, threading, time, zipfile
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
import requests

from . import notify

log = logging.getLogger('radar')

BRANCH = 'docs'
MAX_BRANCH = 450 * 1024 * 1024   # 7 архивов по MAX_TOTAL; больше — ветку пересоздаём
MAX_FILES = 30
# Архив пишется на GitHub через contents API: base64 раздувает на треть (60 МБ -> ~80 МБ в теле запроса), а API
# принимает файл не больше 100 МБ — MAX_TOTAL выше не поднимать без смены способа загрузки.
MAX_FILE = 50 * 1024 * 1024
MAX_TOTAL = 60 * 1024 * 1024
SECONDS = 480            # на сбор: страницы и файлы (запись на GitHub — после, сайт ждёт 540 с)
PUT_TIMEOUT = 600        # запись на GitHub: ~80 МБ тела даже при 1,5 Мбит/с
SKIPPED_NAME = 'Не вошли в архив.txt'
CACHE_HOURS = 24
KEEP_DAYS = 7
PAUSE = 0.5              # между запросами к площадке, с
EIS_EXTRA = 3            # ЕИС: не больше стольких дополнительных страниц (вкладка документов) на закупку
RETRY_PAUSE = 60         # повторный запрос той же закупки после ошибки — не раньше, с
CLEAN_EVERY = 86400
IDS_MAX = 5
ITOGI_RE = re.compile(r'i[0-9a-f]{20}')
ID_RE = re.compile(r'[^\s/\\]{1,150}')
EXTS = ('.pdf', '.doc', '.docx', '.xls', '.xlsx', '.xlsm', '.rtf', '.odt', '.ods', '.txt', '.zip', '.rar', '.7z', '.csv',
        '.xml', '.dwg', '.dxf', '.jpg', '.jpeg', '.png', '.tif', '.tiff', '.ppt', '.pptx', '.sig')
PACKED = ('.zip', '.rar', '.7z', '.pdf', '.docx', '.xlsx', '.pptx', '.jpg', '.jpeg', '.png', '.odt', '.ods')  # не сжимаем повторно

RAD_HOST = 'tender.lot-online.ru'
RAD_API = f'https://{RAD_HOST}/api-gateway/etp/procedure/'
RAD_FILE = f'https://{RAD_HOST}/etp/downloadppf?'   # не /api-gateway/…: тот гостю отвечает 401
RAD_JSON_MAX = 8 * 1024 * 1024

QUEUE_MAX = 20
_jobs = queue.Queue(maxsize=QUEUE_MAX)
_lock = threading.Lock()   # очередь и жизнь потока: постановка и выход потока не должны разминуться
_busy = set()          # id в очереди или в работе
_last_fail = {}        # хеш -> время последней ошибки
_clean = [0.0]
WLOCK = threading.RLock()  # запись пары «архив + статус» и пересоздание ветки (cleanup) — не одновременно (то же для radar/itogi.py)
_worker = [None]


def doc_hash(tender_id, salt_b64):
    """Имя архива: sha256(id + '|docs|' + соль данных в base64, как в data.enc.json)[:20]. Сайт считает так же."""
    return hashlib.sha256((str(tender_id) + '|docs|' + str(salt_b64)).encode('utf-8')).hexdigest()[:20]


def _eis_docs_pages(url):
    """У карточки ЕИС документы на вкладке documents.html — тот же адрес с другим именем страницы."""
    from .sources import is_eis_url
    if is_eis_url(url) and 'common-info.html' in url:
        return [url.replace('common-info.html', 'documents.html')]
    return []


def _eis_numbers(url):
    """Номер закупки из адреса ЕИС (regNumber или purchaseNoticeNumber)."""
    try:
        q = parse_qs(urlsplit(url).query)
    except ValueError:
        return set()
    return set(q.get('regNumber', []) + q.get('purchaseNoticeNumber', []))


def _eis_tabs(soup, url, asked):
    """Вкладки документов на открытой странице ЕИС: …/documents.html с тем же номером закупки, что у неё.
    url — адрес после переадресаций, asked — запрошенный. Адрес вкладки берётся со страницы: у 223-ФЗ заменой имени
    страницы его не получить (нужны purchaseNoticeNumber и noticeGuid)."""
    from .sources import is_eis_url
    numbers = _eis_numbers(url) | _eis_numbers(asked)
    if not numbers or not is_eis_url(url):
        return []
    out = []
    for a in soup.find_all('a', href=True):
        try:
            u = urljoin(url, a['href']).split('#')[0]
            path = urlsplit(u).path
        except ValueError:
            continue
        if is_eis_url(u) and path.endswith('/documents.html') and numbers & _eis_numbers(u):
            out.append(u)
    return out


def _rad_api(url):
    """Адрес JSON закупки РАД по адресу её страницы (/procedure?procedureNumber=…&lotNumber=…) или None."""
    try:
        u = urlsplit(url)
        if u.hostname != RAD_HOST or u.path.rstrip('/') != '/procedure':
            return None
        q = parse_qs(u.query)
    except ValueError:
        return None
    num, lot = q.get('procedureNumber', [''])[0], q.get('lotNumber', ['1'])[0]
    if not re.fullmatch(r'[A-Za-z0-9]{1,40}', num) or not re.fullmatch(r'[0-9]{1,6}', lot):
        return None
    return f'{RAD_API}{num}/{lot}'


def _rad_dtos(j):
    """Все fileDTO (объекты с uuid и fileName) из любых веток JSON, в порядке документа, без external и дублей uuid."""
    out, seen, stack = [], set(), [j]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            stack += reversed(x)
        elif isinstance(x, dict):
            uuid = x.get('uuid')
            if 'fileName' in x and isinstance(uuid, str) and re.fullmatch(r'[A-Za-z0-9]{1,64}', uuid) and x.get('external') is not True and uuid not in seen:
                seen.add(uuid)
                out.append((notify._clean_name(str(x['fileName'] or '')) or 'файл', uuid))
            stack += reversed(list(x.values()))
    return out


def rad_files(sess, url, until):
    """Файлы закупки РАД из API -> ([(имя, адрес скачивания)], None). Не РАД — (None, None). API не ответил — (None, код):
    'net' (сеть, время) или 'page' (ошибка HTTP, не JSON, больше лимита); тогда разбирается страница."""
    api = _rad_api(url)
    if not api:
        return None, None
    f = notify.fetch(sess, api, max_bytes=RAD_JSON_MAX, until=until, host_ok=lambda u: urlsplit(u).hostname == RAD_HOST)
    time.sleep(PAUSE)
    if 'err' in f:
        return None, 'net' if f['err'] == 'net' else 'page'
    try:
        j = json.loads(f['data'])
    except (ValueError, RecursionError):
        return None, 'page'
    if not isinstance(j, (dict, list)):
        return None, 'page'
    return [(name, RAD_FILE + urlencode({'uuid': uuid})) for name, uuid in _rad_dtos(j)], None


def _page(sess, url, until):
    """HTML страницы или код ошибки. «Проверка браузера» (Anubis) проходится как у остальных площадок."""
    from . import anubis
    for attempt in range(2):
        f = notify.fetch(sess, url, max_bytes=notify.HTML_MAX, until=until, want_html=True)
        if 'html' not in f:
            return None, f.get('err') or 'net'
        if anubis.is_challenge(f['html']):
            if attempt:
                return None, 'html'
            shim = type('R', (), {'text': f['html'], 'url': f['url']})()
            ok, _ = anubis.solve(sess, shim)
            if not ok:
                return None, 'html'
            continue
        return f, None
    return None, 'html'


def collect_links(sess, urls, until):
    """-> (ссылки [(подпись, адрес)] не больше MAX_FILES, страниц открыто, код ошибки страницы или None, если открыта хоть одна).
    Ссылок нет, а API РАД не ответил — код 'page' или 'rad_net', даже если пустая страница приложения открылась."""
    from bs4 import BeautifulSoup
    from . import klod, sources
    found, seen, opened, err, rad_err = [], set(), 0, None, None
    todo = list(dict.fromkeys(urls))
    queued, extra = set(todo), 0

    def add(pages):
        nonlocal extra
        for p in pages:
            if p not in queued and extra < EIS_EXTRA:
                queued.add(p)
                todo.append(p)
                extra += 1

    for u in todo:  # список растёт по ходу: вкладки документов ЕИС
        if time.time() > until:
            err = err or 'net'
            break
        rad, e = rad_files(sess, u, until)
        rad_err = e or rad_err
        if rad is not None:
            opened += 1
            for label, href in sorted(rad, key=lambda x: not klod.DOC_PRIO.search(x[0])):  # как ниже: ТЗ и спецификации вперёд
                if href not in seen:
                    seen.add(href)
                    found.append((label, href))
            continue
        f, e = _page(sess, u, until)
        time.sleep(PAUSE)
        if not f:
            err = e
            add(_eis_docs_pages(u))  # карточка не открылась — вкладку документов всё же пробуем
            continue
        opened += 1
        # «&имя=» в адресе ссылки — не HTML-сущность (так читает браузер), а html.parser превращает «&noticeGuid=» в «¬iceGuid=»
        text = re.sub(r'&(?=\w+=)', '&amp;', f['html'])
        soup = BeautifulSoup(text, 'html.parser')
        # сначала ссылки со страницы (настоящие), потом замена имени в адресе после переадресаций
        add(_eis_tabs(soup, f['url'], u) + _eis_docs_pages(f['url']))
        links = klod.doc_links(soup, f['url'], EXTS)
        links += [(0, x['name'] or x['url'], x['url']) for x in sources.eis_files(text, f['url'])]
        for pr, label, href in sorted(links, key=lambda x: x[0]):
            href = href.split('#')[0]
            if href not in seen and href.startswith(('http://', 'https://')):
                seen.add(href)
                found.append((label, href))
    if rad_err and not found:  # список файлов не получен — это не «файлов нет»
        return [], opened, 'rad_net' if rad_err == 'net' else 'page'
    return found[:MAX_FILES], opened, (None if opened else err)


def _safe_name(name, used):
    name = notify._cut(re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', str(name or '')).strip(' .')) or 'файл'
    base, dot, ext = name.rpartition('.')
    if not dot:
        base, ext = name, ''
    n, cand = 1, name
    while cand.lower() in used:
        n += 1
        cand = f'{base} ({n}).{ext}' if ext else f'{base} ({n})'
    used.add(cand.lower())
    return cand


def _why_skipped(code, room):
    """Причина для «Не вошли в архив.txt». room — сколько оставалось до MAX_TOTAL перед скачиванием."""
    if code == 'size':
        if room < MAX_FILE:
            return f'не поместился: не больше {MAX_TOTAL // 1048576} МБ на все файлы и {MAX_FILE // 1048576} МБ на один'
        return f'больше {MAX_FILE // 1048576} МБ'
    return {'time': 'не успел скачать', 'http': 'площадка не отдала файл', 'net': 'сбой сети или площадки',
            'html': 'площадка вместо файла отдала страницу (возможно, нужен вход)', 'markup': 'площадка отдала не документ',
            'blocked': 'адрес не разрешён для скачивания'}.get(code, 'не удалось скачать')


def _skipped_txt(skipped):
    """[(подпись, причина, адрес)] -> байты txt: UTF-8 с BOM и CRLF (Блокнот Windows), по строке на файл."""
    def one(s):  # подпись и адрес взяты со страницы площадки: без переводов строк и смены направления текста
        return notify._clean_name(' '.join(str(s).split()))
    lines = ['Эти файлы не вошли в архив. Скачайте их по ссылкам:']
    lines += [f'{one(label)[:200] or f"файл {i}"} — {why}' + (f' — {one(href).replace(" ", "%20")}' if href else '')
              for i, (label, why, href) in enumerate(skipped, 1)]
    return ('\r\n'.join(lines) + '\r\n').encode('utf-8-sig', 'replace')


def build_zip(sess, links, until):
    """Скачать файлы и собрать zip в памяти. -> (bytes или None, число файлов, размер, {код ошибки: сколько}).
    Файл больше MAX_FILE или не помещающийся в MAX_TOTAL пропускается ('size'); страница вместо файла (вход) — 'html'.
    Пропущенные и не начатые из-за времени перечисляются в SKIPPED_NAME внутри zip (в число файлов и размер не входит)."""
    buf, errs, total, n = io.BytesIO(), {}, 0, 0
    used = {SKIPPED_NAME.lower()}  # имя списка занято заранее: файл площадки с таким же именем получит «(2)»
    skipped = []
    with zipfile.ZipFile(buf, 'w') as z:
        for i, (label, href) in enumerate(links):
            if time.time() > until:
                errs['time'] = errs.get('time', 0) + 1
                skipped += [(l, _why_skipped('time', 0), h) for l, h in links[i:]]
                break
            room = max(MAX_TOTAL - total, 0)
            f = notify.fetch(sess, href, max_bytes=min(MAX_FILE, room), until=until)
            time.sleep(PAUSE)
            if 'err' in f:
                errs[f['err']] = errs.get(f['err'], 0) + 1
                code = 'time' if f['err'] == 'net' and time.time() >= until else f['err']  # срок вышел посреди файла
                skipped.append((label, _why_skipped(code, room), '' if code == 'blocked' else href))  # отклонённый адрес не предлагаем
                continue
            # РАД без имени в ответе: в адресе только uuid — берём fileName из JSON (подпись ссылки)
            name = f['name']
            if href.startswith(RAD_FILE) and not f['named']:
                # у fileName без расширения — то, что вывел _fname по типу содержимого
                name = label if re.search(r'\.(?=[0-9]*[A-Za-z])[A-Za-z0-9]{1,5}$', label) else label + os.path.splitext(name)[1]
            name = _safe_name(name, used)
            comp = zipfile.ZIP_STORED if name.lower().endswith(PACKED) else zipfile.ZIP_DEFLATED
            z.writestr(zipfile.ZipInfo(name, time.localtime(time.time())[:6]), f['data'], compress_type=comp)
            total += len(f['data'])
            n += 1
        if n and skipped:
            z.writestr(zipfile.ZipInfo(SKIPPED_NAME, time.localtime(time.time())[:6]), _skipped_txt(skipped),
                       compress_type=zipfile.ZIP_DEFLATED)
    return (buf.getvalue() if n else None), n, total, errs


def make(sess, urls, until=None):
    """Полный сбор по ссылкам закупки. -> {'ok': True, 'zip': bytes, 'n', 'size', 'miss'} или {'ok': False, 'err': код, ...}.
    Коды: 'page' (страница закупки не открылась), 'none' (на странице нет файлов), 'login' (площадка отдаёт страницу входа вместо
    файлов), 'net' (файлы не скачались: сеть, время)."""
    until = until or time.time() + SECONDS
    links, pages, perr = collect_links(sess, urls, until)
    stat = {'pages': pages, 'links': len(links)}
    if perr:
        return {'ok': False, 'err': {'html': 'login', 'rad_net': 'net'}.get(perr, 'page'), **stat}
    if not links:
        return {'ok': False, 'err': 'none', **stat}
    data, n, size, errs = build_zip(sess, links, until)
    stat['errs'] = errs
    if not data:
        return {'ok': False, 'err': 'login' if errs.get('html') else 'net', **stat}
    return {'ok': True, 'zip': data, 'n': n, 'size': len(data), 'miss': len(links) - n, **stat}


# ---------------------------------------------------------------- GitHub (ветка docs)
def _api(slug, path):
    return f'{notify.GH_API}/repos/{slug}/{path}'


def _hdr():
    return {'Authorization': 'Bearer ' + os.environ.get('GITHUB_TOKEN', ''), 'Accept': 'application/vnd.github+json'}


def _contents(slug, path):
    return _api(slug, 'contents/' + path)


_branch_ok = [False]


def ensure_branch(slug):
    """Ветка docs есть; нет — создаётся orphan-коммитом от дерева с одним README (корневого коммита main в ней нет)."""
    if _branch_ok[0]:
        return
    r = requests.get(_api(slug, f'git/ref/heads/{BRANCH}'), headers=_hdr(), timeout=30)
    if r.status_code == 404:
        _recreate(slug, [], 'Документация: ветка создана')
    elif r.status_code != 200:
        raise RuntimeError(f'GitHub: HTTP {r.status_code}')
    _branch_ok[0] = True


def _recreate(slug, keep, msg):
    """Orphan-коммит с деревом из keep ([(имя, sha блоба)]) + README; ref heads/docs создаётся или force-обновляется.
    Блобы уже в репозитории — новых не загружаем (кроме README)."""
    h = _hdr()
    b = requests.post(_api(slug, 'git/blobs'), headers=h, timeout=60, json={
        'content': 'Архивы документации закупок (создаются роботом, хранятся до 7 дней). Ветка пересоздаётся без истории.\n', 'encoding': 'utf-8'})
    b.raise_for_status()
    tree = [{'path': 'README.md', 'mode': '100644', 'type': 'blob', 'sha': b.json()['sha']}] + \
           [{'path': n, 'mode': '100644', 'type': 'blob', 'sha': sha} for n, sha in keep]
    t = requests.post(_api(slug, 'git/trees'), headers=h, timeout=60, json={'tree': tree})
    t.raise_for_status()
    c = requests.post(_api(slug, 'git/commits'), headers=h, timeout=60, json={'message': msg, 'tree': t.json()['sha'], 'parents': []})
    c.raise_for_status()
    ref = requests.patch(_api(slug, f'git/refs/heads/{BRANCH}'), headers=h, timeout=60, json={'sha': c.json()['sha'], 'force': True})
    if ref.status_code in (404, 422):
        ref = requests.post(_api(slug, 'git/refs'), headers=h, timeout=60, json={'ref': f'refs/heads/{BRANCH}', 'sha': c.json()['sha']})
    ref.raise_for_status()


def _status(slug, path):
    """(объект .json или None, sha)."""
    r = requests.get(_contents(slug, path), headers=_hdr(), params={'ref': BRANCH}, timeout=30)
    if r.status_code != 200:
        return None, None
    j = r.json()
    try:
        return json.loads(base64.b64decode(j.get('content') or '')), j['sha']
    except ValueError:
        return None, j.get('sha')


def _sha(slug, path):
    r = requests.get(_contents(slug, path), headers=_hdr(), params={'ref': BRANCH}, timeout=30)
    return r.json().get('sha') if r.status_code == 200 else None


def _put(slug, path, data, msg):
    ensure_branch(slug)
    for _ in range(3):
        body = {'message': msg, 'content': base64.b64encode(data).decode(), 'branch': BRANCH}
        sha = _sha(slug, path)
        if sha:
            body['sha'] = sha
        r = requests.put(_contents(slug, path), headers=_hdr(), json=body, timeout=PUT_TIMEOUT)
        if r.status_code < 300:
            return True
        if r.status_code not in (409, 422):
            log.warning('Документация: GitHub ответил %s при записи', r.status_code)
            return False
    return False


def _age(at, now=None):
    try:
        return (now or time.time()) - float(at)
    except (TypeError, ValueError):
        return None


def fresh(st, now=None):
    """Готовый архив моложе CACHE_HOURS."""
    a = _age((st or {}).get('at'), now)
    return bool(st and st.get('ok') and a is not None and 0 <= a < CACHE_HOURS * 3600)


def cleanup(slug, now=None):
    with WLOCK:
        return _cleanup(slug, now)


def _cleanup(slug, now=None):
    """Раз в сутки: есть файлы старше KEEP_DAYS (или .zip без .json, или ветка больше MAX_BRANCH) — ветка docs пересоздаётся
    orphan-коммитом только с живыми парами. История не копится. -> число отброшенных архивов."""
    now = now or time.time()
    r = requests.get(_contents(slug, ''), headers=_hdr(), params={'ref': BRANCH}, timeout=30)
    if r.status_code != 200 or not isinstance(r.json(), list):
        return 0
    files = {x['name']: x for x in r.json() if isinstance(x, dict) and x.get('type') == 'file'}
    live, dead = [], 0
    for name in sorted(files):
        if not name.endswith('.json') or name.endswith('.enc.json'):
            continue
        base = name[:-5]
        arc = base + ('.enc.json' if ITOGI_RE.fullmatch(base) else '.zip')  # у «Итогов» архив зашифрован (radar/itogi.py)
        st, _ = _status(slug, name)
        a = _age((st or {}).get('at'), now)
        if a is not None and a <= KEEP_DAYS * 86400 and arc in files:
            live += [name, arc]
        else:
            dead += 1
    orphans = [n for n in files if (n.endswith('.zip') and n[:-4] + '.json' not in files)
               or (n.endswith('.enc.json') and n[:-9] + '.json' not in files)]
    size = sum(files[n].get('size', 0) for n in live)
    total = sum(x.get('size', 0) for x in files.values())
    if not dead and not orphans and total <= MAX_BRANCH:
        return 0
    if size > MAX_BRANCH:  # и живые не помещаются — оставляем самые свежие нельзя без чтения всех .json; сбрасываем всё
        live = []
    _recreate(slug, [(n, files[n]['sha']) for n in live], 'Документация: пересоздание ветки')
    return dead + len(orphans)


def lookup_urls(pw, tender_id):
    """Адреса закупки по id (данные радара, найденные, архив) -> (список адресов, соль данных в base64) или ([], соль)."""
    from . import tgbot
    ctx = {}
    _d, salt = tgbot._data(pw, ctx)
    salt_b64 = base64.b64encode(salt).decode() if salt else ''
    for t, _w in tgbot._pool(pw, ctx):
        if t.get('id') == tender_id:
            return [u for u in dict.fromkeys([str(t.get('url') or ''), str(t.get('eisUrl') or '')]) if u.startswith(('http://', 'https://'))], salt_b64
    return [], salt_b64


def process(slug, pw, tender_id, sources, urls_of=None, req=''):
    """Один запрос с сайта. Возвращает код итога для журнала: 'ok', 'cache', 'unknown', 'login' …"""
    urls, salt_b64 = (urls_of or lookup_urls)(pw, tender_id)
    h = doc_hash(tender_id, salt_b64)
    base = f'{h}'
    st, _ = _status(slug, base + '.json')
    if fresh(st):
        log.info('Документация: готовый архив отдан повторно (%d файлов)', st.get('n', 0))
        if st.get('req') != req:  # сайт ждёт статус со своей отметкой запроса
            _put(slug, base + '.json', json.dumps({**st, 'req': req}).encode(), 'Документация: статус')
        return 'cache'
    now = time.time()
    if now - _last_fail.get(h, 0) < RETRY_PAUSE:  # старый статус ошибки не оставляем: сайт ждёт ответ на свой запрос
        _put(slug, base + '.json', json.dumps({'v': 1, 'ok': False, 'at': now, 'err': 'wait', 'req': req}).encode(), 'Документация: статус')
        return 'wait'
    if not urls:
        res = {'ok': False, 'err': 'unknown'}
    else:
        t0 = time.time()
        try:
            res = make(sources.session(), urls)
        except Exception as e:
            log.warning('Документация: сбой сбора (%s)', type(e).__name__)
            res = {'ok': False, 'err': 'net'}
        log.info('Документация: страниц %s, ссылок %s, файлов %s, МБ %.1f, пропущено %s, ошибки %s, итог %s, за %.0f с',
                 res.get('pages', 0), res.get('links', 0), res.get('n', 0), res.get('size', 0) / 1048576, res.get('miss', 0),
                 json.dumps(res.get('errs') or {}), 'ok' if res['ok'] else res['err'], time.time() - t0)
    meta = {'v': 1, 'ok': res['ok'], 'at': time.time(), 'req': req, **({'n': res['n'], 'size': res['size']} if res['ok'] else {'err': res['err']})}
    with WLOCK:
        try:
            put_ok = not res['ok'] or _put(slug, base + '.zip', res['zip'], 'Документация: архив')
        except Exception as e:  # тайм-аут или обрыв на большом теле: статус всё равно пишем, иначе сайт ждёт до конца
            log.warning('Документация: сбой записи архива (%s)', type(e).__name__)
            put_ok = False
        if not put_ok:
            meta = {'v': 1, 'ok': False, 'at': time.time(), 'err': 'net', 'req': req}
        _put(slug, base + '.json', json.dumps(meta).encode(), 'Документация: статус')
    if not meta['ok']:
        _last_fail[h] = time.time()
    return 'ok' if meta['ok'] else meta['err']


def known_ids(pw, ids):
    """Какие из id есть в данных радара, найденных или архиве (чужие id в очередь и в ветку docs не попадают)."""
    from . import tgbot
    ctx = {}
    pool = {t.get('id') for t, _w in tgbot._pool(pw, ctx)}
    return [i for i in ids if i in pool]


def _run(slug, pw, sources):
    while True:
        try:
            tid, req = _jobs.get(timeout=300)
        except queue.Empty:
            with _lock:
                if _jobs.empty():  # постановка идёт под тем же замком: либо увидим новое задание, либо она запустит нового работника
                    _worker[0] = None
                    return
            continue
        try:
            process(slug, pw, tid, sources, req=req)
            if time.time() - _clean[0] > CLEAN_EVERY:
                _clean[0] = time.time()
                n = cleanup(slug)
                if n:
                    log.info('Документация: удалено старых архивов %d', n)
        except Exception as e:
            log.warning('Документация: запрос не выполнен (%s)', type(e).__name__)
        finally:
            _busy.discard(tid)


def submit(slug, pw, ids, sources, req='', known_of=None):
    """Поставить запросы в очередь фонового потока (по одному; id, который уже в работе, игнорируется; неизвестный закупке id
    отбрасывается; очередь до QUEUE_MAX — лишнее пропускается). req — отметка времени запроса сайта (пишется в статус)."""
    ids = ids[:IDS_MAX]
    ok = (known_of or known_ids)(pw, ids)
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
        log.info('Документация: пропущено запросов %d (неизвестная закупка или очередь полна)', skipped)
