"""Telegram-бот радара (этап 3), серверная часть.

- Команды из рабочей группы (обрабатываются службой tender-radar-poll раз в 2 минуты, даже во время прогона):
    «<номер> <пометка>» или «/tag <номер> <пометка>» — поставить пометку закупке (видна на сайте);
    /status — состояние робота; /help — подсказка.
- Напоминания о сроке подачи по пометкам «Готовим заявку» и «Участвуем»: за 2 дня и в последний день.
- Сообщения о сбоях прогона и площадках, которые перестали отвечать.
Пометки меняются в state.enc.json через GitHub API (как это делает сайт): у пункта ставится updatedAt,
сайт при синхронизации берёт более позднюю правку — бот и сайт друг друга не затирают.
"""
import base64, datetime, fcntl, json, logging, os, re
import requests

from .crypto import decrypt_obj, encrypt_obj
from . import notify

log = logging.getLogger('radar')
MSK = datetime.timezone(datetime.timedelta(hours=3))
SITE = 'https://baapetroek.github.io/tender-radar/'
RUN_HOURS = tuple(range(1, 24, 2))  # каждые 2 часа: 01:01, 03:01 … 23:01 МСК
DEF_LABELS = [{'id': 'new', 'name': 'Новая'}, {'id': 'watch', 'name': 'Интересно'}, {'id': 'apply', 'name': 'Готовим заявку'},
              {'id': 'track', 'name': 'Отследить', 'track': 1}, {'id': 'part', 'name': 'Участвуем', 'track': 1},
              {'id': 'skip', 'name': 'Не подходит', 'hide': 1}]
SYNONYMS = {'снять': 'new', 'сбросить': 'new', 'сброс': 'new', 'нет': 'skip', 'неподходит': 'skip', 'отказ': 'skip',
            'заявка': 'apply', 'готовим': 'apply', 'следить': 'track', 'участие': 'part', 'участвуем': 'part', 'интересно': 'watch'}
REMIND_LABELS = ('apply', 'part')
HELP = ('Команды бота Тендерного радара:\n'
        '• <номер> <пометка> — поставить пометку, например: 0373100000126000001 участвуем\n'
        '  (то же: /tag <номер> <пометка>). Пометки: {labels}; «снять» — убрать пометку.\n'
        '• /status — когда был прогон, сколько закупок, какие площадки не ответили.\n'
        '• Файл с номером закупки в подписи — сохраняется на Google Диск в папку закупки.\n'
        'Сайт: ' + SITE)


def chat_id():
    return os.environ.get('TELEGRAM_CHAT_ID', '')


def loop(base, every=20):
    """Служба tender-radar-tg: команды из группы каждые 20 секунд."""
    import sys, time, glob
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    stamp = lambda: max(os.path.getmtime(f) for f in glob.glob(os.path.join(here, '**', '*.py'), recursive=True))
    started = stamp()
    log.info('Telegram-бот: команды из группы каждые %d с', every)
    while True:
        if stamp() != started:
            log.info('Telegram-бот: код обновился — перезапуск')
            sys.exit(0)  # systemd (Restart=always) запустит снова уже с новым кодом
        try:
            process_inbox(base)
        except Exception as e:
            log.warning('Telegram: %s', str(e)[:300])
        time.sleep(every)


def say(text, reply_to=None):
    """Простое сообщение в рабочую группу. Ошибки только пишутся в журнал."""
    if not (notify.tg_ready() and chat_id()):
        return False
    p = {'chat_id': chat_id(), 'text': text[:4000], 'disable_web_page_preview': True}
    if reply_to:
        p['reply_to_message_id'] = reply_to
        p['allow_sending_without_reply'] = True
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
    if not text or msg.get('file'):
        return  # файлы обрабатывает скрипт Google (сохраняет на Диск)
    low = text.lower()
    if re.match(r'^/(help|start|помощь)(@\w+)?\b', low):
        return  # на /start и /help сразу отвечает скрипт Google
    if re.match(r'^/status(@\w+)?\b', low) or low in ('статус', 'состояние'):
        data, _ = _data(pw, ctx)
        say(status_text(data, ctx.get('running')), mid)
        return
    explicit = low.startswith('/tag')
    m = CMD.match(text)
    if not m:
        if explicit:
            say('Формат: /tag <номер закупки> <пометка>, например: /tag 0373100000126000001 участвуем', mid)
        return
    number, rest = m[2], m[3].strip()
    labels = _labels(pw, ctx)
    label, _tail = find_label(rest, labels)
    if not label:
        if explicit:
            say('Не понял пометку «' + rest[:40] + '». Есть: ' + ', '.join(l['name'].lower() for l in labels) + ', «снять».', mid)
        return  # обычная переписка с номером — не реагируем
    data, salt = _data(pw, ctx)
    key = norm(number)
    hits = [t for t in data.get('tenders', []) if norm(t.get('number')) == key or norm(t.get('id', '').split('-', 1)[-1]) == key]
    if not hits:
        say(f'Закупки № {number} нет в радаре (ищу по номеру среди найденных закупок). Проверьте номер на сайте.', mid)
        return
    ok = set_mark(pw, [t['id'] for t in hits], label['id'], salt)
    who = (' — ' + msg['from']) if msg.get('from') else ''
    if ok:
        what = 'Пометка снята' if label['id'] == 'new' else f'Пометка «{label["name"]}»'
        extra = ''
        if label.get('track'):
            extra = '\nБуду присылать протоколы по этой закупке.'
        elif label['id'] in REMIND_LABELS:
            extra = '\nНапомню о сроке подачи за 2 дня и в последний день.'
        say(f'{what}{who}:\n' + '\n'.join(short(t) for t in hits[:3]) + extra, mid)
        log.info('Telegram: %s → %s', number, label['id'])
    else:
        say('Не удалось сохранить пометку (одновременная правка с сайта). Повторите через минуту.', mid)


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
        return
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
            if str((x.get('chat') or {}).get('id')) != str(chat_id()):
                continue
            try:
                handle(x, pw, ctx)
            except Exception as e:
                log.warning('Telegram: сообщение %s не обработано: %s', x.get('id'), e)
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


def report_failures(failed, errors, old_failed):
    newly = [f for f in failed if f not in (old_failed or [])]
    if newly:
        say('Робот: перестали отвечать площадки — ' + '; '.join(f'{f} ({errors.get(f, "ошибка")[:120]})' for f in newly) +
            '.\nОстальные площадки обновлены. Если повторится — разберусь по журналу.')
