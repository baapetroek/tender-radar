"""Выгрузка новых за сутки (radar/daily.py, radar/xlsx.py): .xlsx открывается и разбирается как XML, имена листов,
отбор за 24 часа, листы по шаблонам, пустой случай — текст; служба и таймер в apply.sh."""
import datetime, io, json, os, re, sys, tempfile, zipfile
import xml.etree.ElementTree as ET
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from radar import daily, xlsx, notify, tgbot
os.environ['RADAR_VAR'] = tempfile.mkdtemp()

NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
NOW = datetime.datetime(2026, 12, 26, 8, 0, tzinfo=datetime.timezone.utc)


def book(raw):
    """-> {имя листа: (строки значений, xml-корень)}; все части должны быть корректным XML."""
    z = zipfile.ZipFile(io.BytesIO(raw))
    assert z.testzip() is None
    parts = {n: ET.fromstring(z.read(n)) for n in z.namelist()}
    out = {}
    for i, s in enumerate(parts['xl/workbook.xml'].findall('m:sheets/m:sheet', NS), 1):
        root = parts[f'xl/worksheets/sheet{i}.xml']
        rows = []
        for r in root.findall('m:sheetData/m:row', NS):
            vals = {}
            for c in r.findall('m:c', NS):
                col = re.match('[A-Z]+', c.get('r')).group()
                vals[col] = ''.join(c.itertext())
                assert c.find('m:f', NS) is None
            rows.append([vals.get(xlsx.col_letter(k), '') for k in range(len(daily.HEADERS))])
        out[s.get('name')] = (rows, root)
    return out, z


# имена листов
names = xlsx.sheet_names(['А[1]:*?/\\Б', 'х' * 40, 'Х' * 40, '', "'кавычки'", 'History', 'a\x01b'])
assert all(0 < len(n) <= 31 and not re.search(r'[\[\]:*?/\\\x01]', n) and n[0] != "'" and n[-1] != "'" for n in names), names
assert len({n.lower() for n in names}) == len(names) and 'History' not in names, names
assert names[1] == 'х' * 31 and names[2].endswith(' (2)')
# длина — в единицах UTF-16 (эмодзи считается за два), суррогатная пара не разрывается
wide = xlsx.sheet_names(['\U0001F600' * 20, '\U0001F600' * 20])
assert all(len(n.encode('utf-16-le')) <= 62 for n in wide) and wide[0] == '\U0001F600' * 15 and wide[1].endswith(' (2)'), wide
assert len(xlsx.cut('a' + '\U0001F600' * 20000, xlsx.MAX_CELL).encode('utf-16-le')) // 2 == 32767
assert len(xlsx.cut('ab' + '\U0001F600' * 20000, xlsx.MAX_CELL).encode('utf-16-le')) // 2 == 32766
# ссылки: сомнительный адрес остаётся текстом
for good in ('https://etp.ru/a?x=1&y=%20#f', 'HTTP://пример.рф/б', 'https://etp.ru:443/'):
    assert xlsx._link_target(good), good
for bad in ('', 'ftp://a.ru', 'javascript:alert(1)', 'etp.ru/x', 'https://', 'https:///x', 'https://[::1]/', 'https://a[b.ru/',
            'https://a.ru/%zz', 'https://a.ru/%2', 'https://a.ru/#a#b', 'https://a.ru/a b', ' https://a.ru', 'https://a.ru/\n',
            'https://a.ru/\x01', 'https://a.ru:abc/'):
    assert not xlsx._link_target(bad), repr(bad)
assert [xlsx.col_letter(i) for i in (0, 25, 26)] == ['A', 'Z', 'AA']


def T(n, hours, tids, **kw):
    f = (NOW - datetime.timedelta(hours=hours)).strftime('%Y-%m-%dT%H:%M:%SZ')
    return {'id': 'x-' + n, 'number': n, 'title': 'Поставка ' + n, 'templateIds': tids, 'foundAt': f,
            'deadline': '2027-01-20T10:00:00+03:00', **kw}


templates = [{'id': 't1', 'name': 'Дилерство / Клод'}, {'id': 't2', 'name': 'Рамки', 'exclude': ['металлолом*']},
             {'id': 't3', 'name': 'Пустой'}]
