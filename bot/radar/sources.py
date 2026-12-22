"""Сборщики закупок с площадок. Каждый возвращает список словарей:
n — номер, t — название, c — заказчик, inn, pr — цена, cur, d — окончание подачи (ISO, МСК), reg — регион,
u — ссылка, law — тип торгов, m — способ/площадка, pub — дата объявления (ISO, МСК)."""
import re, time, html, datetime, logging, threading, os, json, hashlib, tempfile
from urllib.parse import urlencode, urljoin, urlsplit, parse_qs
import requests
from bs4 import BeautifulSoup
from . import anubis, paths

log = logging.getLogger('radar')
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
      'Chrome/131.0.0.0 Safari/537.36')
MSK = datetime.timezone(datetime.timedelta(hours=3))


RU_CA = ['https://gu-st.ru/content/lending/russian_trusted_root_ca_pem.crt',
         'https://gu-st.ru/content/lending/russian_trusted_sub_ca_pem.crt']
_bundle = None
_bundle_lock = threading.Lock()  # площадки опрашиваются в нескольких потоках: файл сертификатов создаёт один из них


def ca_bundle():
    """Сертификаты обычные + российского НУЦ Минцифры (ими подписаны ЕИС и ряд госсайтов)."""
    with _bundle_lock:
        return _ca_bundle()


def _ca_bundle():
    global _bundle
    if _bundle is not None:
        return _bundle
    import certifi, os
    path = paths.read_path('ca-bundle.pem')  # до переноса в var — прежний файл (не скачиваем заново)
    try:
        if not os.path.exists(path) or os.path.getsize(path) < 1000:
            path = paths.path('ca-bundle.pem')
            extra = b''
            for u in RU_CA:
                r = requests.get(u, timeout=30)
                r.raise_for_status()
                if b'BEGIN CERTIFICATE' not in r.content:
                    raise ValueError('не сертификат: ' + u)
                extra += b'\n' + r.content
            with open(certifi.where(), 'rb') as f:
                base = f.read()
            with open(path, 'wb') as f:
                f.write(base + extra)
        _bundle = path
    except Exception as e:
        log.warning('Российские корневые сертификаты не загружены (%s) — ЕИС может быть недоступна', e)
        _bundle = True
    return _bundle


def session():
    s = requests.Session()
    s.headers.update({'User-Agent': UA, 'Accept-Language': 'ru-RU,ru;q=0.9,en;q=0.5'})
    s.verify = ca_bundle()
    anubis.load(s)
    return s


FAST = False  # быстрый режим для поиска по запросу (бот, «Найти на площадках»): меньше повторов и короче ожидание

# ---------------------------------------------------------------- параллельный опрос площадок
PARALLEL = 3                  # сколько площадок опрашивается одновременно
SOFT_LIMIT = 15 * 60          # мягкий лимит на площадку, с: по нему площадка прекращает перебор слов и отдаёт собранное
_ctx = threading.local()      # у каждого потока: срок (deadline) и отметка «собрано не всё» (partial)


def begin(deadline=None, run_end=None, grace=None):
    _ctx.deadline, _ctx.run_end, _ctx.partial, _ctx.run_cut = deadline, run_end, '', False
    _ctx.grace = grace  # сколько collect() ждёт площадку после run_end (None — GRACE)


def too_late():
    """Результат площадки уже не будет принят: collect() перестал ждать (run_end + grace прошло) и отметил её «skip».
    Тогда площадка не должна менять и свои рабочие файлы (например, место перебора ЕИС)."""
    re_ = getattr(_ctx, 'run_end', None)
    g = getattr(_ctx, 'grace', None)
    return bool(re_) and time.time() > re_ + (GRACE if g is None else g)


def mark_partial(why):
    if not getattr(_ctx, 'partial', ''):
        _ctx.partial = why


def partial():
    return getattr(_ctx, 'partial', '')


def run_cut():
    """Площадку остановил лимит опроса (а не мягкий лимит площадки)."""
    return getattr(_ctx, 'run_cut', False)


def time_up():
    """Истёк ли срок площадки (мягкий лимит или лимит опроса). Вне collect() всегда False.
    Сборщики вызывают её только там, где при True прекращают перебор (break), поэтому отметка «собрано не всё»
    ставится, только если площадка действительно что-то не опросила."""
    d = getattr(_ctx, 'deadline', None)
    if d and time.time() > d:
        re_ = getattr(_ctx, 'run_end', None)
        if re_ and time.time() > re_:
            _ctx.run_cut = True
            mark_partial('лимит опроса')
        else:
            mark_partial('мягкий лимит площадки')
        return True
    return False


GRACE = 60  # сколько ждать площадку после конца лимита опроса, с; дальше она считается пропущенной


def collect(names, kw, cu, inn, run_end=None, soft=None, workers=None, sources=None, grace=None):
    """Опросить площадки names параллельно (workers потоков-демонов, у каждой площадки своя сессия).
    soft — мягкий лимит площадки, с: одно число для всех или словарь {площадка: с} (кого нет в словаре — SOFT_LIMIT).
    Возвращает {площадка: результат} в порядке names, где результат — один из:
      ('ok', закупки, причина неполноты или '', секунды, остановлена_лимитом_опроса)
      ('err', исключение, traceback, секунды)
      ('skip', причина) — опрос не начат до конца лимита опроса или не закончился к run_end + grace.
    Зависшая площадка не держит прогон: её поток — демон, результат не ждём и в данные не берём."""
    import traceback
    sources = SOURCES if sources is None else sources
    soft = SOFT_LIMIT if soft is None else soft
    soft_of = (lambda n: soft.get(n, SOFT_LIMIT)) if isinstance(soft, dict) else (lambda n: soft)  # число или {площадка: с}
    grace = GRACE if grace is None else grace
    names = list(dict.fromkeys(x for x in names if x in sources and x not in DISABLED))
    if not names:
        return {}

    def one(name):
        if run_end and time.time() > run_end:
            return ('skip', 'лимит опроса истёк до начала')
        t0 = time.time()
        sl = soft_of(name)
        dl = t0 + sl if sl else None
        if run_end:
            dl = min(dl, run_end) if dl else run_end
        begin(dl, run_end, grace)
        try:
            raw = sources[name](session(), kw, cu, inn)
            if partial():  # сборщик сам прервал перебор по time_up(); закончившая целиком, но поздно, — не неполная
                log.warning('%s: %s — перебор остановлен через %.0f с, собранное (%d) сохранено',
                            name, partial(), time.time() - t0, len(raw))
            return ('ok', raw, partial(), time.time() - t0, run_cut())
        except Exception as e:
            return ('err', e, traceback.format_exc(limit=4), time.time() - t0)
        finally:
            begin(None)

    queue, results, lock, all_done = list(names), {}, threading.Lock(), threading.Event()

    def worker():
        while True:
            with lock:
                if not queue:
                    return
                name = queue.pop(0)
            r = one(name)
            with lock:
                results[name] = r
                if len(results) == len(names):
                    all_done.set()

    for i in range(min(workers or PARALLEL, len(names))):
        threading.Thread(target=worker, name=f'src-{i}', daemon=True).start()
    all_done.wait(None if not run_end else max(0.0, run_end + grace - time.time()))
    with lock:
        queue.clear()  # не начатые площадки уже не начинать
        out = {}
        for name in names:
            out[name] = results.get(name) or ('skip', 'не уложилась в лимит опроса')
            if name not in results:
                log.warning('%s: не уложилась в лимит опроса — пропущена, прежние закупки сохранены', name)
    return out


