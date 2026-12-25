"""Выгрузка актуальных закупок для Google-таблицы (вкладка Claude_Шаблоны).

Робот кладёт список в закрытый репозиторий TG_REPO: sheet/tenders.json (перезаписывается после каждого прогона).
Скрипт Google (bot/apps-script/Code.gs, функция sheetSync) раз в день в 17:00 МСК дописывает в таблицу
только новые закупки. Пароль сайта и зашифрованные файлы в Google не попадают — только этот список.
"""
import base64, datetime, json, logging, os
from . import notify

log = logging.getLogger('radar')
MSK = datetime.timezone(datetime.timedelta(hours=3))
PATH = 'sheet/tenders.json'


def _msk(iso, with_time=True):
    try:
        d = datetime.datetime.fromisoformat(str(iso).replace('Z', '+00:00'))
        if d.tzinfo is None:
            d = d.replace(tzinfo=MSK)
        d = d.astimezone(MSK)
        return d.strftime('%d.%m.%Y %H:%M') if with_time else d.strftime('%d.%m.%Y')
    except Exception:
        return ''


def rows(data, labels=None):
    """Актуальные закупки (подача не закончилась) в виде плоских записей для таблицы."""
    now = datetime.datetime.now(datetime.timezone.utc)
    names = {t['id']: t.get('name', '') for t in data.get('templates', [])}
    out = []
    for t in data.get('tenders', []):
        dl = t.get('deadline')
        if dl:
            try:
                d = datetime.datetime.fromisoformat(dl.replace('Z', '+00:00'))
                if d.tzinfo is None:
                    d = d.replace(tzinfo=MSK)
                if d < now:
                    continue
            except ValueError:
                pass
        g = t.get('geo') or {}
        out.append({
            'id': t['id'], 'number': str(t.get('number') or ''), 'title': t.get('title') or '', 'customer': t.get('customer') or '',
            'inn': str(t.get('inn') or ''), 'price': t.get('price'), 'currency': t.get('currency') or 'RUB',
            'law': t.get('law') or '', 'method': t.get('method') or '', 'platform': t.get('etp') or t.get('platform') or '',
            'region': g.get('region') or t.get('region') or '', 'city': g.get('city') or '', 'address': g.get('addr') or '',
            'published': _msk(t.get('published'), False), 'deadline': _msk(dl), 'url': t.get('url') or '',
            'templates': ', '.join(n for n in (names.get(i, i) for i in t.get('templateIds') or []) if n),
            'found': _msk(t.get('foundAt'), False),
            'prequal': ', '.join(x for x in ({'by': 'по отбору', 'pq': 'предварительный отбор'}.get(t.get('prequal'), ''),
                                             'рамочный договор' if t.get('frame') else '') if x)})
    out.sort(key=lambda r: (r['found'][6:] + r['found'][3:5] + r['found'][:2], r['number']))
    return out


def export(data):
    """Записать sheet/tenders.json в закрытый репозиторий. Возвращает число записей или None."""
    if not os.environ.get('TG_REPO') or not os.environ.get('GITHUB_TOKEN'):
        return None
    rs = rows(data)
    body = json.dumps({'updated': datetime.datetime.now(MSK).strftime('%d.%m.%Y %H:%M'), 'rows': rs}, ensure_ascii=False).encode()
    cur = notify._gh('GET', PATH)
    req = {'message': f'Таблица: {len(rs)} актуальных закупок', 'content': base64.b64encode(body).decode()}
    if cur.status_code == 200:
        req['sha'] = cur.json()['sha']
    r = notify._gh('PUT', PATH, json=req, timeout=120)
    if r.status_code >= 300:
        raise notify.TgError(f'GitHub: HTTP {r.status_code} {r.text[:200]}')
    log.info('Для Google-таблицы выгружено %d актуальных закупок', len(rs))
    return len(rs)
