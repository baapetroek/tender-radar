"""Закупки радара для сверки с Контур.Закупками (служба tender-radar-kontur, раз в сутки в 07:50 МСК).

Сервер в Google не ходит: как и sheet.py, кладёт список в закрытый репозиторий TG_REPO — sheet/kontur-radar.json
(перезаписывается). Проект бота в Google (apps-script/radar.gs, konturRadarSync, 08:20 МСК) дописывает закупки во
вкладку «Журнал выгрузки» большой таблицы (дубли по номеру отсекает), а скрипт, привязанный к таблице
(scripts/kontur/sheet.gs в штабе, без токенов), в 08:40 МСК пересчитывает «Сравнение с радаром».

В файле — закупки радара, найденные (foundAt) за последние 2 суток, без дублей по номеру и номеру ЕИС.
В журнал — только счётчики.
"""
import base64, datetime, json, logging, os, re, time

from . import notify

log = logging.getLogger('radar')
MSK = datetime.timezone(datetime.timedelta(hours=3))
PATH = 'sheet/kontur-radar.json'
HOURS = 48


def norm_num(v):
    """Номер закупки для сопоставления: без пробелов и «№», регистр не важен; номер ЕИС (11 или 19 цифр) — только
    цифры. Так же — normNum_ в скрипте таблицы."""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v if v is not None else '').replace('\u00a0', ' ').upper().replace('№', '')
    s = re.sub(r'\s+', '', s).lstrip("'")
    if re.fullmatch(r'[\d\-./]+', s):
        d = re.sub(r'\D', '', s)
        if len(d) in (11, 19):
            return d
    return s


def _dt(v):
    s = str(v or '').strip()
    if not s:
        return None
    try:
        d = datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=MSK)


def radar_items(data, now=None, hours=HOURS):
    """Закупки радара с foundAt за последние hours часов, без дублей по номеру (и номеру ЕИС).
    Шаблон радара — имена templateIds; без шаблона — вид (kind)."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    since = now - datetime.timedelta(hours=hours)
    names = {t.get('id'): t.get('name', '') for t in data.get('templates', [])}
    out, seen = [], set()
    for t in data.get('tenders', []):
        found = _dt(t.get('foundAt'))
        num = str(t.get('number') or '').strip()
        if not num or found is None or not (since <= found <= now):
            continue
        keys = {k for k in (norm_num(num), norm_num(t.get('eis'))) if k}
        if keys & seen:
            continue
        seen |= keys
        tpl = ', '.join(n for n in (names.get(i) or i for i in t.get('templateIds') or []) if n)
        if not tpl:
            tpl = ('вид: ' + t['kind']) if t.get('kind') else 'без шаблона'
        pub = _dt(t.get('published'))
        out.append({'number': num, 'eis': str(t.get('eis') or '').strip(), 'inn': str(t.get('inn') or '').strip(),
                    'title': t.get('title') or '', 'customer': t.get('customer') or '', 'etp': t.get('etp') or t.get('platform') or '',
                    'published': pub.astimezone(MSK).strftime('%d.%m.%Y') if pub else '', 'template': tpl,
                    'url': t.get('url') or ''})
    return out


def read_local(path, pw, tries=3, pause=5, sleep=time.sleep):
    """Рабочая копия data.enc.json; прогон мог как раз её перезаписывать — при ошибке JSON повторить."""
    from .crypto import decrypt_file
    for i in range(tries):
        try:
            return decrypt_file(path, pw)
        except ValueError:  # json.JSONDecodeError — подкласс ValueError (файл дописывается)
            if i == tries - 1:
                raise
            sleep(pause)


def export(data, now=None):
    """Записать sheet/kontur-radar.json в TG_REPO. -> число закупок или None (TG_REPO не настроен)."""
    if not os.environ.get('TG_REPO') or not os.environ.get('GITHUB_TOKEN'):
        log.info('Сверка с Контуром: нет TG_REPO — пропуск')
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    items = radar_items(data, now)
    body = json.dumps({'v': 1, 'updated': now.astimezone(MSK).isoformat(timespec='seconds'), 'hours': HOURS,
                       'radar': items}, ensure_ascii=False).encode()
    cur = notify._gh('GET', PATH)
    req = {'message': f'Сверка с Контуром: {len(items)} закупок радара', 'content': base64.b64encode(body).decode()}
    if cur.status_code == 200:
        req['sha'] = cur.json()['sha']
    r = notify._gh('PUT', PATH, json=req, timeout=120)
    if r.status_code >= 300:
        raise notify.TgError(f'GitHub: HTTP {r.status_code}')
    log.info('Сверка с Контуром: закупок радара за %d ч — %d (файл для таблицы обновлён)', HOURS, len(items))
    return len(items)
