"""Telegram-бот радара (этап 3), серверная часть.

- Команды из рабочей группы (обрабатываются службой tender-radar-poll раз в 2 минуты, даже во время прогона):
    «<номер> <пометка>» или «/tag <номер> <пометка>» — поставить пометку закупке (видна на сайте);
    /status — состояние робота; /help — подсказка.
- Напоминания о сроке подачи по пометкам «Готовим заявку» и «Участвуем»: за 2 дня и в последний день.
- Сообщения о сбоях прогона и площадках, которые перестали отвечать.
Пометки меняются в state.enc.json через GitHub API (как это делает сайт): у пункта ставится updatedAt,
сайт при синхронизации берёт более позднюю правку — бот и сайт друг друга не затирают.
"""
import base64, datetime, fcntl, hashlib, hmac, json, logging, os, re, time
import requests

from .crypto import decrypt_obj, encrypt_obj
from . import notify, paths

log = logging.getLogger('radar')
MSK = datetime.timezone(datetime.timedelta(hours=3))
SITE = os.environ.get('SITE_URL', 'https://baapetroek.github.io/tender-radar/')
RUN_HOURS = tuple(range(1, 24, 2))  # каждые 2 часа: 01:01, 03:01 … 23:01 МСК
DEF_LABELS = [{'id': 'new', 'name': 'Новая'}, {'id': 'watch', 'name': 'Интересно'}, {'id': 'apply', 'name': 'Готовим заявку'},
              {'id': 'track', 'name': 'Отследить', 'track': 1}, {'id': 'part', 'name': 'Участвуем', 'track': 1},
              {'id': 'skip', 'name': 'Не подходит', 'hide': 1}]
SYNONYMS = {'снять': 'new', 'сбросить': 'new', 'сброс': 'new', 'нет': 'skip', 'неподходит': 'skip', 'отказ': 'skip',
            'заявка': 'apply', 'готовим': 'apply', 'следить': 'track', 'участие': 'part', 'участвуем': 'part', 'интересно': 'watch'}
REMIND_LABELS = ('apply', 'part')
CUR = [None]  # чат текущего сообщения: ответ уходит туда же (группа или личный чат участника)
CTX = {}  # общие для службы: to_tender (из radar_bot)
HELP = ('Команды бота Тендерного радара:\n'
        '• /find <номер> или /find <слова> — найти любую закупку (новую, завершённую, не из радара).\n'
        '• <номер> <пометка> — поставить пометку (то же: /tag). Пометки: {labels}; «снять» — убрать.\n'
        '• /status — состояние робота.\n'
        'Сайт: ' + SITE)


_UNKNOWN = set()


def chat_ids():
    """Рабочие группы из TELEGRAM_CHAT_ID (можно несколько через запятую). Первая — для уведомлений."""
    return [c.strip() for c in os.environ.get('TELEGRAM_CHAT_ID', '').split(',') if c.strip()]


def chat_id():
    ids = chat_ids()
    return ids[0] if ids else ''


def loop(base, every=3, extra=None, to_tender=None):
    """Служба tender-radar-tg: команды из группы, записи сайта через ретранслятор и запросы «Найти на площадках» — каждые 3 секунды.
    Пока ничего не менялось, GitHub отвечает 304 (лимит API не тратится)."""
    import sys, time, glob
    here = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    stamp = lambda: max(os.path.getmtime(f) for f in glob.glob(os.path.join(here, '**', '*.py'), recursive=True))
    started = stamp()
    CTX['to_tender'] = to_tender
    log.info('Telegram-бот: команды из группы и поиск с сайта каждые %d с', every)
    while True:
        if stamp() != started:
            log.info('Telegram-бот: код обновился — перезапуск')
            sys.exit(0)  # systemd (Restart=always) запустит снова уже с новым кодом
        for fn in (lambda: process_inbox(base), lambda: process_site(base), extra):
            if fn:
                try:
                    fn()
                except Exception as e:
                    log.warning('Telegram/поиск: %s', str(e)[:300])
        time.sleep(every)


def say(text, reply_to=None, buttons=None):
    """Простое сообщение в рабочую группу. Ошибки только пишутся в журнал."""
    if not (notify.tg_ready() and chat_id()):
        return False
    p = {'chat_id': CUR[0] or chat_id(), 'text': text[:4000], 'disable_web_page_preview': True}
    if reply_to:
        p['reply_to_message_id'] = reply_to
        p['allow_sending_without_reply'] = True
    if buttons:
        p['reply_markup'] = {'inline_keyboard': buttons}
    try:
        notify.tg_call('sendMessage', p)
        return True
    except Exception as e:
        log.warning('Telegram: %s', e)
        return False


# ---------------------------------------------------------------- GitHub (основной репозиторий)
def _slug():
    return os.environ.get('RADAR_REPO', 'baapetroek/tender-radar')


def _hdr(raw=False):
    return {'Authorization': 'Bearer ' + os.environ.get('GITHUB_TOKEN', ''), 'X-GitHub-Api-Version': '2022-11-28',
            'Accept': 'application/vnd.github.raw+json' if raw else 'application/vnd.github+json'}


def gh_get(path):
    """(bytes, sha) файла из main или (None, None)."""
    u = f'{notify.GH_API}/repos/{_slug()}/contents/{path}'
    r = requests.get(u, headers=_hdr(), params={'ref': 'main'}, timeout=60)
    if r.status_code == 404:
        return None, None
    r.raise_for_status()
    j = r.json()
    if j.get('content') and j.get('encoding') == 'base64':
        return base64.b64decode(j['content']), j['sha']
    r2 = requests.get(u, headers=_hdr(True), params={'ref': 'main'}, timeout=120)  # файлы больше 1 МБ
    r2.raise_for_status()
    return r2.content, j['sha']


def gh_put(path, data, sha, msg):
    body = {'message': msg, 'content': base64.b64encode(data).decode(), 'branch': 'main'}
    if sha:
        body['sha'] = sha
    return requests.put(f'{notify.GH_API}/repos/{_slug()}/contents/{path}', headers=_hdr(), json=body, timeout=60)


# ---------------------------------------------------------------- пометки
def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def norm(s):
    return re.sub(r'[\s«»"\'.,!:;—–-]+', '', (s or '').lower()).replace('ё', 'е')


