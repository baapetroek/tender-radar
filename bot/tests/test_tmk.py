"""ЭТП ТМК: разбор полей, пагинация по totalCount, остановка на 403/429/не-JSON с mark_partial, пауза 2 с; без сети."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from radar import sources as S


def proc(i, title='Закупка сетки', subj='сетка нержавеющая', price='0.00', start=None, cur='RUB'):
    return {'id': i, 'registry_number': f'COM{i}', 'title': title, 'short_name': 'Филиал ПАО «ТМК» ВТЗ', 'date_published': '2026-12-22T09:18:12Z',
            'total_price': price, 'currency_name': cur,
            'lots': [{'subject': subj, 'status': 2, 'start_price': start, 'date_end_registration': '2026-12-25T05:00:00Z'}]}


class R:
    def __init__(self, code=200, data=None, text=None):
        self.status_code, self._d = code, data
        self.text = text if text is not None else 'x'

    def json(self):
        if self._d is None:
            raise ValueError('not json')
        return self._d


class Sess:
    def __init__(self, total, fail_at=None, fail=None):
        self.total, self.fail_at, self.fail, self.posts, self.gets, self.bodies = total, fail_at, fail, 0, [], []

    def get(self, url, **kw):
        self.gets.append(url)
        return R(200, text='<html>')

    def post(self, url, **kw):
        n, self.posts = self.posts, self.posts + 1
        self.bodies.append((url, kw.get('json'), kw.get('headers')))
        if n == self.fail_at:
            return self.fail
        start = kw['json']['data'][0]['start']
        items = [proc(start + k + 1) for k in range(25) if start + k < self.total]
        return R(200, {'result': {'totalCount': self.total, 'procedures': items}})


sleeps = []
S.time.sleep = lambda x: sleeps.append(x)


def run(sess):
    S.begin()
    sleeps.clear()
    return S.tmk(sess, ['х'], [], []), S.partial()


# 1) разбор полей
s = Sess(0)
s.post = lambda url, **kw: R(200, {'result': {'totalCount': 3, 'procedures': [
    proc(1, subj='сетка нержавеющая'), proc(2, title='Бесшовные трубы', subj='Бесшовные трубы', start='1 500.50'),
    proc(3, price='99.90', cur='RUB')]}})
s.gets, s.bodies = [], []
res, part = run(s)
assert part == '' and len(res) == 3
a, b, c = res
assert a['n'] == 'COM1' and a['t'] == 'Закупка сетки: сетка нержавеющая' and a['c'] == 'Филиал ПАО «ТМК» ВТЗ'
assert a['pr'] is None and a['d'] == '2026-12-25T05:00:00Z' and a['pub'] == '2026-12-22T09:18:12Z'
assert a['u'] == 'https://zakupki.tmk-group.com/#com/procedure/view/procedure/1' and a['m'] == 'ЭТП ТМК' and a['law'] == 'Коммерческие'
assert b['t'] == 'Бесшовные трубы' and b['pr'] == 1500.5, b      # subject совпал с title — не дублируется; цена лота
assert c['pr'] == 99.9                                           # цена из total_price, если у лота нет
assert S.is_open(a['d'])

# 2) пагинация: 60 закупок = 3 страницы, start 0/25/50, статус 2, лимит 25, пауза 2 с, куки с главной
s = Sess(60)
res, part = run(s)
assert part == '' and len(res) == 60 and s.posts == 3 and len({x['n'] for x in res}) == 60
assert s.gets == ['https://zakupki.tmk-group.com/']
assert [b[1]['data'][0]['start'] for b in s.bodies] == [0, 25, 50]
url, body, hdr = s.bodies[0]
assert url == 'https://zakupki.tmk-group.com/index.php?rpctype=direct&module=default'
assert body['data'][0]['status'] == 2 and body['data'][0]['limit'] == 25 and body['action'] == 'Procedure' and body['method'] == 'list'
assert hdr['X-Requested-With'] == 'XMLHttpRequest' and hdr['Referer'] == 'https://zakupki.tmk-group.com/'
assert sleeps == [2, 2, 2], sleeps
res, _ = run(Sess(50))
assert len(res) == 50 and sleeps == [2, 2]                       # ровно 2 страницы, лишнего запроса нет

# 3) остановка: 429, 403, не JSON, JSON без списка — собранное возвращается, mark_partial, повторов нет
for bad in (R(429, {'x': 1}), R(403, text='captcha'), R(200, None, '<html>captcha</html>'), R(200, {'result': {}})):
    s = Sess(100, fail_at=1, fail=bad)
    res, part = run(s)
    assert len(res) == 25 and s.posts == 2 and part.startswith('ЭТП ТМК'), (bad.status_code, len(res), s.posts, part)
s = Sess(100, fail_at=0, fail=R(429))
res, part = run(s)
assert res == [] and s.posts == 1 and part

# 4) главная вернула 403 — запросов к API нет
s = Sess(100)
s.get = lambda url, **kw: R(403)
res, part = run(s)
assert res == [] and s.posts == 0 and part

# 5) остановка по time_up
s = Sess(100)
S.begin(deadline=0.001)
S.time.sleep = lambda x: None
import time as _t; _t.sleep(0.01)
res = S.tmk(s, [], [], [])
assert res == [] and S.partial()

# 6) поиск по запросу (вне collect, без begin()): query, одна страница
class Fresh(S.threading.Thread):
    def run(self):
        self.s = Sess(100)
        self.res = S.tmk(self.s, ['реклоузер'], [], [])


th = Fresh()
th.start(); th.join()
assert th.s.posts == 1 and len(th.res) == 25, (th.s.posts, len(th.res))
f = th.s.bodies[0][1]['data'][0]
assert f['query'] == 'реклоузер' and f['status'] == 2 and f['limit'] == 25 and f['start'] == 0
# то же в быстром режиме (бот поиска), хотя begin() был
S.FAST = True
s = Sess(100); S.begin()
res = S.tmk(s, ['труба'], [], [])
assert s.posts == 1 and s.bodies[0][1]['data'][0]['query'] == 'труба'
S.FAST = False
# в collect() запроса нет, обход полный
s = Sess(60); res, _ = run(s)
assert s.posts == 3 and all('query' not in b[1]['data'][0] for b in s.bodies)

# 7) срок — максимум по лотам; цена — сумма открытых лотов; дедуп по номеру; пустая страница
x = proc(7)
x['lots'] = [dict(x['lots'][0], start_price='100', date_end_registration='2026-12-25T05:00:00Z'),
             dict(x['lots'][0], start_price='50.5', date_end_registration='2026-12-30T05:00:00Z'),
             dict(x['lots'][0], status=3, start_price='999', date_end_registration='2027-01-30T05:00:00Z')]
y = proc(8); y['registry_number'] = 'COM7'      # другой id, тот же номер
s = Sess(0)
s.post = lambda url, **kw: R(200, {'result': {'totalCount': 2, 'procedures': [x, y]}})
res, part = run(s)
assert len(res) == 1 and res[0]['pr'] == 150.5 and res[0]['d'] == '2026-12-30T05:00:00Z', res
s = Sess(0)
s.post = lambda url, **kw: R(200, {'result': {'totalCount': 100, 'procedures': []}})
res, part = run(s)
assert res == [] and 'пуст' in part or part.startswith('ЭТП ТМК'), part
assert 'пустая страница' in part

# 8) реестр
assert S.SOURCES['ЭТП ТМК'] is S.tmk
import radar_bot as B
assert B.PREFIX['ЭТП ТМК'] == 'tmk'
print('OK test_tmk')
