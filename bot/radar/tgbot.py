"""Telegram-бот радара (этап 3), серверная часть.

- Команды из рабочей группы (обрабатываются службой tender-radar-poll раз в 2 минуты, даже во время прогона):
    «<номер> <пометка>» или «/tag <номер> <пометка>» — поставить пометку закупке (видна на сайте);
    /status — состояние робота; /help — подсказка.
- Напоминания о сроке подачи по пометкам «Готовим заявку» и «Участвуем»: за 2 дня и в последний день.
- Сообщения о сбоях прогона и площадках, которые перестали отвечать.
Пометки меняются в state.enc.json через GitHub API (как это делает сайт): у пункта ставится updatedAt,
сайт при синхронизации берёт более позднюю правку — бот и сайт друг друга не затирают.
"""
import base64, datetime, fcntl, json, logging, os, re, time
import requests

from .crypto import decrypt_obj, encrypt_obj
from . import notify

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
    """Служба tender-radar-tg: команды из группы и запросы «Найти на площадках» с сайта — каждые 3 секунды.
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
        for fn in (lambda: process_inbox(base), extra):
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
    parts = [('№ ' + t['number']) if t.get('number') else '', t.get('platform') or '', t.get('customer') or '']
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
        hay = norm(' '.join(str(t.get(k) or '') for k in ('title', 'customer', 'number', 'platform', 'region')))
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


def process_inbox(base):
    """Разобрать новые сообщения группы (вызывается из службы tender-radar-poll раз в 2 минуты)."""
    if not (notify.tg_ready() and chat_id() and os.environ.get('RADAR_PASSWORD')):
        return
    lock = open(os.path.join(base, 'tg.lock'), 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return
    try:
        _process_inbox(base)
    finally:
        lock.close()  # явно: ссылки из пойманных исключений могли бы держать файл (и блокировку) открытым


def _process_inbox(base):
    off_file = os.path.join(base, 'tg-offset.json')
    try:
        after = json.load(open(off_file)).get('after', 0)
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
            rl = open(os.path.join(base, 'run.lock'), 'w')
            fcntl.flock(rl, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(rl, fcntl.LOCK_UN)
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