def get(s, url, tries=4, **kw):
    kw.setdefault('timeout', 40)
    if FAST:
        tries, kw['timeout'] = min(tries, 2), min(kw['timeout'], 9)
    for i in range(tries):
        try:
            r = s.get(url, **kw)
            if r.status_code in (429, 502, 503, 504):
                raise requests.HTTPError(f'HTTP {r.status_code}', response=r)
            if r.status_code == 403 and not anubis.is_challenge(r.text):
                # 403 без страницы проверки: чаще всего устарел cookie проверки браузера — сбрасываем и пробуем заново
                host = url.split('/')[2]
                for c in [c for c in s.cookies if host.endswith(c.domain.lstrip('.'))]:
                    s.cookies.clear(c.domain, c.path, c.name)
                raise requests.HTTPError(f'403 Client Error: Forbidden for url: {url}', response=r)
            if not anubis.is_challenge(r.text):
                r.raise_for_status()
            if anubis.is_challenge(r.text):
                ok, info = anubis.solve(s, r)
                log.info('%s: проверка браузера %s', url.split('/')[2], info)
                if not ok:
                    raise RuntimeError('проверка браузера не пройдена: ' + info)
                r = s.get(url, **kw)
                r.raise_for_status()
                if anubis.is_challenge(r.text):
                    raise RuntimeError('проверка браузера: после ответа сайт снова показывает проверку')
            return r
        except Exception as e:
            if i == tries - 1:
                raise
            time.sleep(1 if FAST else (20 if status_of(e) == 403 else 4) * (i + 1))


def status_of(e):
    """Код HTTP-ответа из исключения requests (None для таймаута, обрыва и прочего)."""
    r = getattr(e, 'response', None)
    return getattr(r, 'status_code', None)


def post(s, url, tries=3, **kw):
    kw.setdefault('timeout', 40)
    for i in range(tries):
        try:
            r = s.post(url, **kw)
            r.raise_for_status()
            return r
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))


def post_json(s, url, tries=4, **kw):
    """POST и разбор JSON. Если площадка вместо JSON отдала страницу (проверка браузера, сбой) — проходим проверку
    или ждём и повторяем."""
    for i in range(tries):
        r = post(s, url, **kw)
        if anubis.is_challenge(r.text):
            ok, info = anubis.solve(s, r)
            log.info('%s: проверка браузера %s', url.split('/')[2], info)
            continue
        try:
            return r.json()
        except ValueError:
            if i == tries - 1:
                raise RuntimeError(f'ответ не JSON (HTTP {r.status_code}, {len(r.text)} байт): ' + ' '.join(r.text[:120].split()))
            time.sleep(1 if FAST else 10 * (i + 1))
    raise RuntimeError('проверка браузера не пройдена')


def num(x):
    if x is None:
        return None
    s = re.sub(r'[^\d,.]', '', str(x))
    if not s:
        return None
    if ',' in s and '.' in s:
        s = s.replace(',', '') if s.rfind('.') > s.rfind(',') else s.replace('.', '').replace(',', '.')
    else:
        s = s.replace(',', '.')
    try:
        v = float(s)
        return v if v > 0 else None
    except ValueError:
        return None


def ru_date(s, default_time='23:59'):
    m = re.search(r'(\d\d)\.(\d\d)\.(\d{4})(?:\s*(?:в\s*)?(\d\d:\d\d))?', s or '')
    if not m:
        return ''
    return f'{m[3]}-{m[2]}-{m[1]}T{m[4] or default_time}:00+03:00'


SAMPLE_KEYS = {}  # площадка → поля первой закупки (для журнала: проверить, откуда берётся дата объявления)


def sample(name, x):
    if name not in SAMPLE_KEYS and isinstance(x, dict):
        SAMPLE_KEYS[name] = sorted(k + ('{' + ','.join(sorted(v)) + '}' if isinstance(v, dict) else '') for k, v in x.items())


def any_date(v, default_time='00:00'):
    """Дата из любого формата площадки → ISO с часовым поясом МСК (или '')."""
    if not v:
        return ''
    if isinstance(v, dict):
        d = v.get('date') or v.get('value') or ''
        return f"{d}T{(v.get('time') or default_time)[:5]}:00+03:00" if re.match(r'\d{4}-\d\d-\d\d$', str(d)) else any_date(d, default_time)
    if isinstance(v, (int, float)) and v > 1e9:
        return datetime.datetime.fromtimestamp(v / 1000 if v > 1e11 else v, MSK).isoformat(timespec='seconds')
    v = str(v).strip()
    if re.match(r'\d{4}-\d\d-\d\d', v):
        return v if 'T' in v or ' ' in v else v + 'T' + default_time + ':00+03:00'
    return ru_date(v, default_time)


def first_date(x, *keys):
    for k in keys:
        cur = x
        for part in k.split('.'):
            cur = cur.get(part) if isinstance(cur, dict) else None
        d = any_date(cur)
        if d:
            return d
    return ''


def is_open(d):
    if not d:
        return True
    try:
        dt = datetime.datetime.fromisoformat(d.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=MSK)
        return dt > datetime.datetime.now(datetime.timezone.utc)
    except ValueError:
        return True


# ---------------------------------------------------------------- ЕИС (zakupki.gov.ru): 44-ФЗ, 223-ФЗ, 615 ПП
EIS = 'https://zakupki.gov.ru'


def _eis_page(s, q, page, any_stage=False, tries=4):
    p = {'searchString': q, 'morphology': 'on', 'search-filter': 'Дате размещения', 'pageNumber': page,
         'sortDirection': 'false', 'recordsPerPage': '_50', 'showLotsInfoHidden': 'false', 'sortBy': 'UPDATE_DATE',
         'fz44': 'on', 'fz223': 'on', 'ppRf615': 'on', 'af': 'on', 'currencyIdGeneral': '-1'}
    if any_stage:  # поиск по номеру: и завершённые, и отменённые
        p.update({'ca': 'on', 'pc': 'on', 'pa': 'on'})
    r = get(s, EIS + '/epz/order/extendedsearch/results.html?' + urlencode(p), tries=tries)
    soup = BeautifulSoup(r.text, 'html.parser')
    out = []
    for b in soup.select('div.search-registry-entry-block'):
        a = b.select_one('.registry-entry__header-mid__number a')
        if not a:
            continue
        number = re.sub(r'\D', '', a.get_text())
        law = ' '.join(b.select_one('.registry-entry__header-top__title').get_text().split()) if b.select_one('.registry-entry__header-top__title') else ''
        title = cust = inn = kpp = ''
        for blk in b.select('.registry-entry__body-block'):
            ttl = blk.select_one('.registry-entry__body-title')
            ttl = ttl.get_text(strip=True) if ttl else ''
            if 'Объект' in ttl:
                v = blk.select_one('.registry-entry__body-value')
                title = ' '.join(v.get_text().split()) if v else ''
            elif 'Заказчик' in ttl or 'Организация' in ttl:
                v = blk.select_one('.registry-entry__body-href a') or blk.select_one('.registry-entry__body-href')
                cust = ' '.join(v.get_text().split()) if v else ''
                # 223-ФЗ: ссылка на заказчика «/epz/organization/view223/info.html?&inn=…&kpp=…» — по ним регион (geo.py)
                qs = parse_qs(urlsplit(v.get('href') or '').query) if v is not None and v.name == 'a' else {}
                if not inn:  # первый блок — заказчик; блок организатора ИНН/КПП заказчика не затирает
                    inn = next((x for x in qs.get('inn', []) if re.fullmatch(r'\d{10}|\d{12}', x)), '')
                    kpp = next((x for x in qs.get('kpp', []) if re.fullmatch(r'\d{9}', x)), '') if inn else ''
        price = b.select_one('.price-block__value')
        dl = pub = ''
        for db in b.select('.data-block__title'):
            v = db.find_next(class_='data-block__value')
            if 'Окончание' in db.get_text():
                dl = ru_date(v.get_text() if v else '')
            elif 'Размещено' in db.get_text():
                pub = ru_date(v.get_text() if v else '', '00:00')
        lawtype = '44-ФЗ' if '44' in law else ('223-ФЗ' if '223' in law else ('615 ПП РФ' if '615' in law else law[:20]))
        out.append(dict(n=number, t=title, c=cust, inn=inn, kpp=kpp, pr=num(price.get_text()) if price else None, cur='RUB', d=dl, pub=pub,
                        u=urljoin(EIS, a.get('href', '')), law=lawtype, m='ЕИС · ' + re.sub(r'^\S+\s*', '', law)))
    return out