def find_label(text, labels):
    """Пометка по началу текста: возвращает (метка, остаток) или (None, текст)."""
    words = text.split()
    for n in range(min(4, len(words)), 0, -1):
        cand = norm(' '.join(words[:n]))
        if not cand:
            continue
        for l in labels:
            if norm(l['name']) == cand or l['id'] == cand:
                return l, ' '.join(words[n:])
        lid = SYNONYMS.get(cand)
        if lid:
            l = next((x for x in labels if x['id'] == lid), None)
            if l:
                return l, ' '.join(words[n:])
    cand = norm(words[0]) if words else ''
    if len(cand) >= 4:
        hits = [l for l in labels if norm(l['name']).startswith(cand)]
        if len(hits) == 1:
            return hits[0], ' '.join(words[1:])
    return None, text


CMD = re.compile(r'^\s*(/tag(?:@\w+)?\s+)?№?\s*([0-9A-Za-zА-Яа-я][0-9A-Za-zА-Яа-я_/.\-]*\d{4,}[0-9A-Za-zА-Яа-я_/.\-]*)\s*(.*)$', re.S)


def load_state(pw, fallback_salt=None):
    raw, sha = gh_get('state.enc.json')
    if raw is None:
        return {'v': 1, 'labels': DEF_LABELS, 'labelsAt': '', 'items': {}}, None, fallback_salt
    E = json.loads(raw)
    return decrypt_obj(E, pw), sha, base64.b64decode(E['salt'])


def set_mark(pw, ids, label_id, data_salt):
    """Записать пометку в state.enc.json (с одной повторной попыткой при одновременной правке с сайта)."""
    for attempt in range(3):
        st, sha, salt = load_state(pw, data_salt)
        items = st.setdefault('items', {})
        stamp = now_iso()
        for i in ids:
            cur = dict(items.get(i) or {})
            cur['status'] = label_id
            cur['updatedAt'] = stamp
            items[i] = cur
        st['savedAt'] = stamp
        enc = encrypt_obj(st, pw, salt)
        r = gh_put('state.enc.json', json.dumps(enc).encode(), sha, 'Пометки закупок (Telegram)')
        if r.status_code < 300:
            return True
        if r.status_code not in (409, 422):
            raise RuntimeError(f'GitHub: HTTP {r.status_code} {r.text[:200]}')
    return False


def load_data(pw):
    raw, _ = gh_get('data.enc.json')
    if raw is None:
        return {'tenders': [], 'meta': {}}, None
    E = json.loads(raw)
    return decrypt_obj(E, pw), base64.b64decode(E['salt'])


def fmt_dt(iso, with_time=True):
    try:
        d = datetime.datetime.fromisoformat(iso.replace('Z', '+00:00'))
        if d.tzinfo is None:
            d = d.replace(tzinfo=MSK)
        d = d.astimezone(MSK)
        return d.strftime('%d.%m.%Y в %H:%M') if with_time else d.strftime('%d.%m.%Y')
    except Exception:
        return iso or '—'


def short(t):
    parts = [('№ ' + t['number']) if t.get('number') else '', t.get('etp') or t.get('platform') or '', t.get('customer') or '',
             {'by': 'по отбору', 'pq': 'предв. отбор'}.get(t.get('prequal'), ''), 'рамочный договор' if t.get('frame') else '']
    return '«' + (t.get('title') or '')[:150] + '»\n' + ' · '.join(p for p in parts if p)


def next_run(now=None):
    now = (now or datetime.datetime.now(MSK)).astimezone(MSK)
    for add in range(0, 3):
        day = (now + datetime.timedelta(days=add)).date()
        for h in RUN_HOURS:
            dt = datetime.datetime(day.year, day.month, day.day, h, 1, tzinfo=MSK)
            if dt > now:
                return dt
    return None


def status_text(data, running):
    m = data.get('meta') or {}
    ts = data.get('tenders') or []
    last = m.get('lastRun') or ''
    new = sum(1 for t in ts if last and t.get('foundAt') == last)
    lines = ['Тендерный радар']
    if running:
        lines.append('Сейчас идёт прогон.')
    lines.append(f'Последний прогон: {fmt_dt(last)} МСК — закупок {len(ts)}, новых {new}.' if last else 'Прогонов ещё не было.')
    st = m.get('stats') or {}
    if st:
        lines.append('По площадкам: ' + ', '.join(f'{k} {v}' for k, v in st.items()) + '.')
    lines.append('Не ответили: ' + (', '.join(m.get('failed') or []) or 'нет') + '.')
    off = m.get('disabled') or {}
    if off:
        lines.append('Отключены: ' + ', '.join(f'{k} ({v})' for k, v in off.items()) + '.')
    nr = next_run()
    if nr:
        lines.append('Следующий прогон: ' + nr.strftime('%d.%m в %H:%M') + ' МСК.')
    lines.append('Сайт: ' + SITE)
    return '\n'.join(lines)