state = {'labels': tgbot.DEF_LABELS, 'items': {'x-SKIP': {'status': 'skip'}, 'x-TRK': {'status': 'track'}}}
data = {'tenders': [
    T('A', 1, ['t1', 't2'], price=1500000.5, frame=True, prequal='pq', url='https://etp.ru/a?x=1&y=2',
      title='=1+1 <&> \x0b_x0041_', geo={'region': 'Мурманская область'}, etp='ТЭК-Торг', customer='+ООО'),
    T('B', 23.9, ['t2'], price=100, currency='USD', url='javascript:alert(1)', prequal='by'),
    T('OLD', 24.1, ['t1']),
    T('FUT', -1, ['t1']),
    T('CLOSED', 2, ['t1'], deadline='2026-12-25T10:00:00+03:00'),
    T('TRK', 3, ['t1'], deadline='2026-12-25T10:00:00+03:00'),   # отслеживаемая — видна и после срока
    T('SKIP', 2, ['t1']),
    T('EXCL', 2, ['t2'], title='Реализация металлолома'),
    T('NOTPL', 2, ['deleted']),
    {'id': 'x-NOF', 'templateIds': ['t1']},
]}

assert [t['number'] for t in daily.select(data, templates, state, NOW)] == ['A', 'NOTPL', 'TRK', 'B']
raw, cap, ids = daily.build(data, templates, state, NOW)
assert ids == {'x-A', 'x-NOTPL', 'x-TRK', 'x-B'}
assert cap == 'Новые с последней выгрузки (4), по шаблонам: Рамки — 2, Дилерство / Клод — 1, Без шаблона — 1', cap
sheets, z = book(raw)
assert list(sheets) == ['Рамки', 'Дилерство Клод', 'Без шаблона'], list(sheets)
assert [r[0] for r in sheets['Без шаблона'][0][1:]] == ['NOTPL']
r1, root = sheets['Дилерство Клод']
assert r1[0] == list(daily.HEADERS) and [r[0] for r in r1[1:]] == ['TRK']  # A — только на листе основного
assert [r[0] for r in sheets['Рамки'][0][1:]] == ['A', 'B']
a, b = sheets['Рамки'][0][1:]
assert a[1] == '=1+1 <&> _x005F_x0041_' and a[2] == '+ООО' and a[3] == 'Мурманская область' and a[4] == '1500000.5'
assert a[5] == '20.01.2027 10:00' and a[6] == 'ТЭК-Торг' and a[7] == 'Рамочный договор, Предварительный отбор'
assert a[8] == '26.12.2026 10:00' and b[4] == '100 USD' and b[7] == 'По отбору' and b[9] == 'javascript:alert(1)'
assert root.find('.//m:pane', NS).get('state') == 'frozen' and root.find('m:autoFilter', NS).get('ref') == 'A1:J2'
root = sheets['Рамки'][1]
price = root.find('.//m:c[@r="E2"]', NS)
assert price.get('t') is None and price.get('s') == '3'
rels = z.read('xl/worksheets/_rels/sheet1.xml.rels').decode()
assert 'https://etp.ru/a?x=1&amp;y=2' in rels and 'javascript' not in rels

assert len(daily.caption(5, [('Ш' * 100, [1])] * 30).encode('utf-16-le')) // 2 <= 1024

# отправка: файл, пустой случай — текст, выключенная группа — ничего
sent = []
notify.tg_ready = lambda: True
notify.tg_document = lambda chat, name, d, caption='': sent.append(('doc', chat, name, caption))
notify.tg_call = lambda method, params=None, timeout=60: sent.append((method, params['chat_id'], params['text']))
os.environ.pop('TELEGRAM_SERVICE_CHAT', None)


def reset():
    try:
        os.unlink(daily.paths.path(daily.SENT_FILE))
    except FileNotFoundError:
        pass


def saved():
    return daily.load_sent()