EIS_MAX_403 = 3      # столько 403 подряд — площадка завершается досрочно (собранное возвращается)
EIS_MAX_ERRORS = 6   # столько любых ошибок подряд — то же самое (сайт лежит, нет смысла перебирать все слова)
EIS_PAUSE = 1.2      # пауза между запросами, с


EIS_REPASS_EVERY = 120  # не проходить проверку браузера заново чаще, с
_eis_last_repass = 0.0


def _eis_repass(s):
    """После 403: сбросить cookie проверки браузера ЕИС и пройти проверку заново (решатель Anubis — внутри get()).
    Не чаще раза в EIS_REPASS_EVERY секунд."""
    global _eis_last_repass
    if time.time() - _eis_last_repass < EIS_REPASS_EVERY:
        log.info('ЕИС: проверка браузера проходилась меньше %d с назад — не повторяю', EIS_REPASS_EVERY)
        return
    _eis_last_repass = time.time()
    host = EIS.split('/')[2]
    for c in [c for c in s.cookies if host.endswith(c.domain.lstrip('.'))]:
        s.cookies.clear(c.domain, c.path, c.name)
    try:
        get(s, EIS + '/epz/main/public/home.html', tries=1)
        log.info('ЕИС: cookie сброшены, проверка браузера пройдена заново')
    except Exception as e:
        log.warning('ЕИС: повторная проверка браузера не удалась: %s', str(e)[:200])


EIS_429_PAUSE = 90     # при ответе 429 (слишком много запросов) — подождать столько секунд и повторить тот же запрос
EIS_429_RETRIES = 2    # столько таких пауз за прогон; дальше 429 — обычная ошибка
EIS_PAUSE_MAX = 5.0    # после паузы по 429 пауза между запросами удваивается, но не больше этого, с
EIS_CURSOR = 'eis-cursor.json'  # RADAR_VAR: с какого запроса начать следующий прогон (перебор по кругу)


def _time_left():
    """Сколько секунд осталось до срока площадки (None — срока нет)."""
    d = getattr(_ctx, 'deadline', None)
    return None if not d else d - time.time()


def _eis_key(qs):
    return hashlib.sha256(json.dumps(qs, ensure_ascii=False).encode('utf-8')).hexdigest()[:16]


def _eis_cursor_load(qs):
    """Индекс запроса, с которого начать: из RADAR_VAR/eis-cursor.json (с запасным чтением прежнего места).
    Файла нет, он битый или список запросов другой — 0."""
    try:
        with open(paths.read_path(EIS_CURSOR), encoding='utf-8') as f:
            c = json.load(f)
        n = c.get('next') if isinstance(c, dict) and c.get('key') == _eis_key(qs) else 0
        return n if isinstance(n, int) and not isinstance(n, bool) and 0 <= n < len(qs) else 0
    except FileNotFoundError:
        return 0
    except Exception as e:
        log.warning('ЕИС: место прошлого прогона не прочитано (%s) — начинаю с начала', str(e)[:200])
        return 0


def _eis_err(e):
    """Ошибка запроса для журнала (уходит в публичную ветку diag): без адреса — в нём текст запроса или ИНН."""
    code = status_of(e)
    if code:
        return f'HTTP {code}'
    return re.sub(r'https?://\S+|/epz/\S+', '<адрес>', str(e))[:200]