def handle(msg, pw, ctx):
    """Одно сообщение из группы. ctx — ленивая загрузка данных: {'data':…, 'salt':…, 'labels':…}."""
    text = (msg.get('text') or '').strip()
    mid = msg.get('mid')
    cb = msg.get('callback')
    if cb:  # нажата кнопка под найденной закупкой: tag:<id пометки>:<номер>
        m = re.match(r'^tag:([A-Za-z0-9_]+):(.+)$', text)
        labels = _labels(pw, ctx)
        label = next((l for l in labels if m and l['id'] == m[1]), None)
        try:
            notify.tg_call('answerCallbackQuery', {'callback_query_id': cb, 'text': ('Ставлю: ' + ('снять пометку' if label['id'] == 'new' else label['name'])) if label else 'Кнопка устарела'})
        except Exception as e:
            log.info('Telegram: ответ на кнопку не отправлен: %s', str(e)[:120])
        if not label:
            return
        msg = {**msg, 'callback': None, 'text': '/tag ' + m[2] + ' ' + ('снять' if label['id'] == 'new' else label['name'])}
        text = msg['text']
    if not text or msg.get('file'):
        return  # файлы обрабатывает скрипт Google (сохраняет на Диск)
    low = text.lower()
    if re.match(r'^/(help|start|помощь)(@\w+)?\b', low):
        return  # на /start и /help сразу отвечает скрипт Google
    if re.match(r'^/status(@\w+)?\b', low) or low in ('статус', 'состояние'):
        data, _ = _data(pw, ctx)
        say(status_text(data, ctx.get('running')), mid)
        return
    fm = FIND_RE.match(text)
    if fm:
        q = fm[1].strip()
        if not q:
            say('Формат: /find <номер закупки или слова>, например: /find 32616562992 или /find реклоузер Россети', mid)
            return
        find(q, pw, ctx, mid)
        return
    explicit = low.startswith('/tag')
    m = CMD.match(text)
    if not m:
        if explicit:
            say('Формат: /tag <номер закупки> <пометка>, например: /tag 0373100000126000001 участвуем', mid)
        return
    number, rest = m[2], m[3].strip()
    if not rest and not explicit:
        find(number, pw, ctx, mid)  # просто номер — ищем закупку
        return
    labels = _labels(pw, ctx)
    label, _tail = find_label(rest, labels)
    if not label:
        if explicit:
            say('Не понял пометку «' + rest[:40] + '». Есть: ' + ', '.join(l['name'].lower() for l in labels) + ', «снять».', mid)
        return  # обычная переписка с номером — не реагируем
    data, salt = _data(pw, ctx)
    hits = by_number(number, pw, ctx)
    origin = ''
    if not hits:  # нет ни в радаре, ни в архиве — ищем на площадках и добавляем в «Найденные»
        hits = from_platforms(number, pw, ctx)
        if not hits:
            say(f'Закупка № {number} не найдена ни в радаре, ни на площадках. Проверьте номер.', mid)
            return
        origin = '\nЗакупки не было в радаре — нашёл на площадке и добавил на сайт (видна в поиске по номеру).'
    ok = set_mark(pw, [t['id'] for t, _w in hits], label['id'], salt)
    who = (' — ' + msg['from']) if msg.get('from') else ''
    if ok:
        what = 'Пометка снята' if label['id'] == 'new' else f'Пометка «{label["name"]}»'
        extra = ''
        if label.get('track'):
            extra = '\nБуду присылать протоколы по этой закупке.'
        elif label['id'] in REMIND_LABELS:
            extra = '\nНапомню о сроке подачи за 2 дня и в последний день.'
        say(f'{what}{who}:\n' + '\n'.join(short(t) for t, _w in hits[:3]) + origin + extra, mid)
        log.info('Telegram: %s → %s', number, label['id'])
    else:
        say('Не удалось сохранить пометку (одновременная правка с сайта). Повторите через минуту.', mid)


# ---------------------------------------------------------------- поиск закупок (радар, архив, найденные, площадки)
FIND_RE = re.compile(r'^\s*(?:/find(?:@\w+)?|/search(?:@\w+)?|найти|найди|поиск)\b\s*:?\s*(.*)$', re.I | re.S)
WHERE = {'radar': 'в радаре', 'found': 'найдена по запросу', 'archive': 'завершена (архив радара)', 'new': 'найдена на площадке сейчас'}


def _pool(pw, ctx):
    """Все известные закупки: [(закупка, где)] — актуальные, найденные по запросу, архив завершённых."""
    if 'pool' not in ctx:
        from . import archive
        data, _ = _data(pw, ctx)
        pool, seen = [], set()
        srcs = [('radar', lambda: data.get('tenders', []))]
        srcs.append(('found', lambda: archive.load_found(_slug(), pw)[0]))
        def arc():
            raw, _ = gh_get('archive.enc.json')
            return decrypt_obj(json.loads(raw), pw).get('tenders', []) if raw else []
        srcs.append(('archive', arc))
        for where, fn in srcs:
            try:
                for t in fn():
                    if t.get('id') and t['id'] not in seen:
                        seen.add(t['id'])
                        pool.append((t, where))
            except Exception as e:
                log.warning('Поиск: %s не прочитан: %s', where, str(e)[:150])
        ctx['pool'] = pool
    return ctx['pool']


def by_number(number, pw, ctx):
    key = norm(number)
    return [(t, w) for t, w in _pool(pw, ctx) if norm(t.get('number')) == key or norm(t.get('id', '').split('-', 1)[-1]) == key]


def _stem(w):
    w = norm(w)
    return w[:-2] if len(w) > 6 else w


def by_words(q, pw, ctx, limit=5):
    words = [_stem(w) for w in q.split() if len(norm(w)) >= 3]
    if not words:
        return []
    out = []
    for t, w in _pool(pw, ctx):
        hay = norm(' '.join(str(t.get(k) or '') for k in ('title', 'customer', 'number', 'platform', 'etp', 'region')))
        if all(x in hay for x in words):
            out.append((t, w))
    order = {'radar': 0, 'found': 1, 'archive': 2}
    out.sort(key=lambda x: str(x[0].get('deadline') or ''), reverse=True)  # сначала свежие
    out.sort(key=lambda x: order.get(x[1], 3))                              # радар, затем найденные, затем архив
    return out[:limit]


def from_platforms(number, pw, ctx):
    """Найти номер на площадках (параллельно, до ~12 с) и дописать в found.enc.json."""
    from . import archive, sources
    to_tender = ctx.get('to_tender') or CTX.get('to_tender')
    if not to_tender:
        return []
    hits = [archive.as_found(n, it, number, to_tender) for n, it in archive.search_number(sources, number)]
    if hits:
        _d, salt = _data(pw, ctx)
        archive.save_found(_slug(), pw, hits, (), salt)
        ctx.pop('pool', None)
    return [(t, 'new') for t in hits]


def from_platform_words(q, pw, ctx, limit=5):
    """Слова, которых нет в радаре: поиск сразу на всех площадках (ЕИС — на любом этапе), до ~15 с."""
    from . import archive, sources
    to_tender = ctx.get('to_tender') or CTX.get('to_tender')
    if not to_tender:
        return []
    try:
        found = archive.search_words(sources, q, budget=15, per_source=10, total=30)
    except Exception as e:
        log.info('Поиск слов на площадках: %s', str(e)[:150])
        return []
    hits = [archive.as_found(n, it, q, to_tender) for n, it in found]
    if hits:
        _d, salt = _data(pw, ctx)
        archive.save_found(_slug(), pw, hits, (), salt)
        ctx.pop('pool', None)
    return [(t, 'new') for t in hits]


