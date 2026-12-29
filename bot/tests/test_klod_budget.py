"""Клод: статистика сайтов и пропуск пустых, очередь по приоритету, лимит по уникальным закупкам и крайний срок."""
import datetime, json, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from radar import klod

HIT = '<html>Предмет: вакуумный выключатель ВВ/TEL-10</html>'
EMPTY = '<html></html>'


class R:
    def __init__(s, text=''): s.text, s.status_code, s.headers = text, 200, {}
    def raise_for_status(s): pass


class Sess:
    def __init__(s, pages): s.pages, s.calls = pages, []
    def get(s, u, **k): s.calls.append(u); return R(s.pages.get(u, EMPTY))


klod.time.sleep = lambda x: None  # паузы между запросами в тесте не нужны
CUST = 'ПАО Россети Центр'


def it(u, t='Поставка электрооборудования для подстанций', d=None, c=CUST):
    return {'t': t, 'c': c, 'u': u, 'd': d}


def mk(base, pages, mx=100):
    return klod.Klod({'deep': {'enabled': True, 'maxPerRun': mx}}, base, Sess(pages))


def day(n):
    return (datetime.datetime.now(klod.MSK) + datetime.timedelta(days=n)).isoformat()


# 1) старый формат кэша читается; статистика сайтов пишется рядом, пустой сайт пропускается 3 дня
base = tempfile.mkdtemp()
path = os.path.join(base, 'deep-cache.json')
json.dump({'old:1': {'at': time.time(), 'hit': ['реклоузер'], 'pos': []}, 'bad': 5}, open(path, 'w', encoding='utf-8'))
k = mk(base, {'https://good.ru/1': HIT})
assert k.cache.keys() == {'old:1'} and k.hstat == {}, k.cache
assert k.match('old:1', it('https://x.ru/1'))[0] is True and k.stats['cached'] == 1
# прогон 1: 6 пустых проверок на lot-online, 1 находка на good.ru
for i in range(6):
    assert k.match(f'lot:{i}', it(f'https://lot.ru/{i}'))[0] is False
assert k.match('good:1', it('https://good.ru/1'))[0] is True
k.save()
data = json.load(open(path, encoding='utf-8'))
assert data['__hosts__']['hosts']['lot.ru']['runs'] == [[6, 0, 6, 0]] and data['__hosts__']['hosts']['good.ru']['runs'] == [[1, 1, 0, 0]], data
assert 'lot.ru: проверено 6, найдено 0, пропущено как пустой 0' in k.stats['hosts'], k.stats['hosts']
assert 'good.ru: проверено 1, найдено 1' in k.stats['hosts']
# старый код (до правки) прочитает новый файл: все значения — словари, у служебной записи есть 'at'
assert all(isinstance(v, dict) and 'at' in v for v in data.values())
# прогон 2: после 4 проверок (6 + 4 = 10 без находок) сайт пропускается до конца прогона и 3 дня
k = mk(base, {})
res = [k.match(f'lot2:{i}', it(f'https://lot.ru/2{i}')) for i in range(8)]
assert k.hosts['lot.ru'][0] == 4 and k.stats['skipped_empty'] == 4 and k.stats['skipped_budget'] == 0, (k.hosts, k.stats)
k.match('lot2:7', it('https://lot.ru/27'))  # повтор той же закупки не считается второй раз
assert k.stats['skipped_empty'] == 4
k.save()
assert 'пропущено как пустой 4' in k.stats['hosts'] and 'lot.ru до' in k.stats['empty_hosts'], k.stats
until = json.load(open(path, encoding='utf-8'))['__hosts__']['hosts']['lot.ru']['until']
assert 3 * 86400 - 60 < until - time.time() <= 3 * 86400
# прогон 3: пауза идёт — ни одного запроса на lot.ru
k = mk(base, {})
k.prefetch([(f'lot3:{i}', it(f'https://lot.ru/3{i}')) for i in range(5)])
assert not k.s.calls and k.stats['skipped_empty'] == 5 and k.stats['deep_checked'] == 0
k.save()
# через 3 дня — снова пробуем, история чистая
d = json.load(open(path, encoding='utf-8'))
d['__hosts__']['hosts']['lot.ru']['until'] = time.time() - 1
json.dump(d, open(path, 'w', encoding='utf-8'))
k = mk(base, {})
assert k.hstat['lot.ru'] == {'runs': [], 'until': 0, 'probation': 1}
assert k.match('lot4:1', it('https://lot.ru/41'))[0] is False and k.s.calls == ['https://lot.ru/41']
# первый прогон после паузы сайт не судится до конца прогона: 12 пустых проверок — все выполняются
for i in range(2, 13):
    k.match(f'lot4:{i}', it(f'https://lot.ru/4{i}'))