def _eis_cursor_save(qs, nxt):
    tmp = None
    try:
        path = paths.path(EIS_CURSOR)
        fd, tmp = tempfile.mkstemp(prefix='.eis-cursor.', suffix='.tmp', dir=os.path.dirname(path) or '.')
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump({'key': _eis_key(qs), 'next': nxt,
                       'at': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')}, f)
        os.replace(tmp, path)
        tmp = None
    except Exception as e:
        log.warning('ЕИС: место для следующего прогона не сохранено: %s', str(e)[:200])
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def eis(s, kw, cu, inn):
    """Ошибка отдельного запроса не теряет собранное: запрос пропускается и записывается в журнал. После EIS_MAX_403
    ответов 403 подряд площадка завершается досрочно и возвращает собранное (площадка отмечается как неполная:
    прежние закупки ЕИС сохраняются). Если не удался ни один запрос — исключение, как раньше («не ответила»).

    Перебор по кругу: ЕИС часто останавливает робота ответами 429/403 на середине списка, поэтому следующий прогон
    начинает с первого непроверенного запроса (RADAR_VAR/eis-cursor.json), а не с начала, — так за несколько
    прогонов проверяются все запросы. Ответ 429 сначала пережидается (EIS_429_PAUSE, не больше EIS_429_RETRIES раз
    за прогон), запрос повторяется. В быстром режиме (FAST, поиск по запросу из бота) место не запоминается и 429 не пережидается."""
    qs = list(kw) + list(inn)
    if not qs:
        return []
    m = len(qs)
    start = 0 if FAST else _eis_cursor_load(qs)
    if not FAST:
        log.info('ЕИС: начинаю с запроса %d из %d', start + 1, m)  # без текста: журнал публичный
    res, done, errors, row403, row_err, last = [], 0, 0, 0, 0, None
    stop, pause, waits429 = '', EIS_PAUSE, 0
    stop_at, streak_from = None, None  # stop_at — номер (от start) первого непроверенного запроса; streak_from — начало ошибок подряд
    for j in range(m):
        q = qs[(start + j) % m]
        if time_up():
            stop_at = j if streak_from is None else streak_from
            break
        page, complete = 1, True
        while page <= 2:
            if time_up():
                complete = False
                break
            try:
                items = _eis_page(s, q, page, tries=2)
            except Exception as e:
                if status_of(e) == 429 and not FAST and waits429 < EIS_429_RETRIES:
                    left = _time_left()
                    if left is not None and left < EIS_429_PAUSE + pause:
                        log.warning('ЕИС: ответ 429 (слишком много запросов), до конца лимита площадки меньше паузы — останавливаюсь')
                        stop, complete = 'ответ 429 в конце лимита', False
                        mark_partial('ответ 429')
                        break
                    waits429 += 1
                    pause = min(pause * 2, EIS_PAUSE_MAX)
                    log.warning('ЕИС: ответ 429 (слишком много запросов) на запросе %d из %d — пауза %d с, затем повтор (пауза %d из %d)',
                                (start + j) % m + 1, m, EIS_429_PAUSE, waits429, EIS_429_RETRIES)
                    time.sleep(EIS_429_PAUSE)
                    continue  # та же страница того же запроса
                errors, row_err, last = errors + 1, row_err + 1, e
                if streak_from is None:
                    streak_from = j
                is403 = status_of(e) == 403
                if is403:
                    row403 += 1
                log.warning('ЕИС: запрос %d из %d, стр. %d не выполнен: %s', (start + j) % m + 1, m, page, _eis_err(e))
                if row403 >= EIS_MAX_403:
                    stop = f'{row403} ответа 403 подряд'
                elif row_err >= EIS_MAX_ERRORS:
                    stop = f'{row_err} ошибок подряд'
                elif is403:
                    _eis_repass(s)
                time.sleep(pause)
                break
            done += 1
            row403 = row_err = 0
            streak_from = None
            res += items
            time.sleep(pause)
            if len(items) < 50:
                break
            page += 1
        if stop or not complete:
            # остановка (ошибки подряд, лимит времени, 429 в конце лимита): следующий прогон начнёт с этого запроса,
            # а если перед ним были ошибки подряд — с первого из них (они тоже не проверены)
            stop_at = j if streak_from is None else streak_from
            break
    if not FAST:
        nxt = 0 if stop_at is None else (start + stop_at) % m
        if too_late():  # collect() уже отметил ЕИС пропущенной: собранное не войдёт в данные — место не сдвигаем
            log.warning('ЕИС: закончила после конца лимита опроса, результат не принят — место перебора не меняю')
        else:
            _eis_cursor_save(qs, nxt)
            log.info('ЕИС: проверено запросов %d из %d, следующий прогон начнёт с %d', m if stop_at is None else stop_at, m, nxt + 1)
    if errors and not done:
        # в журнал (публичная ветка diag) — без адреса: в нём текст запроса или ИНН; тип и код ответа сохраняются
        msg = "ЕИС: ни один запрос не выполнен, последняя ошибка: " + _eis_err(last)
        if isinstance(last, requests.HTTPError):
            raise requests.HTTPError(msg, response=last.response) from None
        raise RuntimeError(msg) from None
    if stop:
        log.warning('ЕИС: %s — площадка завершена досрочно, собранное (%d) сохранено', stop, len(res))
    if errors:
        mark_partial(f'ошибок запросов: {errors}' + (f', {stop}' if stop else ''))
        log.warning('ЕИС: запросов выполнено %d, с ошибкой %d', done, errors)
    return res


# ---------------------------------------------------------------- ТЭК-Торг
TT_SECTIONS = {}  # раздел ТЭК-Торг → [число закупок, пример поля etp] (для журнала)
EIS_SEARCH = 'https://zakupki.gov.ru/epz/order/extendedsearch/results.html?searchString='
EIS_NOTICE223 = 'https://zakupki.gov.ru/223/purchase/public/purchase/info/common-info.html?regNumber='  # так ссылается сама выдача ЕИС 223-ФЗ


def eis_number(n):
    """Реестровый номер ЕИС (11 цифр — 223-ФЗ, 19 — 44-ФЗ) или ''."""
    n = re.sub(r'\s|№', '', str(n or ''))
    return n if re.fullmatch(r'\d{11}|\d{19}', n) else ''


def eis_link(n):
    """Ссылка на закупку в ЕИС по реестровому номеру или ''. 223-ФЗ (11 цифр) — карточка извещения
    223/purchase/public/purchase/info/common-info.html?regNumber=…; 44-ФЗ (19 цифр) — поиск по номеру: адрес карточки 44-ФЗ зависит от способа
    закупки (ea20, ok20, zk20…), а способ по номеру не узнать; поиск ЕИС выдаёт ровно эту закупку со ссылкой на карточку."""
    n = re.sub(r'\s|№', '', str(n or ''))
    if not re.fullmatch(r'\d{11,19}', n):
        return ''
    return (EIS_NOTICE223 if len(n) == 11 else EIS_SEARCH) + n  # прочие длины (615 ПП и т. п.) — тоже поиск, как раньше


def tektorg(s, kw, cu, inn):
    """Разделы bi_* — «закупки других площадок», которые ТЭК-Торг только показывает. Их страницы на ТЭК-Торг
    часто пишут «Эта процедура более недоступна», поэтому ссылка ведёт в ЕИС по реестровому номеру (eis_link)."""
    res = []
    for q in kw + cu + inn:
        if time_up():
            break
        for page in (1, 2, 3):
            if time_up():
                break
            j = post_json(s, 'https://www.tektorg.ru/api/getProcedures', json={'params': {'name': q, 'page': page, 'sort': 'actual', 'limit': 50}})
            for x in j.get('data') or []:
                sample('ТЭК-Торг', x)
                sec = x.get('sectionAlias') or ''
                rn = str(x.get('registryNumber') or '').strip()
                agg = sec.startswith('bi')
                ts = TT_SECTIONS.setdefault(sec or '?', [0, ''])
                ts[0] += 1
                if not ts[1] and x.get('etp'):
                    ts[1] = str(x.get('etp'))[:120]
                u = (agg and eis_link(rn)) or f'https://www.tektorg.ru/{sec}/procedures/{x.get("id")}'
                res.append(dict(agg=agg, n=x.get('registryNumber'), t=x.get('title'), c=re.sub(r'^.*?«(.*)»$', r'\1', x.get('organizerName') or ''),
                                inn=x.get('inn') or '', kpp=str(x.get('kpp') or ''), pr=num(x.get('sumPrice')), cur='RUB', d=(x.get('dates') or {}).get('dateEndRegistration') or '',
                                u=u, law='44-ФЗ' if '44' in sec else '223-ФЗ / коммерческие',
                                m='ТЭК-Торг · ' + (x.get('typeName') or ''), okpd=x.get('okpd2') or '',
                                pub=first_date(x, 'datePublished', 'publishedAt', 'dates.datePublished', 'dates.datePublication', 'dates.dateCreate',
                                               'dates.dateStartRegistration', 'dates.dateStart', 'dateStart')))
            if page >= (j.get('totalPages') or 1):
                break
            time.sleep(0.4)
    return res


# ---------------------------------------------------------------- B2B-Center
def b2b(s, kw, cu, inn):
    res = []
    for q in kw + cu:
        if time_up():
            break
        p = {'query': q, 'fz_type': '', 'company_type': '', 'mod_derivatives': '1', 'mod_phrase': '0', 'page': '1', 'page_size': '50',
             'sort': '', 'macro_trade_type': 'buy', 'tab': 'actual', 'is_seo': '0'}
        j = get(s, 'https://www.b2b-center.ru/site/api/v1/market-search/?' + urlencode(p), headers={'Accept': 'application/json'}).json()
        for x in j.get('trades') or []:
            sample('B2B-Center', x)
            txt = lambda h: html.unescape(re.sub('<[^>]+>', '', h or '')).strip()
            res.append(dict(n=str(x.get('trade_id')), t=txt(x.get('description')), c=txt(x.get('org_name_short')), pr=num(x.get('price')),
                            cur='RUB', d=ru_date(x.get('date_actual')), reg=x.get('region') or '',
                            u='https://www.b2b-center.ru' + str(x.get('url') or '').split('#')[0], law='Коммерческие', m='B2B-Center',
                            pub=first_date(x, 'date_published', 'date_publication', 'date_start', 'date_create', 'date_created', 'published_at', 'date')))
        time.sleep(0.4)
    return res


# ---------------------------------------------------------------- РАД (tender.lot-online.ru, 223-ФЗ Россети и др.)
def _rad_hash(s):
    h = get(s, 'https://tender.lot-online.ru/').text
    m = re.search(r'hash["\']?\s*[:=]\s*["\']([A-Za-z0-9]{6,20})', h)
    if m:
        return m[1]
    for src in re.findall(r'src="([^"]+\.js)"', h)[:15]:
        try:
            js = get(s, urljoin('https://tender.lot-online.ru/', src), tries=1).text
            m = re.search(r'hash["\']?\s*[:=]\s*["\']([A-Za-z0-9]{6,20})', js)
            if m:
                return m[1]
        except Exception:
            pass
    return ''


def rad(s, kw, cu, inn):
    res, h = [], None
    for q in kw + inn:
        if time_up():
            break
        for page in range(5):
            if time_up():
                break
            p = {'limit': '100', 'page': str(page), 'search': q, 'sort': 'publicationDate', 'statusGroup': 'DEMANDS_STARTED'}
            if h:
                p['hash'] = h
            try:
                r = get(s, 'https://tender.lot-online.ru/api-gateway/indexer/api/lots/query-extended?' + urlencode(p), tries=1)
                j = r.json()
            except Exception:
                if h is None:
                    h = _rad_hash(s)
                    p['hash'] = h
                    j = get(s, 'https://tender.lot-online.ru/api-gateway/indexer/api/lots/query-extended?' + urlencode(p)).json()
                else:
                    raise
            for x in j.get('data') or []:
                sample('РАД', x)
                dd = x.get('demandEndDate') or {}
                num_ = x.get('eisNumber') or x.get('etpNumber')
                res.append(dict(n=num_, t=x.get('title'), c=x.get('organizationTitle') or '', inn=x.get('organizationInn') or x.get('customerInn') or '',
                                pr=num(x.get('price')), cur=x.get('currencyCode') or 'RUB', d=f"{dd['date']}T{dd['time']}+03:00" if dd.get('date') else '',
                                reg=x.get('customerOkato') or '', u=f'https://tender.lot-online.ru/procedure?procedureNumber={num_}&lotNumber={x.get("lotNumber") or 1}',
                                law='223-ФЗ' if x.get('eisNumber') else 'Коммерческие', m='РАД · ' + (x.get('purchaseMethod') or ''),
                                form=' · '.join(str(x[k]) for k in ('offerType', 'purchaseCategory') if isinstance(x.get(k), str) and x[k]),  # форма закупки (для smart.prequal)
                                pub=first_date(x, 'publicationDate', 'publishDate', 'demandStartDate', 'createDate')))
            if len(j.get('data') or []) < 100:
                break
        time.sleep(0.4)
    return res


# ---------------------------------------------------------------- Bidzaar (выгружаем все открытые)
def bidzaar(s, kw, cu, inn):
    res = []
    for page in range(1, 61):
        if time_up():
            break
        p = {'paging.page': page, 'paging.size': 100, 'sorting.key': 'publishDate', 'sorting.direction': 'desc', 'logic': 'and',
             'filters[0].operator': 'in', 'filters[0].field': 'status', 'filters[0].value': '[1]',
             'filters[1].operator': 'eq', 'filters[1].field': 'procedureType', 'filters[1].value': '1'}
        j = get(s, 'https://bidzaar.com/api/process/light/procedures/available?' + urlencode(p)).json()
        items = j.get('items') or []
        for x in items:
            sample('Bidzaar', x)
            res.append(dict(n=str(x.get('number')), t=x.get('name'), pub=first_date(x, 'publishDate', 'publicationDate', 'createdDate', 'createDate'), c=x.get('companyName') or '', d=x.get('acceptanceEndDate') or '',
                            reg=', '.join(a.get('region') or '' for a in x.get('deliveryAddresses') or []),
                            u='https://bidzaar.com/process/light/' + str(x.get('id')), law='Коммерческие', m='Bidzaar'))
        if len(items) < 100:
            break
        time.sleep(0.3)
    return res


# ---------------------------------------------------------------- ЭТП ТМК (zakupki.tmk-group.com, закупки Группы ТМК)
# robots.txt площадки (Disallow: /) по решению владельца не соблюдаем, но: только открытая часть без входа, капчу и защиту
# не обходим, при 403/429/капче/ответе не JSON — прекращаем обход (mark_partial), ретраев нет, пауза 2 с между запросами.
TMK = 'https://zakupki.tmk-group.com'
TMK_PAUSE = 2


def _utc_key(d):
    try:
        dt = datetime.datetime.fromisoformat(d.replace('Z', '+00:00'))
        return (dt if dt.tzinfo else dt.replace(tzinfo=MSK)).timestamp()
    except ValueError:
        return 0


def in_collect():
    """Вызвана ли площадка из collect() (там всегда begin()). Поиск по запросу (archive.search_*, потоки без begin()) — нет."""
    return hasattr(_ctx, 'deadline')


def tmk(s, kw, cu, inn):
    """Поиск по запросу (вне collect() или S.FAST): серверный фильтр query и одна страница (25), статус 2.
    Обычный прогон (collect): все закупки со статусом «приём заявок»; отбор по словам и заказчикам делает общий matcher (как у Bidzaar).
    ИНН и регион в API нет: «только Россия» проверяет общий geo.foreign_reason (по валюте и тексту)."""
    search = (not in_collect() or FAST) and bool(kw)
    res, seen, seen_n, total = [], set(), set(), None
    hdr = {'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest', 'Referer': TMK + '/'}

    def stop(why):
        log.warning('ЭТП ТМК: обход остановлен (%s), собрано %d', why, len(res))
        mark_partial('ЭТП ТМК: ' + why)
        return res

    try:
        r = s.get(TMK + '/', timeout=30)  # выдаёт куки
        if r.status_code != 200:
            return stop(f'HTTP {r.status_code}')
        for page in range(1 if search else 60):
            if time_up():
                break
            time.sleep(TMK_PAUSE)
            flt = {'start': page * 25, 'limit': 25, 'sort': 'date_published', 'dir': 'DESC', 'status': 2}
            if search:
                flt['query'] = str(kw[0])
            body = {'action': 'Procedure', 'method': 'list', 'type': 'rpc', 'tid': 1, 'data': [flt]}
            r = s.post(TMK + '/index.php?rpctype=direct&module=default', json=body, headers=hdr, timeout=30)
            if r.status_code != 200:
                return stop(f'HTTP {r.status_code}')
            try:
                j = r.json()
                result = j['result']
                items = result['procedures']
                total = int(result['totalCount'])
            except (ValueError, KeyError, TypeError):
                return stop('ответ не JSON или без списка')
            for x in items:
                if not isinstance(x, dict) or x.get('id') in seen or (x.get('registry_number') and x['registry_number'] in seen_n):
                    continue
                seen.add(x.get('id'))
                seen_n.add(x.get('registry_number'))
                sample('ЭТП ТМК', x)
                title = ' '.join(str(x.get('title') or '').split())
                lots = [l for l in x.get('lots') or [] if isinstance(l, dict)]
                subj = []
                for l in lots:
                    sb = ' '.join(str(l.get('subject') or '').split())
                    if sb and sb != title and sb not in subj:
                        subj.append(sb)
                if subj:
                    title = (title + ': ' if title else '') + '; '.join(subj)
                opened = [l for l in lots if l.get('status') == 2]
                prs = [v for v in (num(l.get('start_price')) for l in opened) if v]
                pr = sum(prs) if prs else num(x.get('total_price'))  # сумма цен открытых лотов; «0.00» — цена не раскрыта, num() даёт None
                dates = [d for d in (any_date(l.get('date_end_registration')) for l in (opened or lots)) if d]
                res.append(dict(n=str(x.get('registry_number') or x.get('id')), t=title, c=x.get('short_name') or '', pr=pr,
                                cur=x.get('currency_name') or 'RUB', d=max(dates, key=_utc_key) if dates else '',
                                reg='', u=f"{TMK}/#com/procedure/view/procedure/{x.get('id')}", law='Коммерческие', m='ЭТП ТМК',
                                pub=any_date(x.get('date_published'))))
            if search or (page + 1) * 25 >= total:
                break
            if not items:
                return stop('пустая страница')
    except requests.RequestException as e:
        return stop('сбой сети ' + type(e).__name__)
    return res


# ---------------------------------------------------------------- Tender.Pro
def tenderpro(s, kw, cu, inn):
    res = []
    for q in kw + cu:
        if time_up():
            break
        isc = q in cu
        p = {'sid': '', 'company_id': '', 'face_id': '0', 'order': '3', 'filtered': '1', 'ftext': '', 'tender_id': '',
             'tender_name': '' if isc else q, 'company_name': q if isc else '', 'good_name': '', 'tender_type': '100', 'tender_state': '1',
             'country': '1', 'region': '0_0', 'basis': '1', 'okved': '', 'dateb': '', 'datee': '', 'dateb2': '', 'datee2': ''}
        soup = BeautifulSoup(get(s, 'https://www.tender.pro/api/tenders/list?' + urlencode(p)).text, 'html.parser')
        for tr in soup.select('table tr')[1:]:
            c = [' '.join(td.get_text().split()) for td in tr.find_all('td')]
            if len(c) < 7 or not c[0].isdigit():
                continue
            mc = re.search(r'Создан:\s*(\d\d\.\d\d\.\d{4})', c[1])
            res.append(dict(n=c[0], t=re.sub(r'ID:\d+Создан:.*$', '', c[1]).strip(), c=c[6], d=ru_date(c[3]), pub=ru_date(mc[1], '00:00') if mc else '',
                            u=f'https://www.tender.pro/api/tender/{c[0]}/view_public', law='Коммерческие', m='Tender.Pro'))
        time.sleep(0.5)
    return res


# ---------------------------------------------------------------- Фабрикант
# Ссылки на процедуры: сначала точные (лот, карточка процедуры), запасной вариант — любые /procedure/ кроме поиска
# (новые 44.fabrikant.ru/44/procedure/ea21/…)
FB_LINK = 'a[href*="lot/view"], a[href*="procedure/view"], a[href*="ProcedurePurchase"]'
FB_LINK_WIDE = 'a[href*="/procedure/"]:not([href*="/search"])'
_FB_TOKEN = re.compile(r'[-A-Za-z0-9./]*\d[-A-Za-z0-9./]*')
_FB_PUNCT = re.compile(r'^[\s:;,.\-–—]*$')


def _fb_number(lines, href):
    """-> (номер, реестровый номер ЕИС или '').
    Номер — внутренний номер Фабриканта с номером лота («1275571-1»): у многолотовых процедур лоты не сливаются,
    и id закупки не меняется, когда у неё появляется реестровый номер. В новой вёрстке «№» и номер — разные
    текстовые узлы: ['№', '1275571', '-1', '0132200001426000084', …]. Если «№» нет — номер из ссылки."""
    for i, l in enumerate(lines):
        if not l.startswith('№'):
            continue
        rest = l[1:].strip(' :\u00a0\t')
        if rest and _FB_TOKEN.fullmatch(rest):
            return rest, rest if re.fullmatch(r'\d{11,19}', rest) else ''  # «№ 12345» одним узлом — как раньше
        toks = []
        for x in lines[i + 1:i + 5]:
            x = x.strip(' :\u00a0')
            if not x:
                continue
            if not _FB_TOKEN.fullmatch(x):
                break
            toks.append(x)
        if toks:
            n = toks[0] + (toks[1] if len(toks) > 1 and re.fullmatch(r'-\d{1,4}', toks[1]) else '')
            reg = next((x for x in toks if re.fullmatch(r'\d{11,19}', x)), '')
            return n, reg
        break
    ids = re.findall(r'[/=](\d{4,})', href or '')
    return (ids[-1] if ids else ''), ''


def _fb_after(lines, prefix):
    """Значение после заголовка («Организатор», «Дата окончания приёма заявок»): в том же узле после двоеточия
    или в следующем непустом узле (узлы из одной пунктуации пропускаются)."""
    for i, l in enumerate(lines):
        if not l.startswith(prefix):
            continue
        tail = l[len(prefix):]
        if ':' in tail and tail.split(':', 1)[1].strip():
            return tail.split(':', 1)[1].strip()
        for x in lines[i + 1:i + 4]:
            if not _FB_PUNCT.match(x):
                return x
        return ''
    return ''


def _fb_price(lines):
    pr = next((l for l in lines if re.search(r'\d[\d\s]*,\d\d\s*(RUB|₽)', l)), None)
    if pr:
        return num(pr)
    # цена разбита на узлы: «48 758», «,», «40», «RUB»
    m = re.search(r'(\d{1,3}(?:[ \u00a0]\d{3})*)\s*,\s*(\d\d)\s*(?:RUB|₽|руб)', ' '.join(lines))
    return num(m[1].replace(' ', '').replace('\u00a0', '') + ',' + m[2]) if m else None


def _fabrikant_parse(text):
    soup = BeautifulSoup(text, 'html.parser')
    out = []
    for card in soup.select('div.rounded-lg.border'):
        a = None
        for sel in (FB_LINK, FB_LINK_WIDE):
            links = card.select(sel)
            a = next((x for x in links if x.get_text(strip=True)), None)
            if a:
                break
        if not a:
            links = card.select(FB_LINK) or card.select(FB_LINK_WIDE)
            a = links[0] if links else None
        if not a:
            continue
        lines = [x.strip() for x in card.find_all(string=True) if x.strip()]
        after = lambda prefix: _fb_after(lines, prefix)
        n, reg = _fb_number(lines, a.get('href'))
        out.append(dict(n=n, eis=reg, t=' '.join(a.get_text().split()),  # подсветка слова — отдельный узел, пробелы сохраняем
                        c=after('Организатор'), pr=_fb_price(lines),
                        cur='RUB', d=ru_date(after('Дата окончания')), u=urljoin('https://www.fabrikant.ru', a.get('href')),
                        pub=ru_date(after('Дата публикации') or after('Опубликовано') or after('Дата размещения'), '00:00'),
                        law=next((l for l in lines if 'ФЗ' in l or 'Коммерч' in l), ''), m='Фабрикант'))
    return out


def fabrikant(s, kw, cu, inn):
    res = []
    for q in kw + cu:
        if time_up():
            break
        res += _fabrikant_parse(get(s, 'https://www.fabrikant.ru/procedure/search/purchases?query=' + requests.utils.quote(q)).text)
        time.sleep(0.6)
    return res


# ---------------------------------------------------------------- Росэлторг (44-ФЗ, 223-ФЗ, секции Россети, РусГидро и др.)
def _roseltorg_parse(text):
    soup = BeautifulSoup(text, 'html.parser')
    out = []
    for card in soup.select('div.search-results__item'):
        a = card.select_one('.search-results__subject a')
        lot = card.select_one('.search-results__lot a')
        if not a or not lot:
            continue
        number = re.sub(r'\s*\(.*$', '', lot.get_text(strip=True))
        cust_a = card.select_one('.search-results__customer a')
        inn_m = re.search(r'ИНН\s*(\d{10,12})', str(card.select_one('.search-results__customer') or ''))
        reg = card.select_one('.search-results__region .search-results__tooltip')
        sec = card.select_one('.search-results__section .search-results__tooltip')
        typ = card.select_one('.search-results__type')
        sm = card.select_one('.search-results__sum p') or card.select_one('.search-results__sum')
        tm = card.select_one('.search-results__time')
        law = sec.get_text(strip=True) if sec else ''
        out.append(dict(n=number, t=' '.join(a.get_text().split()), c=' '.join(cust_a.get_text().split()) if cust_a else '',
                        inn=inn_m[1] if inn_m else '', pr=num(sm.get_text(' ', strip=True).replace(' ,', ',')) if sm else None, cur='RUB',
                        d=ru_date(tm.get_text(' ', strip=True) if tm else ''), reg=re.sub(r'^\d+\.\s*', '', reg.get_text(strip=True)) if reg else '',
                        u=urljoin('https://www.roseltorg.ru', a.get('href', '')),
                        law='44-ФЗ' if '44' in law else ('223-ФЗ' if ('223' in law or law) else ''),
                        m='Росэлторг · ' + ' · '.join(x for x in (law, typ.get_text(strip=True) if typ else '') if x)))
    return out


def roseltorg(s, kw, cu, inn):
    res = []
    for q in kw + cu + inn:
        if time_up():
            break
        for page in range(4):
            if time_up():
                break
            r = get(s, 'https://www.roseltorg.ru/procedures/search?' + urlencode({'query_field': q, 'page': page}))
            items = [x for x in _roseltorg_parse(r.text) if is_open(x['d'])]
            res += items
            if 'page=' + str(page + 1) not in r.text or not items:
                break
            time.sleep(0.8)
    return res


# ---------------------------------------------------------------- ЭТП ГПБ (etpgpb.ru: 223-ФЗ, 44-ФЗ, коммерческие)
_RU_MONTHS = {m: i + 1 for i, m in enumerate(['январ', 'феврал', 'март', 'апрел', 'ма', 'июн', 'июл', 'август', 'сентябр', 'октябр', 'ноябр', 'декабр'])}


def gpb_date(t):
    """«20 мая 2026, 03:00 Z» → ISO по МСК."""
    m = re.search(r'(\d{1,2})\s+([а-яё]+)\s+(\d{4})(?:,\s*(\d\d):(\d\d))?\s*(Z)?', t or '', re.I)
    if not m:
        return ''
    mon = next((v for k, v in sorted(_RU_MONTHS.items(), key=lambda kv: -len(kv[0])) if m[2].lower().startswith(k)), None)
    if not mon:
        return ''
    dt = datetime.datetime(int(m[3]), mon, int(m[1]), int(m[4] or 23), int(m[5] or 59),
                           tzinfo=datetime.timezone.utc if m[6] else MSK)
    return dt.astimezone(MSK).isoformat(timespec='seconds')


def _gpb_parse(text):
    soup = BeautifulSoup(text, 'html.parser')
    out = []
    for card in soup.select('article.proceduresCard'):
        a = card.select_one('a.vTitle[href*="/procedures/"]') or card.select_one('.productCard__title a')
        if not a:
            continue
        head = ' '.join((card.select_one('header') or card).get_text(' ').split())
        nm = re.search(r'№\s*([A-Za-zА-Яа-я]*\d[\w-]*)', head)
        info = {}
        for it in card.select('.cardBody__infoItem'):
            parts = [x.strip() for x in it.stripped_strings]
            if parts:
                info[parts[0]] = ', '.join(parts[1:])
        dates = {}
        for it in card.select('.procedureDateExpired'):
            parts = [x.strip() for x in it.stripped_strings]
            if len(parts) >= 2:
                dates[parts[0]] = ' '.join(parts[1:])
        pr = card.select_one('.cardBody__price')
        sec = info.get('Секция', '')
        typ = re.search(r'№\s*\S+\s+(.*?)\s+Лоты', head)
        out.append(dict(n=nm[1] if nm else '', t=' '.join(a.get_text().split()), c=info.get('Заказчики') or info.get('Организатор') or '',
                        pr=num(pr.get_text()) if pr else None, cur='RUB', d=gpb_date(dates.get('Подача заявок до', '')),
                        pub=gpb_date(dates.get('Дата публикации', '')), reg=info.get('Регионы', ''),
                        u=urljoin('https://etpgpb.ru', a.get('href', '')),
                        law='44-ФЗ' if '44' in sec else ('223-ФЗ' if '223' in sec else 'Коммерческие'),
                        m='ЭТП ГПБ · ' + ' · '.join(x for x in (sec, typ[1] if typ else '') if x)))
    return out


def etpgpb(s, kw, cu, inn):
    res = []
    for q in kw + cu + inn:
        if time_up():
            break
        for page in range(1, 4):
            if time_up():
                break
            p = {'search': q, 'procedure[stage][0]': 'accepting', 'page': page, 'per': 50}
            r = get(s, 'https://etpgpb.ru/procedures/?' + urlencode(p))
            items = [x for x in _gpb_parse(r.text) if is_open(x['d'])]
            res += items
            if len(items) < 50:
                break
            time.sleep(0.8)
    return res



def eis_any_stage(s, number):
    """Закупка ЕИС по номеру на любом этапе (для поиска завершённых с сайта)."""
    return _eis_page(s, number, 1, any_stage=True)


SOURCES = {
    'ЕИС': eis,
    'ТЭК-Торг': tektorg,
    'РАД': rad,
    'B2B-Center': b2b,
    'Bidzaar': bidzaar,
    'Tender.Pro': tenderpro,
    'Фабрикант': fabrikant,
    'Росэлторг': roseltorg,
    'ЭТП ГПБ': etpgpb,
    'ЭТП ТМК': tmk,
}

# Отключённые площадки: сборщик не вызывается (collect их пропускает), в meta.disabled пишется причина.
# Tender.Pro (решение пользователя 19.12.2026): сайт закрыт проверкой браузера, обходить её нельзя;
# закупки Tender.Pro по 223-ФЗ приходят из ЕИС. Чтобы включить обратно — убрать площадку из словаря.
DISABLED = {
    'Tender.Pro': 'отключено: закупки через ЕИС',
}

# Площадки, для которых парсер ещё не написан: probe сохраняет пример страницы для разработки
PROBE = {
    'Росэлторг': 'https://www.roseltorg.ru/procedures/search?query_field=%D1%80%D0%B5%D0%BA%D0%BB%D0%BE%D1%83%D0%B7%D0%B5%D1%80',
    'Сбербанк-АСТ': 'https://www.sberbank-ast.ru/purchaseList.aspx',
    'РТС-тендер': 'https://www.rts-tender.ru/poisk/search?keywords=%D1%80%D0%B5%D0%BA%D0%BB%D0%BE%D1%83%D0%B7%D0%B5%D1%80',
    'ЭТП ГПБ': 'https://etpgpb.ru/procedures/?search=%D1%80%D0%B5%D0%BA%D0%BB%D0%BE%D1%83%D0%B7%D0%B5%D1%80',
    'ЕИС': EIS + '/epz/order/extendedsearch/results.html?searchString=%D1%80%D0%B5%D0%BA%D0%BB%D0%BE%D1%83%D0%B7%D0%B5%D1%80&morphology=on&fz44=on&fz223=on&af=on&recordsPerPage=_10',
    'РусГидро': 'https://zakupki.rushydro.ru/',
    'Фабрикант': 'https://www.fabrikant.ru/procedure/search/purchases?query=%D1%82%D1%80%D0%B0%D0%BD%D1%81%D1%84%D0%BE%D1%80%D0%BC%D0%B0%D1%82%D0%BE%D1%80',
}


# ---------------------------------------------------------------- итоги закупок (протоколы)
PROTO = re.compile(r'протокол', re.I)
FINAL = re.compile(r'итог|подведени|выбор|определени[ея] (поставщика|победителя)|заверш', re.I)


def _proto_links(html_text, base):
    soup = BeautifulSoup(html_text, 'html.parser')
    out, seen = [], set()
    for a in soup.find_all('a', href=True):
        txt = ' '.join((a.get_text() or a.get('title') or '').split())
        title = a.get('title') or ''
        if not (PROTO.search(txt) or PROTO.search(title)):
            continue
        u = urljoin(base, a['href'])
        if not u.startswith('http') or u in seen:
            continue
        seen.add(u)
        d = re.search(r'\d\d\.\d\d\.\d{4}', txt + ' ' + title)
        out.append({'name': (txt or title)[:140], 'url': u, 'date': d[0] if d else '', 'final': bool(FINAL.search(txt + ' ' + title))})
    out.sort(key=lambda p: not p['final'])
    return out[:6]


# Вложения на страницах ЕИС: 223-ФЗ — /223/purchase/public/download/download.html?id=…, 44-ФЗ — /44fz/filestore/public/1.0/download/priz/file.html?uid=…
EIS_FILE = re.compile(r'/(?:223/purchase/public/download/download\.html\?(?:[^#]*&)?id=|(?:[^?#]*/)?filestore/public/[^?#]*download/[^?#]*file\.html\?(?:[^#]*&)?uid=)', re.I)


def is_eis_url(url):
    try:
        u = urlsplit(url)
    except ValueError:
        return False
    h = (u.hostname or '').lower()
    return u.scheme in ('http', 'https') and (h == 'zakupki.gov.ru' or h.endswith('.zakupki.gov.ru'))


def eis_files(html_text, base):
    """Ссылки на файлы-вложения (шаблоны ЕИС 223-ФЗ и 44-ФЗ) на странице ЕИС: [{'name', 'url'}]. Не страница ЕИС — пусто."""
    if not is_eis_url(base):
        return []
    out, seen = [], set()
    for a in BeautifulSoup(html_text, 'html.parser').find_all('a', href=True):
        u = urljoin(base, a['href'])
        if u in seen or not is_eis_url(u) or not EIS_FILE.search(u):
            continue
        seen.add(u)
        out.append({'name': ' '.join((a.get_text() or a.get('title') or '').split())[:140], 'url': u})
    return out


def eis_protocol_pages(html_text, base):
    """Ссылки на страницы отдельных протоколов (…protocol….html) на странице ЕИС (вкладка «Протоколы»)."""
    if not is_eis_url(base):
        return []
    out = []
    for a in BeautifulSoup(html_text, 'html.parser').find_all('a', href=True):
        u = urljoin(base, a['href'])
        sp = urlsplit(u)
        if (is_eis_url(u) and re.search(r'protocol[^/]*\.html$', sp.path, re.I) and not EIS_FILE.search(u)
                and u.split('#')[0] != base.split('#')[0] and u not in out):
            out.append(u)
    return out


def _past(deadline):
    return bool(deadline) and time.time() > deadline


def eis_result(s, number, deadline=None, tries=4):
    p = {'searchString': number, 'morphology': 'on', 'fz44': 'on', 'fz223': 'on', 'ppRf615': 'on', 'af': 'on', 'ca': 'on', 'pc': 'on',
         'pa': 'on', 'recordsPerPage': '_10', 'showLotsInfoHidden': 'false'}
    soup = BeautifulSoup(get(s, EIS + '/epz/order/extendedsearch/results.html?' + urlencode(p), tries=tries).text, 'html.parser')
    b = soup.select_one('div.search-registry-entry-block')
    if not b:
        return {'stage': 'не найдена в ЕИС'}
    st = b.select_one('.registry-entry__header-mid__title')
    a = b.select_one('.registry-entry__header-mid__number a')
    card = urljoin(EIS, a['href']) if a else ''
    res = {'stage': ' '.join(st.get_text().split()) if st else '', 'card': card, 'protocols': []}
    if not card:
        return res
    pages = [card.replace('common-info.html', x) for x in ('supplier-results.html', 'protocols.html', 'documents.html')]
    for u in dict.fromkeys(pages):
        if u == card:
            continue
        if _past(deadline):
            break  # крайний срок прогона — отдаём то, что уже есть
        try:
            h = get(s, u, tries=1).text
        except Exception:
            continue
        res['protocols'] += [p for p in _proto_links(h, u) if p['url'] not in {x['url'] for x in res['protocols']}]
        if 'supplier-results' in u and not res.get('winner'):
            soup2 = BeautifulSoup(h, 'html.parser')
            for tr in soup2.find_all('tr'):
                tx = ' '.join(tr.get_text(' ').split())
                if re.search(r'победител|1\s*место|заключ.{0,20}контракт', tx, re.I):
                    m = re.search(r'((?:ООО|АО|ПАО|ЗАО|ИП|ОАО)\s*[«"][^»"]+[»"]|(?:ООО|АО|ПАО|ЗАО|ИП)\s+[А-ЯЁ][^,;]{2,60})', tx)
                    if m:
                        res['winner'] = m[1]
                        pr = re.findall(r'(\d[\d\s]{2,}[,.]\d\d)', tx)
                        if pr:
                            res['winPrice'] = num(pr[-1])
                        break
        time.sleep(1)
    res['protocols'] = res['protocols'][:6]
    return res


def page_result(s, url, deadline=None, tries=2):
    """Площадки: ищем ссылки на протоколы на странице процедуры (работает там, где страница отдаётся без JavaScript)."""
    if _past(deadline):
        return {'stage': '', 'protocols': []}
    h = get(s, url, tries=tries).text
    return {'stage': '', 'protocols': _proto_links(h, url)}


def result_for(s, t, deadline=None, tries=4):
    """Итоги закупки. deadline (time.time()): после него новые страницы не запрашиваются, возвращается собранное."""
    num_ = str(t.get('number') or '')
    if re.fullmatch(r'\d{11,19}', num_):
        r = eis_result(s, num_, deadline, tries)
        if r.get('protocols') or not t.get('url') or _past(deadline):
            return r
        try:
            r2 = page_result(s, t['url'], deadline, min(tries, 2))
            r['protocols'] = r2['protocols']
        except Exception:
            pass
        return r
    if t.get('url'):
        return page_result(s, t['url'], deadline, min(tries, 2))
    return {'stage': 'нет ссылки на процедуру'}