day = datetime.timedelta(days=1)
# первый запуск — только за сутки
first = {'tenders': [T('NEW', 2, ['t1']), T('D2', 48, ['t1'])]}
assert daily.send(first, templates, state, NOW) == 1
assert sent[-1][:3] == ('doc', tgbot.SERVICE_CHAT, 'Радар_новые_26.12.2026.xlsx'), sent
assert set(saved()['sent']) == {'x-NEW'} and saved()['last'] == NOW.isoformat()
# на следующий день старое (до начала учёта) не всплывает, отправленное не повторяется
assert daily.send(first, templates, state, NOW + day) == 0 and sent[-1][2] == daily.EMPTY
# опубликованное с опозданием (найдено 48 ч назад, не отправлялось) досылается; старше 72 ч — нет
late = {'tenders': first['tenders'] + [T('LATE', -24, ['t1']), T('GONE', -20, ['t1'])]}
late['tenders'][-1]['foundAt'] = (NOW - datetime.timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')  # между выгрузками
late['tenders'][-2]['foundAt'] = NOW.strftime('%Y-%m-%dT%H:%M:%SZ')
assert [t['number'] for t in daily.select(late, templates, state, NOW + 2 * day, saved())] == ['LATE', 'GONE']
assert [t['number'] for t in daily.select(late, templates, state, NOW + 3 * day, saved())] == ['LATE']
assert daily.send(late, templates, state, NOW + 2 * day) == 2
assert set(saved()['sent']) == {'x-NEW', 'x-LATE', 'x-GONE'}
# записи старше 7 дней удаляются
assert daily.send({'tenders': []}, templates, state, NOW + 8 * day) == 0
assert set(saved()['sent']) == {'x-LATE', 'x-GONE'}
# ошибка отправки — не отмечаем
reset()
ok_doc = notify.tg_document


def boom(*a, **kw):
    raise notify.TgError('нет связи')


notify.tg_document = boom
try:
    daily.send(data, templates, state, NOW)
    raise AssertionError('ошибка должна дойти до вызывающего')
except notify.TgError:
    pass
assert saved() is None
notify.tg_document = ok_doc
assert daily.send(data, templates, state, NOW) == 4
# только закупки без действующего шаблона — файл с листом «Без шаблона», не «новых нет»
reset()
assert daily.send({'tenders': [T('N', 1, ['deleted'])]}, templates, state, NOW) == 1 and sent[-1][0] == 'doc'
assert sent[-1][3].endswith('Без шаблона — 1'), sent[-1]
for empty in ({'tenders': []}, {'tenders': [T('OLD', 30, ['t1'])]}):
    reset()
    assert daily.send(empty, templates, state, NOW) == 0
    assert sent[-1] == ('sendMessage', tgbot.SERVICE_CHAT, 'За сутки новых закупок нет'), sent[-1]
# испорченный файл отметок — как первый запуск
open(daily.paths.path(daily.SENT_FILE), 'w').write('не json')
assert saved() is None
os.environ['TELEGRAM_SERVICE_CHAT'] = 'off'
reset()
n = len(sent)
assert daily.send(data, templates, state, NOW) is None and len(sent) == n and saved() is None
os.environ.pop('TELEGRAM_SERVICE_CHAT')

# --daily-xlsx: данные с GitHub, при сбое — рабочая копия; пометок нет — не ошибка
import radar_bot
from radar.crypto import encrypt_obj
tmp = tempfile.mkdtemp()
for name, obj in (('data.enc.json', data), ('templates.enc.json', {'templates': templates})):
    json.dump(encrypt_obj(obj, 'test-pw', os.urandom(16)), open(os.path.join(tmp, name), 'w'))
os.environ.update(RADAR_PASSWORD='test-pw', RADAR_DIR=tmp)


def down(path):
    raise OSError('нет сети')


tgbot.gh_get = down
got = []
daily.send = lambda *a: got.append(a)
radar_bot.daily_xlsx()
assert got == [(data, templates, {})], 'рабочая копия'
tgbot.gh_get = lambda name: (open(os.path.join(tmp, name)).read(), 'sha') if os.path.exists(os.path.join(tmp, name)) else (None, None)
os.environ['RADAR_DIR'] = '/nonexistent'
radar_bot.daily_xlsx()
assert got[-1] == (data, templates, {}), 'с GitHub'

# apply.sh, var.sh, rekey.py
here = os.path.dirname(__file__)
ap = open(os.path.join(here, '..', 'system', 'apply.sh'), encoding='utf-8').read()
unit = ap.split('unit tender-radar-daily.service <<UNIT', 1)[1].split('UNIT', 1)[0]
assert 'User=radar' in unit and 'EnvironmentFile=$ENVF' in unit and '--daily-xlsx' in unit and 'Type=oneshot' in unit
timer = ap.split('unit tender-radar-daily.timer <<UNIT', 1)[1].split('UNIT', 1)[0]
assert 'OnCalendar=*-*-* 08:00:00 UTC' in timer and 'Persistent=true' in timer
assert re.search(r'enable --now [^\n]*tender-radar-daily\.timer', ap)
vs = open(os.path.join(here, '..', 'system', 'var.sh'), encoding='utf-8').read()
assert re.search(r'RUN_UNITS="[^"]*tender-radar-daily\.service', vs) and re.search(r'RADAR_TIMERS="[^"]*tender-radar-daily\.timer', vs)
rk = open(os.path.join(here, '..', 'rekey.py'), encoding='utf-8').read()
assert "'tender-radar-daily.timer'" in rk and "'tender-radar-daily.service'" in rk
print('OK: выгрузка новых за сутки')