assert k.hosts['lot.ru'][0] == 12 and k.stats.get('skipped_empty', 0) == 0, k.hosts
k.save()  # в конце прогона — судим: 12 пустых проверок -> снова пауза
assert json.load(open(path, encoding='utf-8'))['__hosts__']['hosts']['lot.ru']['until'] > time.time()
# сайт с находкой в окне не пропускается, сколько бы ни было проверок
k = mk(tempfile.mkdtemp(), {'https://ok.ru/0': HIT})
for i in range(15):
    k.match(f'ok:{i}', it(f'https://ok.ru/{i}'))
assert k.hosts['ok.ru'][0] == 15 and k.stats.get('skipped_empty', 0) == 0
# испорченная служебная запись не ломает чтение
p2 = tempfile.mkdtemp()
json.dump({'__hosts__': {'at': 1, 'hosts': 'мусор'}, 'a:1': {'at': time.time(), 'hit': []}}, open(os.path.join(p2, 'deep-cache.json'), 'w'))
k = mk(p2, {})
assert k.hstat == {} and 'a:1' in k.cache
json.dump([1, 2], open(os.path.join(p2, 'deep-cache.json'), 'w'))
assert mk(p2, {}).cache == {}

# 2) очередь: ближайший срок, затем частичное совпадение; без ссылки — не в очереди и не тратит лимит
k = mk(tempfile.mkdtemp(), {}, mx=3)
ents = [
    ('a:far', it('https://a.ru/far', d=day(20))),
    ('a:none', it('https://a.ru/none')),  # без срока — в конец
    ('a:soon-plain', it('https://a.ru/sp', t='Поставка оборудования', d=day(2))),
    ('a:soon-partial', it('https://a.ru/spp', t='Поставка трансформаторов', d=day(2))),  # трансформатор без напряжения
    ('a:nolink', {'t': 'Поставка электрооборудования', 'c': CUST, 'd': day(1)}),
    ('a:mid', it('https://a.ru/mid', d=day(5))),
    ('a:soon-partial', it('https://a.ru/spp', t='Поставка трансформаторов', d=day(2))),  # дубль из другого запроса
]
k.prefetch(ents)
assert k.s.calls == ['https://a.ru/spp', 'https://a.ru/sp', 'https://a.ru/mid'], k.s.calls
assert k.stats['deep_checked'] == 3 and k.stats['skipped_budget'] == 2, k.stats  # far и none, каждая по разу
# основной проход: проверенные берутся из результатов очереди (не «из кэша»), остальные — без загрузок
n = len(k.s.calls)
for key, x in ents:
    k.match(key, x)
assert len(k.s.calls) == n and k.stats['cached'] == 0 and k.stats['skipped_budget'] == 2, k.stats
assert k.match('a:nolink', ents[4][1]) == (False, '', 0)
# одна ссылка под двумя ключами (разные площадки) — одна загрузка
k = mk(tempfile.mkdtemp(), {'https://b.ru/1': HIT})
k.prefetch([('p1:1', it('https://b.ru/1')), ('p2:1', it('https://b.ru/1'))])
assert k.s.calls == ['https://b.ru/1'] and k.stats['deep_checked'] == 1
assert k.match('p2:1', it('https://b.ru/1'))[0] is True and k.stats['cached'] == 0