def _money(v, cur='RUB'):
    try:
        s = f'{float(v):,.2f}'.replace(',', ' ').replace('.', ',').replace(',00', '')
        return s + (' ₽' if (cur or 'RUB') in ('RUB', 'RUR', '₽') else ' ' + cur)
    except (TypeError, ValueError):
        return ''


def card(t, where, items, labels):
    """Карточка закупки в столбик: каждое поле на своей строке."""
    st = (items.get(t.get('id')) or {}).get('status')
    mark = next((l['name'] for l in labels if l['id'] == st), st) if st and st != 'new' else ''
    rows = [('№', t.get('number')), ('Наименование', (t.get('title') or '')[:250]), ('Заказчик', t.get('customer')),
            ('НМЦ', _money(t['price'], t.get('currency')) if t.get('price') else ''),
            ('Подача до', fmt_dt(t['deadline']) if t.get('deadline') else ''),
            ('Найдена на', ', '.join(x for x in (t.get('platform'), WHERE.get(where, '')) if x)),
            ('Отбор', {'by': 'по отбору: участвовать могут только прошедшие предварительный отбор', 'pq': 'предварительный отбор'}.get(t.get('prequal'), '')),
            ('Договор', 'рамочный договор' if t.get('frame') else ''),
            ('Пометка сейчас', mark), ('Ссылка', t.get('url'))]
    return '\n'.join((f'{k} {v}' if k == '№' else f'{k}: {v}') for k, v in rows if v)


def card_buttons(t, items, labels):
    """Кнопки пометок: нажатие сразу ставит пометку (данные кнопки: tag:<id пометки>:<номер>)."""
    num = str(t.get('number') or '')
    if not num or len(('tag:xxxxxxxxxx:' + num).encode()) > 64:
        return None
    st = (items.get(t.get('id')) or {}).get('status')
    btn = [{'text': l['name'], 'callback_data': f"tag:{l['id']}:{num}"} for l in labels if l['id'] != 'new']
    if st and st != 'new':
        btn.append({'text': 'Снять пометку', 'callback_data': f'tag:new:{num}'})
    return [btn[i:i + 2] for i in range(0, len(btn), 2)] or None


def find(q, pw, ctx, mid=None):
    m = CMD.match(q)
    is_num = bool(m) and not m[3].strip()
    if not is_num and len(q.split()) == 1 and len(re.sub(r'\D', '', q)) >= 3:  # один «код» с цифрами, например B2B-555
        m, is_num = [None, None, q.strip().lstrip('№').strip(), ''], True
    if is_num:
        hits = by_number(m[2], pw, ctx) or from_platforms(m[2], pw, ctx)
    else:
        hits = by_words(q, pw, ctx) or from_platform_words(q, pw, ctx)
    if not hits:
        say((f'Закупка № {m[2]} не найдена ни в радаре, ни в архиве, ни на площадках. Проверьте номер.' if is_num else
             f'По словам «{q[:60]}» ничего не нашёл ни в радаре, ни в архиве, ни на площадках.'), mid)
        return
    try:
        st, _sha, _salt = load_state(pw)
    except Exception:
        st = {}
    items, labels = st.get('items') or {}, st.get('labels') or DEF_LABELS
    shown = hits[:5]
    if len(shown) > 1:
        say(f'Найдено закупок: {len(hits)}' + (f' (показываю {len(shown)})' if len(hits) > len(shown) else '') + '. Под каждой — кнопки пометок.', mid)
    for t, w in shown:  # по сообщению на закупку: у каждой свои кнопки
        say(card(t, w, items, labels), mid if len(shown) == 1 else None, card_buttons(t, items, labels))


def _data(pw, ctx):
    if 'data' not in ctx:
        ctx['data'], ctx['salt'] = load_data(pw)
    return ctx['data'], ctx['salt']


def _labels(pw, ctx):
    if not ctx.get('labels'):
        try:
            st, _, _ = load_state(pw)
            ctx['labels'] = st.get('labels') or DEF_LABELS
        except Exception:
            ctx['labels'] = DEF_LABELS
    return ctx['labels']


def _files(base, name):
    """(куда писать, откуда читать) рабочий файл name. base=None — рабочая папка робота (RADAR_VAR, с запасным
    чтением прежнего места до переноса); иначе — заданная папка (тесты)."""
    if base:
        p = os.path.join(base, name)
        return p, p
    return paths.path(name), paths.read_path(name)


def _lock(base, name):
    """Неблокирующая блокировка: объект с close() или None, если занято."""
    if not base:
        return paths.lock(name)
    f = open(os.path.join(base, name), 'w')
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def process_inbox(base):
    """Разобрать новые сообщения группы (вызывается из службы tender-radar-poll раз в 2 минуты)."""
    if not (notify.tg_ready() and chat_id() and os.environ.get('RADAR_PASSWORD')):
        return
    lock = _lock(base, 'tg.lock')
    if lock is None:
        return
    try:
        _process_inbox(base)
    finally:
        lock.close()  # явно: ссылки из пойманных исключений могли бы держать файл (и блокировку) открытым


