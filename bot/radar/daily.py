"""Ежедневная выгрузка новых за сутки закупок в служебную группу Telegram (служба tender-radar-daily, 11:00 МСК).

Новые — найденные (foundAt) за последние 72 часа и ещё не отправленные: так не теряются закупки прогона,
опубликованного после 11:00, и пропущенные дни. Отправленное помнится в RADAR_VAR/daily-sent.json
({"since": начало учёта, "last": последняя удачная отправка, "sent": {id: когда}}; записи старше 7 дней удаляются).
Первый запуск (файла нет) — только за 24 часа; раньше начала учёта выгрузка и потом не заглядывает.
Берутся те, что сайт показывает во вкладке актуальных: подача не закончилась
(отслеживаемые — всегда), без скрывающей пометки («Не подходит») и без слов-исключений шаблонов.
Файл .xlsx: по листу на каждый шаблон с новыми закупками; закупка нескольких шаблонов — на каждом из них.
Закупки, чьих шаблонов больше нет, — на листе «Без шаблона».
В журнал — только счётчики.
"""
import datetime, json, logging, math, os

from . import notify, paths, tgbot, xlsx
from .kontur_sheet import _dt
from .matcher import resolve
from .sheet import _msk
from .textmatch import phrase_in

log = logging.getLogger('radar')
MSK = datetime.timezone(datetime.timedelta(hours=3))
FIRST_HOURS = 24  # первый запуск
HOURS = 72        # дальше — с запасом, без уже отправленных
KEEP_DAYS = 7
SENT_FILE = 'daily-sent.json'
NO_TEMPLATE = 'Без шаблона'
HEADERS = ('Номер', 'Название', 'Заказчик', 'Регион', 'Цена', 'Окончание подачи (МСК)', 'Площадка', 'Метки', 'Найдено (МСК)', 'Ссылка')
WIDTHS = (24, 70, 45, 24, 16, 22, 18, 34, 18, 50)
LINK_COL = HEADERS.index('Ссылка')
EMPTY = 'За сутки новых закупок нет'
CAPTION_MAX = 1024


def load_sent():
    """Что уже отправлено; None — первый запуск (или файл испорчен)."""
    try:
        with open(paths.path(SENT_FILE), encoding='utf-8') as f:
            v = json.load(f)
        if _dt(v['since']) is None or not isinstance(v['sent'], dict):
            raise ValueError('формат')
        return v
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.warning('Выгрузка за сутки: отметки об отправленном не прочитаны (%s) — беру только за сутки', type(e).__name__)
        return None


def save_sent(prev, since, ids, now):
    """Добавить отправленные ids; записи старше KEEP_DAYS удалить. Запись атомарная."""
    old = now - datetime.timedelta(days=KEEP_DAYS)
    sent = {i: at for i, at in ((prev or {}).get('sent') or {}).items() if (_dt(at) or old) > old}
    stamp = now.isoformat(timespec='seconds')
    sent.update(dict.fromkeys(ids, stamp))
    path = paths.path(SENT_FILE)
    with open(path + '.tmp', 'w', encoding='utf-8') as f:
        json.dump({'since': since.isoformat(timespec='seconds'), 'last': stamp, 'sent': sent}, f)
    os.replace(path + '.tmp', path)


def start(sent, now):
    """С какого foundAt брать закупки."""
    if sent is None:
        return now - datetime.timedelta(hours=FIRST_HOURS)
    return max(now - datetime.timedelta(hours=HOURS), _dt(sent['since']))