# 3) лимит: явный maxPerRun из шаблона соблюдается (40 = 40), 100 — по умолчанию и верхний предел
assert mk(tempfile.mkdtemp(), {}, mx=None).max == 100
assert mk(tempfile.mkdtemp(), {}, mx=40).max == 40
assert mk(tempfile.mkdtemp(), {}, mx='40').max == 40
assert mk(tempfile.mkdtemp(), {}, mx=7).max == 7
assert mk(tempfile.mkdtemp(), {}, mx=100).max == 100
assert mk(tempfile.mkdtemp(), {}, mx=500).max == 100
assert mk(tempfile.mkdtemp(), {}, mx=0).max == 100
assert mk(tempfile.mkdtemp(), {}, mx='abc').max == 100
os.environ['RADAR_DEEP_MAX'] = '150'
assert mk(tempfile.mkdtemp(), {}, mx=40).max == 150
del os.environ['RADAR_DEEP_MAX']
k = mk(tempfile.mkdtemp(), {}, mx=40)
ents = [(f'h{i % 30}:{i}', it(f'https://h{i % 30}.ru/{i}')) for i in range(60)]
k.prefetch(ents)
assert k.stats['deep_checked'] == 40 and k.stats['skipped_budget'] == 20, k.stats
k = mk(tempfile.mkdtemp(), {})
ents = [(f'h{i % 30}:{i}', it(f'https://h{i % 30}.ru/{i}')) for i in range(130)]  # 30 сайтов: ни один не «пустой» до лимита
k.prefetch(ents + ents[:50])
assert k.stats['deep_checked'] == 100 and len(k.s.calls) == 100 and k.stats['skipped_budget'] == 30, k.stats
# крайний срок останавливает очередь раньше лимита
k = mk(tempfile.mkdtemp(), {})
k.deadline = time.time() + 3600
orig = k.deep
cnt = [0]


def deep_then_late(u):
    cnt[0] += 1
    if cnt[0] == 5:
        k.deadline = time.time() - 1
    return orig(u)


k.deep = deep_then_late
k.prefetch([(f'q{i}:1', it(f'https://q{i}.ru/1')) for i in range(20)])
assert k.stats['deep_checked'] == 5 and k.stats['skipped_budget'] == 15, k.stats

# 4) ошибки сети — не проверки: 10 и 40 ConnectionError подряд паузу не ставят (в т. ч. после сохранения)
class Down:
    def __init__(s): s.calls = []
    def get(s, u, **k):
        s.calls.append(u)
        raise ConnectionError('net')


for n in (10, 40):
    b4 = tempfile.mkdtemp()
    for run_ in range(3):  # три прогона подряд — окно целиком из ошибок
        k = klod.Klod({'deep': {'enabled': True}}, b4, Down())
        k.prefetch([(f'g{run_}:{i}', it(f'https://etpgpb.ru/{run_}/{i}')) for i in range(n)])
        assert k.stats['errors'] == n and k.stats.get('skipped_empty', 0) == 0 and len(k.s.calls) == n, (n, k.stats)
        assert k.hosts['etpgpb.ru'][0] == 0 and k.hosts['etpgpb.ru'][7] == n, k.hosts
        k.save()
        assert 'ошибок %d' % n in k.stats['hosts'], k.stats['hosts']
    st = json.load(open(os.path.join(b4, 'deep-cache.json'), encoding='utf-8'))['__hosts__']['hosts'].get('etpgpb.ru', {})
    assert not st.get('until'), st

# 5) рабочий сайт: страницы со ссылками на документацию, находка в каждой ~7-й (15%) — не уходит на паузу никогда
DOC = '<html><a href="/doc/tz.pdf">Техническое задание</a>' + 'Поставка оборудования. ' * 60 + '</html>'
b5 = tempfile.mkdtemp()