def _process_inbox(base):
    off_file, off_read = _files(base, 'tg-offset.json')
    try:
        after = json.load(open(off_read)).get('after', 0)
        first = False
    except (FileNotFoundError, ValueError):
        after, first = 0, True
    msgs = notify.tg_updates(after)
    if not msgs:
        return
    last = max(x['id'] for x in msgs)
    if not first:
        running = False
        try:
            rl = _lock(base, 'run.lock')
            if rl is None:
                running = True
            else:
                rl.close()
        except OSError:
            running = True
        ctx = {'running': running}
        pw = os.environ['RADAR_PASSWORD']
        for x in sorted(msgs, key=lambda x: x['id']):
            ch = x.get('chat') or {}
            # группа из TELEGRAM_CHAT_ID или любая группа, куда бота добавил участник рабочей группы (скрипт Google ставит ok)
            in_group = str(ch.get('id')) in chat_ids() or (ch.get('type') in ('group', 'supergroup') and x.get('ok'))
            private_ok = ch.get('type') == 'private' and x.get('ok')  # скрипт Google проверил: автор — участник рабочей группы
            if not (in_group or private_ok):
                # отвечаем один раз на группу, но только на команду (первым из новой группы часто приходит пустое событие)
                if ch.get('type') in ('group', 'supergroup') and ch.get('id') not in _UNKNOWN and (x.get('text') or '').lstrip().startswith('/'):
                    _UNKNOWN.add(ch.get('id'))
                    log.warning('Telegram: сообщение из чужой группы %s (%s), а в TELEGRAM_CHAT_ID: %s', ch.get('id'), ch.get('title'), ','.join(chat_ids()))
                    CUR[0] = ch.get('id')
                    try:
                        say('Эта группа не подключена к радару: команду должен написать участник рабочей группы (или он должен добавить бота). Id группы: %s.' % ch.get('id'), x.get('mid'))
                    except Exception:
                        pass
                    finally:
                        CUR[0] = None
                after = x['id']
                json.dump({'after': after}, open(off_file, 'w'))
                continue
            CUR[0] = None if str(ch.get('id')) == str(chat_id()) else ch.get('id')
            try:
                handle(x, pw, ctx)
            except Exception as e:
                log.warning('Telegram: сообщение %s не обработано: %s', x.get('id'), e)
            finally:
                CUR[0] = None
            after = x['id']
            json.dump({'after': after}, open(off_file, 'w'))
    json.dump({'after': last}, open(off_file, 'w'))  # при первом запуске старые сообщения пропускаем


# ---------------------------------------------------------------- ретранслятор записей сайта (задача #26)
# Сайт не хранит токен GitHub. Запись: сайт → POST в скрипт Google (doPost в radar.gs: проверяет подпись ключом
# из relay/key.json закрытого TG_REPO, пределы частоты) → site/<мс>-<id>.json в TG_REPO → здесь: подпись, свежесть,
# повтор, белый список, содержимое (расшифровка паролем сайта) → запись файла в основной репозиторий →
# итог в публичный relay-status.json (id, ok, st, sha, at — без секретов).
RELAY_ITER = 600000          # PBKDF2-SHA256, как у data.enc.json
RELAY_SKEW = 1800            # допустимое расхождение времени запроса, с (±30 мин: сервер мог простаивать)
RELAY_SEEN = 1000            # сколько последних id помнить (защита от повтора)
RELAY_KEEP = 50              # сколько последних итогов держать в relay-status.json
RELAY_MAX = 256 * 1024       # предел запроса в очереди (как в скрипте Google)
RELAY_LIMITS = {'state.enc.json': 256 * 1024, 'templates.enc.json': 512 * 1024,
                'requests/run.json': 16 * 1024, 'requests/find.json': 16 * 1024}  # предел самого файла
RELAY_FORCE = ('requests/run.json', 'requests/find.json')  # baseSha=null — запись без проверки версии
RELAY_PATH = re.compile(r'state\.enc\.json|templates\.enc\.json|requests/(?:run|find)\.json')  # белый список (fullmatch)
RELAY_ID = re.compile(r'[A-Za-z0-9_-]{8,64}')
RELAY_FIELDS = {'v', 'id', 'ts', 'path', 'content', 'baseSha', 'message', 'sig'}
ENC_FIELDS = {'v', 'kdf', 'iter', 'salt', 'iv', 'ct'}
RELAY_PER_ROUND = 5          # запросов за круг (3 с)
RELAY_TRIES = 5              # попыток при сетевых сбоях GitHub
RELAY_TTL = 15 * 60          # …или не дольше 15 минут от времени в имени файла
RELAY_PER_HOUR = 120         # записей в час
RELAY_MIN_RATE = 1000        # меньше стольких запросов к API в запасе — ретранслятор ждёт
RELAY_SALT_EVERY = 1800      # перечитывать соль data.enc.json (смена пароля) раз в 30 минут
RELAY_STATUS = 'relay-status.json'
RELAY_KEYFILE = 'relay/key.json'
_RELAY = {'salt': None, 'iter': None, 'key': None, 'at': 0.0, 'etag': None, 'pub': None, 'pause': 0.0, 'tries': {}, 'writes': []}


class RelayReject(Exception):
    """Запрос отклонён (файл удаляется). st — код для relay-status.json; None — без статуса (подпись не сошлась, повтор)."""
    def __init__(self, st, why):
        super().__init__(why)
        self.st, self.why = st, why


class RelayNet(Exception):
    """Сбой GitHub: запрос остаётся в очереди (не больше RELAY_TRIES попыток / RELAY_TTL)."""


def relay_key(pw, salt):
    """relayKey = PBKDF2-SHA256(пароль сайта, соль data.enc.json + b'|relay', 600000), 32 байта (ключ HMAC-SHA256)."""
    return hashlib.pbkdf2_hmac('sha256', pw.encode(), bytes(salt) + b'|relay', RELAY_ITER, 32)