def select(data, templates, state=None, now=None, sent=None):
    """Новые (ещё не отправленные) актуальные закупки, свежие первыми."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    since = start(sent, now)
    done = (sent or {}).get('sent') or {}
    state = state or {}
    items = state.get('items') or {}
    labels = state.get('labels') or tgbot.DEF_LABELS
    hide = {l['id'] for l in labels if l.get('hide')}
    track = {l['id'] for l in labels if l.get('track')}
    excl = {k: [w.replace('*', '').strip() for w in t.get('exclude') or []] for k, t in resolve(templates).items()}
    out = []
    for t in data.get('tenders', []):
        found = _dt(t.get('foundAt'))
        if found is None or not (since <= found <= now) or t.get('id') in done:
            continue
        status = (items.get(t.get('id')) or {}).get('status') or t.get('status') or 'new'
        if status in hide:
            continue
        deadline = _dt(t.get('deadline'))
        if deadline is not None and deadline < now and status not in track:
            continue
        hay = (t.get('title') or '') + ' ' + (t.get('customer') or '')
        if any(len(w) > 1 and phrase_in(w, hay) for i in t.get('templateIds') or [] for w in excl.get(i, ())):
            continue
        out.append(t)
    out.sort(key=lambda t: _dt(t['foundAt']), reverse=True)
    return out


def _price(t):
    v, cur = t.get('price'), t.get('currency') or 'RUB'
    try:
        n = float(v)
    except (TypeError, ValueError):
        return ''
    if not math.isfinite(n):
        return ''
    n = int(n) if n.is_integer() else n
    return n if cur == 'RUB' else f'{n} {cur}'  # иную валюту числом не пишем — примут за рубли


def row(t):
    g = t.get('geo') or {}
    marks = [name for name, on in (('Рамочный договор', t.get('frame')), ('По отбору', t.get('prequal') == 'by'),
                                   ('Предварительный отбор', t.get('prequal') == 'pq')) if on]
    return [str(t.get('number') or ''), t.get('title') or '', t.get('customer') or '', g.get('region') or t.get('region') or '',
            _price(t), _msk(t.get('deadline')), t.get('etp') or t.get('platform') or '', ', '.join(marks),
            _msk(t.get('foundAt')), t.get('url') or '']


def group(tenders, templates):
    """[(название шаблона, закупки)] в порядке шаблонов; шаблоны без новых закупок пропускаются."""
    out = []
    for tpl in templates:
        ts = [t for t in tenders if tpl.get('id') in (t.get('templateIds') or [])]
        if ts:
            out.append((tpl.get('name') or tpl.get('id'), ts))
    known = {t.get('id') for t in templates}
    orphans = [t for t in tenders if not known & set(t.get('templateIds') or [])]
    if orphans:
        out.append((NO_TEMPLATE, orphans))
    return out


def caption(total, groups):
    head = f'Новые с последней выгрузки ({total}), по шаблонам: '
    text = head + ', '.join(f'{name} — {len(ts)}' for name, ts in groups)
    # Telegram считает длину в UTF-16
    while len(text.encode('utf-16-le')) // 2 > CAPTION_MAX:
        text = text[:-2].rstrip() + '…'
    return text


def build(data, templates, state=None, now=None, sent=None):
    """-> (байты .xlsx, подпись, id закупок) или None, если новых нет."""
    found = select(data, templates, state, now, sent)
    if not found:
        return None
    groups = group(found, templates)
    ids = {t['id'] for t in found}
    book = xlsx.workbook([(name, [row(t) for t in ts]) for name, ts in groups], HEADERS, WIDTHS, LINK_COL)
    return book, caption(len(ids), groups), ids


def send(data, templates, state=None, now=None):
    """Отправить выгрузку в служебную группу. -> число закупок или None (отправка выключена / Telegram не настроен).
    Отправленными закупки отмечаются только после отправки без ошибки."""
    chat = tgbot.service_chat()
    if not (chat and notify.tg_ready()):
        log.info('Выгрузка за сутки: служебная группа выключена или Telegram не настроен — пропуск')
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    sent = load_sent()
    since = _dt(sent['since']) if sent else start(None, now)
    res = build(data, templates, state, now, sent)
    if res is None:
        notify.tg_call('sendMessage', {'chat_id': chat, 'text': EMPTY})
        ids = set()
    else:
        book, text, ids = res
        notify.tg_document(chat, f'Радар_новые_{now.astimezone(MSK):%d.%m.%Y}.xlsx', book, caption=text)
    try:
        save_sent(sent, since, ids, now)
    except OSError as e:
        log.warning('Выгрузка за сутки: отметки об отправленном не сохранены: %s', e)
        tgbot.send_summary('Выгрузка за сутки отправлена, но отметки не сохранены — в следующий раз возможны повторы.')
    log.info('Выгрузка за сутки: отправлено закупок — %d', len(ids))
    return len(ids)