class Work:
    def __init__(s): s.calls = []
    def get(s, u, **k):
        s.calls.append(u)
        if u.endswith('.pdf'):
            return R('')
        return R(HIT if int(u.rsplit('/', 1)[1]) % 7 == 0 else DOC)


klod.Klod._download = lambda self, u: b''  # файлы ТЗ пустые: находок в них нет
for run_ in range(5):
    k = klod.Klod({'deep': {'enabled': True}}, b5, Work())
    k.prefetch([(f'w{run_}:{i}', it(f'https://work.ru/{run_}/{i + 1}')) for i in range(60)])  # первые 6 — без находок
    assert k.stats.get('skipped_empty', 0) == 0 and k.hosts['work.ru'][0] == 60, (run_, k.stats)
    k.save()
assert not json.load(open(os.path.join(b5, 'deep-cache.json'), encoding='utf-8'))['__hosts__']['hosts']['work.ru'].get('until')
# тот же сайт без единой находки, но со ссылками на файлы — 40+ проверок, паузы нет (не пустой по признакам)
k = klod.Klod({'deep': {'enabled': True}}, tempfile.mkdtemp(), Sess({}))
k.s.pages = {f'https://docs.ru/{i}': DOC for i in range(45)}
k.prefetch([(f'd:{i}', it(f'https://docs.ru/{i}')) for i in range(45)])
assert k.stats.get('skipped_empty', 0) == 0 and k.hosts['docs.ru'][0] == 45
# запасное правило: 30 проверок с текстом, но без единой ссылки/файла и без находок -> пауза
TXT = '<html>' + 'Поставка оборудования. ' * 60 + '</html>'
k = klod.Klod({'deep': {'enabled': True}}, tempfile.mkdtemp(), Sess({f'https://txt.ru/{i}': TXT for i in range(40)}))
k.prefetch([(f't:{i}', it(f'https://txt.ru/{i}')) for i in range(40)])
assert k.hosts['txt.ru'][0] == 30 and k.stats['skipped_empty'] == 10, (k.hosts, k.stats)

# 6) порченый __hosts__: until не число, runs не список, старый формат прогонов — Klod не падает
b6 = tempfile.mkdtemp()
json.dump({'__hosts__': {'at': 1, 'hosts': {'a.ru': {'until': 'завтра', 'runs': 'x'}, 'b.ru': {'until': None, 'runs': [[50, 0], 'x', [1, 'y', 0, 0]]},
                                            'c.ru': {'until': [1], 'runs': []}, 'd.ru': 5}}}, open(os.path.join(b6, 'deep-cache.json'), 'w'))
k = mk(b6, {})
assert k.hstat['a.ru'] == {'until': 0, 'runs': []} and k.hstat['c.ru']['until'] == 0 and 'd.ru' not in k.hstat, k.hstat
assert not k.host_paused('a.ru') and not k.host_paused('b.ru')  # старый формат [проверено, найдено] не судит
k.match('b:1', it('https://b.ru/1'))
k.save()
print('test_klod_budget: OK')

# 6) ЕИС: карточка без ссылок на файлы (вложения на вкладке документов) — правило «30 проверок без ссылок» к ЕИС не применяется
k6 = klod.Klod({'id': 'x'}, tempfile.mkdtemp(), None)
st6 = {'runs': [[20, 0, 0, 0], [20, 0, 0, 0]], 'until': 0}
assert not k6._judge('zakupki.gov.ru', st6, [[20, 0, 0, 0]]) and st6['until'] == 0
st7 = {'runs': [[20, 0, 0, 0], [20, 0, 0, 0]], 'until': 0}
assert k6._judge('lot.example', st7, [[20, 0, 0, 0]]) and st7['until'] > 0
print('test_klod_budget ЕИС: OK')