def relay_canon(req):
    """Канонический JSON без sig: ключи по алфавиту, без пробелов, всё вне ASCII — \\uXXXX (так же на сайте и в скрипте Google)."""
    return json.dumps({k: v for k, v in req.items() if k != 'sig'}, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')


def relay_sign(key, req):
    return base64.b64encode(hmac.new(key, relay_canon(req), hashlib.sha256).digest()).decode()


def relay_salt_fp(salt):
    return hashlib.sha256(bytes(salt)).hexdigest()[:16]


def relay_path_ok(path):
    return isinstance(path, str) and RELAY_PATH.fullmatch(path) is not None


def relay_check(req, key, seen, now=None):
    """None — запрос верный; иначе (st, причина): st для relay-status.json или None (без статуса)."""
    now = time.time() if now is None else now
    if not isinstance(req, dict) or set(req) != RELAY_FIELDS or req.get('v') != 1:
        return None, 'формат'
    ts, base_sha = req['ts'], req['baseSha']
    if not (isinstance(req['id'], str) and RELAY_ID.fullmatch(req['id'])) or isinstance(ts, bool) or not isinstance(ts, int):
        return None, 'формат'
    if not all(isinstance(req[k], str) for k in ('path', 'content', 'message', 'sig')):
        return None, 'формат'
    if base_sha is not None and not (isinstance(base_sha, str) and re.fullmatch(r'[0-9a-f]{40}', base_sha)):
        return None, 'формат'
    if not hmac.compare_digest(relay_sign(key, req).encode(), req['sig'].encode('ascii', 'replace')):
        return None, 'подпись'
    if req['id'] in seen:
        return None, 'повтор'
    if abs(now - ts) > RELAY_SKEW:
        return 'stale', 'устарел'
    if not relay_path_ok(req['path']):
        return 'path', 'путь не разрешён'
    try:
        base64.b64decode(req['content'], validate=True)
    except ValueError:
        return 'content', 'содержимое не base64'
    return None


def relay_content_ok(path, data, pw, salt, it):
    """Проверка файла перед записью; при ошибке — RelayReject('content', …)."""
    bad = lambda why: RelayReject('content', why)
    if len(data) > RELAY_LIMITS[path]:
        raise bad(f'больше {RELAY_LIMITS[path] // 1024} КБ')
    try:
        obj = json.loads(data)
    except ValueError:
        raise bad('не JSON')
    if not isinstance(obj, dict):
        raise bad('не объект')
    if path in RELAY_FORCE:
        return
    if set(obj) != ENC_FIELDS or obj['v'] != 1 or obj['kdf'] != 'PBKDF2-SHA256' or obj['iter'] != it:
        raise bad('поля шифрования')
    try:
        if base64.b64decode(obj['salt']) != salt:
            raise bad('соль не та, что у data.enc.json')
        plain = decrypt_obj(obj, pw)
    except RelayReject:
        raise
    except Exception:
        raise bad('не расшифровывается паролем сайта')
    if not isinstance(plain, dict) or (path == 'templates.enc.json' and not isinstance(plain.get('templates'), list)):
        raise bad('схема')


def relay_apply(req):
    """Записать файл в основной репозиторий. baseSha — sha, от которого сайт делал правку; null — только для
    requests/*.json или если файла ещё нет. Сбой GitHub — RelayNet."""
    path, base_sha = req['path'], req['baseSha']
    data = base64.b64decode(req['content'])
    msg = 'Сайт: ' + (' '.join(req['message'].split())[:100] or path)
    force = base_sha is None and path in RELAY_FORCE
    for _attempt in range(3):
        try:
            _cur, sha = gh_get(path)
        except requests.RequestException as e:
            raise RelayNet(str(e)[:200])
        if (base_sha is None and sha and not force) or (base_sha and base_sha != sha):
            return {'ok': False, 'st': 'conflict', 'sha': sha}
        try:
            r = gh_put(path, data, sha, msg)
        except requests.RequestException as e:
            raise RelayNet(str(e)[:200])
        if r.status_code < 300:
            return {'ok': True, 'st': 'saved', 'sha': r.json()['content']['sha']}
        if r.status_code not in (409, 422):
            raise RelayNet(f'GitHub: HTTP {r.status_code} {r.text[:200]}')
        if not force:
            return {'ok': False, 'st': 'conflict', 'sha': sha}
    return {'ok': False, 'st': 'conflict', 'sha': None}


def relay_status(results):
    """Дописать итоги в публичный relay-status.json (новые — первыми, последние RELAY_KEEP)."""
    for _attempt in range(3):
        raw, sha = gh_get(RELAY_STATUS)
        try:
            old = json.loads(raw).get('items', []) if raw else []
        except ValueError:
            old = []
        ids = {x['id'] for x in results}
        items = (list(reversed(results)) + [x for x in old if isinstance(x, dict) and x.get('id') not in ids])[:RELAY_KEEP]
        r = gh_put(RELAY_STATUS, json.dumps({'v': 1, 'items': items}, ensure_ascii=False).encode(), sha, 'Сайт: подтверждение записи')
        if r.status_code < 300:
            return True
        if r.status_code not in (409, 422):
            log.warning('Ретранслятор: relay-status.json не записан: HTTP %s', r.status_code)
            return False
    return False


def _relay_publish():
    """Ключ проверки подписи для скрипта Google — в закрытый TG_REPO (relay/key.json), если он изменился."""
    fp, kb = relay_salt_fp(_RELAY['salt']), base64.b64encode(_RELAY['key']).decode()
    r = notify._gh('GET', RELAY_KEYFILE, timeout=20)
    sha = None
    if r.status_code == 200:
        j = r.json()
        sha = j.get('sha')
        try:
            cur = json.loads(base64.b64decode(j.get('content') or ''))
            if cur.get('salt_fp') == fp and cur.get('key_b64') == kb:
                _RELAY['pub'] = fp
                return
        except ValueError:
            pass
    elif r.status_code != 404:
        r.raise_for_status()
    body = json.dumps({'v': 1, 'key_b64': kb, 'salt_fp': fp, 'at': now_iso()}).encode()
    p = notify._gh('PUT', RELAY_KEYFILE, json={'message': 'Ретранслятор: ключ проверки подписи', 'content': base64.b64encode(body).decode(),
                                              **({'sha': sha} if sha else {})}, timeout=60)
    if p.status_code >= 300:
        raise RuntimeError(f'relay/key.json не записан: HTTP {p.status_code}')
    _RELAY['pub'] = fp
    log.info('Ретранслятор: ключ проверки подписи обновлён (соль %s)', fp)


RELAY_PAUSE = 600            # пауза после сбоя чтения соли или публикации ключа, с


def _relay_salt(pw, force=False):
    """Ключ из соли data.enc.json (кэш в памяти, перечитывается раз в 30 минут или force) и его публикация.
    Сбой GitHub — пауза ретранслятора на 10 минут (исключение пробрасывается)."""
    try:
        return _relay_salt_(pw, force)
    except Exception as e:
        _RELAY['pause'] = time.time() + RELAY_PAUSE
        log.warning('Ретранслятор: ключ не получен или не выложен (%s) — пауза 10 минут', str(e)[:200])
        raise


def _relay_salt_(pw, force):
    if _RELAY['key'] is None or force or time.time() - _RELAY['at'] > RELAY_SALT_EVERY:
        raw, _ = gh_get('data.enc.json')
        E = json.loads(raw)
        salt = base64.b64decode(E['salt'])
        _RELAY['at'], _RELAY['iter'] = time.time(), E['iter']
        if salt != _RELAY['salt'] or _RELAY['key'] is None:
            _RELAY['salt'], _RELAY['key'] = salt, relay_key(pw, salt)
    if _RELAY['pub'] != relay_salt_fp(_RELAY['salt']):
        _relay_publish()
    return _RELAY['key']


def _site_list():
    """[(имя, sha)] запросов в site/ закрытого репозитория. Условный запрос: без изменений — 304, лимит не тратится.
    Если в запасе меньше RELAY_MIN_RATE запросов к API — пауза на минуту."""
    h = {'If-None-Match': _RELAY['etag']} if _RELAY['etag'] else {}
    r = notify._gh('GET', 'site', headers_extra=h, timeout=20)
    try:
        left = int(r.headers.get('X-RateLimit-Remaining', RELAY_MIN_RATE))
    except ValueError:
        left = RELAY_MIN_RATE
    if left < RELAY_MIN_RATE:
        _RELAY['pause'] = time.time() + 60
        log.warning('Ретранслятор: в запасе %d запросов к GitHub — пропускаю минуту', left)
        return []
    if r.status_code == 304:
        return []
    if r.status_code == 404:  # пустых папок в git нет: держим site/.keep, чтобы работал условный запрос
        notify._put('site/.keep', b'\n', 'Ретранслятор сайта: папка запросов')
        return []
    r.raise_for_status()
    _RELAY['etag'] = r.headers.get('ETag')
    return sorted((x['name'], x['sha']) for x in r.json() if x.get('type') == 'file' and x['name'].endswith('.json'))


def _seen_load(f):
    try:
        v = json.load(open(f))
        return v if isinstance(v, list) else []
    except (OSError, ValueError):
        return []


def process_site(base):
    """Записи сайта через ретранслятор (вызывается из службы tender-radar-tg каждые 3 с)."""
    if not (os.environ.get('RADAR_PASSWORD') and notify._repo()):
        return
    lock = _lock(base, 'site.lock')
    if lock is None:
        return
    try:
        _process_site(base, os.environ['RADAR_PASSWORD'])
    finally:
        lock.close()


def _relay_rate_ok(now):
    _RELAY['writes'] = [t for t in _RELAY['writes'] if now - t < 3600]
    return len(_RELAY['writes']) < RELAY_PER_HOUR


def _relay_one(name, pw, seen, results):
    """Один запрос. True — обработан (удалить из очереди), False — оставить (сбой GitHub, ещё есть попытки)."""
    req, verified = None, False
    try:
        r = notify._gh('GET', 'site/' + name, raw=True, timeout=30)
        if r.status_code == 404:
            return True
        r.raise_for_status()
        if len(r.content) > RELAY_MAX:
            raise RelayReject(None, 'больше 256 КБ')
        try:
            req = json.loads(r.content)
        except ValueError:
            raise RelayReject(None, 'не JSON')
        rej = relay_check(req, _RELAY['key'], seen)
        if rej and rej[1] == 'подпись' and _RELAY['at'] < req['ts'] and time.time() - _RELAY['at'] > 60:
            _relay_salt(pw, force=True)  # соль data.enc.json могла смениться после последнего чтения
            rej = relay_check(req, _RELAY['key'], seen)
        if rej:
            raise RelayReject(*rej)
        verified = True
        relay_content_ok(req['path'], base64.b64decode(req['content']), pw, _RELAY['salt'], _RELAY['iter'])
        now = time.time()
        if not _relay_rate_ok(now):
            raise RelayReject('rate', f'больше {RELAY_PER_HOUR} записей в час')
        _RELAY['writes'].append(now)
        res = relay_apply(req)
        seen.append(req['id'])
        results.append({'id': req['id'], **res, 'at': now_iso()})
        log.info('Ретранслятор: %s → %s (%s)', req['path'], res['st'], req['id'])
        return True
    except RelayReject as e:
        log.warning('Ретранслятор: запрос %s отклонён (%s)', name, e.why)
        if e.st:  # код статуса бывает только после верной подписи (см. relay_check)
            results.append({'id': req['id'], 'ok': False, 'st': e.st, 'sha': None, 'at': now_iso()})
        return True
    except (RelayNet, requests.RequestException) as e:
        tries = _RELAY['tries'][name] = _RELAY['tries'].get(name, 0) + 1
        try:
            age = time.time() - int(name.split('-', 1)[0]) / 1000
        except ValueError:
            age = RELAY_TTL + 1
        if tries < RELAY_TRIES and age <= RELAY_TTL:
            log.warning('Ретранслятор: %s — сбой GitHub, попытка %d: %s', name, tries, str(e)[:200])
            return False
        log.warning('Ретранслятор: %s снят с очереди после %d попыток: %s', name, tries, str(e)[:200])
        if verified:
            results.append({'id': req['id'], 'ok': False, 'st': 'error', 'sha': None, 'at': now_iso()})
        return True
    except Exception as e:  # любая другая ошибка разбора или проверки — запрос удаляется
        log.warning('Ретранслятор: запрос %s удалён: %s', name, str(e)[:200])
        return True


def _process_site(base, pw):
    if time.time() < _RELAY['pause']:
        return
    try:
        _relay_salt(pw)
    except Exception:
        return  # пауза уже поставлена
    files = _site_list()
    if not files:
        return
    seen_f, seen_read = _files(base, 'relay-seen.json')
    seen = _seen_load(seen_read)
    results, left = [], len(files) > RELAY_PER_ROUND
    for name, fsha in files[:RELAY_PER_ROUND]:
        if not _relay_one(name, pw, seen, results):
            left = True
            continue
        try:
            notify._gh('DELETE', 'site/' + name, json={'message': 'Ретранслятор: обработано ' + name, 'sha': fsha}, timeout=30)
            _RELAY['tries'].pop(name, None)
        except requests.RequestException as e:
            left = True  # удалим на следующем круге (повтор id уже отсечётся)
            log.warning('Ретранслятор: %s не удалён: %s', name, str(e)[:200])
    json.dump(seen[-RELAY_SEEN:], open(seen_f, 'w'))
    if left:
        _RELAY['etag'] = None  # повторить на следующем круге, даже если список не менялся
    if results:
        relay_status(results)


# ---------------------------------------------------------------- напоминания и сбои (из прогона)
def remind(tenders, items, stamp):
    """Напоминания о сроке подачи по пометкам «Готовим заявку» и «Участвуем». Отметки — в t['remind']."""
    if not 9 <= datetime.datetime.now(MSK).hour < 21:
        return  # ночью не напоминаем — напомнит первый дневной прогон
    today = datetime.datetime.now(MSK).date()
    sent = 0
    for t in tenders:
        st = (items.get(t['id']) or {}).get('status')
        if st not in REMIND_LABELS or not t.get('deadline'):
            continue
        try:
            dl = datetime.datetime.fromisoformat(t['deadline'].replace('Z', '+00:00'))
            if dl.tzinfo is None:
                dl = dl.replace(tzinfo=MSK)
        except ValueError:
            continue
        if dl < datetime.datetime.now(datetime.timezone.utc):
            continue
        days = (dl.astimezone(MSK).date() - today).days
        key = {2: 'd2', 0: 'd0'}.get(days)
        rm = t.setdefault('remind', {})
        if not key or rm.get(key):
            continue
        when = dl.astimezone(MSK)
        head = (f'Срок подачи через 2 дня — {when:%d.%m} до {when:%H:%M} МСК' if key == 'd2'
                else f'Сегодня последний день подачи — до {when:%H:%M} МСК')
        if say(head + ':\n' + short(t) + ('\n' + t['url'] if t.get('url') else '')):
            rm[key] = stamp
            sent += 1
    if sent:
        log.info('Напоминания о сроке подачи: %d', sent)


NOTIFY_EVERY = 24 * 3600  # по одной площадке — не чаще раза в сутки
QUIET = ('мягкий лимит площадки',)  # причины неполноты, о которых не пишем


SERVICE_CHAT = '-5265485173'  # служебная группа «Радар — служебная» (#20); TELEGRAM_SERVICE_CHAT переопределяет, off — выключить


def service_chat():
    v = (os.environ.get('TELEGRAM_SERVICE_CHAT') or SERVICE_CHAT).strip()
    return '' if v.lower() in ('off', '0', 'нет') else v


def run_summary(start, end, manual, total, new, stats, failed=(), errors=None, partial=None, skipped=(), disabled=None,
                klod=None, located=None, protos_sent=0):
    """Текст сводки прогона для служебной группы. start/end — datetime (МСК), stats — {площадка: подходит}."""
    errors, partial, disabled = errors or {}, partial or {}, disabled or {}
    hm = lambda d: d.strftime('%H:%M')
    lines = [f"Прогон {start.strftime('%d.%m')} {hm(start)}–{hm(end)} МСК" + (' (по кнопке «Обновить»)' if manual else '') + f': {total} закупок, новых {new}.']
    good = [f'{k} {v}' for k, v in stats.items() if k not in failed and k not in partial and k not in skipped]
    if good:
        lines.append('Площадки (подходит): ' + ', '.join(good) + '.')
    bad = [f'{k} — не ответила ({str(errors.get(k, "ошибка"))[:100]})' for k in failed]
    bad += [f'{k} {stats.get(k, 0)} — собрано не всё ({str(partial[k])[:100]})' for k in partial if k not in failed]
    bad += [f'{k} {stats.get(k, 0)} — остановлена по лимиту времени' for k in skipped]
    if bad:
        lines.append('Сбои: ' + '; '.join(bad) + '. Прежние закупки этих площадок сохранены.')
    else:
        lines.append('Сбоев нет.')
    if klod:
        lines.append(f"Клод: проверено {klod.get('deep_checked', 0)}, найдено {klod.get('deep_hit', 0)}, ошибок {klod.get('errors', 0)}, "
                     f"не хватило лимита {klod.get('skipped_budget', 0)}.")
    if located is not None:
        lines.append(f'Регион определён у {located} из {total}.')
    if protos_sent:
        lines.append(f'Новых протоколов отправлено: {protos_sent}.')
    if disabled:
        lines.append('Отключены: ' + ', '.join(disabled) + '.')
    return '\n'.join(lines)


def send_summary(text):
    """Сводка в служебную группу; ошибки только в журнал. -> отправлено ли."""
    chat = service_chat()
    if not (chat and notify.tg_ready()):
        return False
    try:
        notify.tg_call('sendMessage', {'chat_id': chat, 'text': text[:4000], 'disable_web_page_preview': True,
                                       'disable_notification': True})
        return True
    except Exception as e:
        log.warning('Telegram, сводка прогона: %s', e)
        return False


def report_failures(failed, errors, old_failed, partial=None, old_partial=None, notified=None, now=None):
    """Сообщить в служебную группу о новых сбоях: площадки перестали отвечать или собраны не полностью
    (partial: {площадка: причина}). Площадка «новая», если её не было ни в old_failed, ни в old_partial; по причине
    «мягкий лимит площадки» не пишем; по одной площадке — не чаще раза в NOTIFY_EVERY.
    notified — {площадка: время последнего сообщения (с)} из meta; возвращается обновлённый словарь."""
    now = time.time() if now is None else now
    notified = {k: v for k, v in (notified or {}).items() if isinstance(v, (int, float)) and now - v < NOTIFY_EVERY}
    before = set(old_failed or []) | set(old_partial or [])
    fresh = lambda f: f not in before and f not in notified
    newly = [f for f in failed if fresh(f)]
    part = [f for f, why in (partial or {}).items() if fresh(f) and f not in failed and not any(q in why for q in QUIET)]
    msg = []
    if newly:
        msg.append('перестали отвечать площадки — ' + '; '.join(f'{f} ({errors.get(f, "ошибка")[:120]})' for f in newly))
    if part:
        msg.append('собрано не полностью: ' + '; '.join(f'{f} ({partial[f][:120]})' for f in part))
    if msg and say('Робот: ' + '.\n'.join(msg) + '.\nОстальные площадки обновлены. Если повторится — разберусь по журналу.'):
        for f in newly + part:
            notified[f] = int(now)
    return notified
