"""ЕИС: ошибка отдельного запроса не теряет собранное; после 3 ответов 403 подряд площадка завершается досрочно."""
import os, sys, tempfile
from unittest import mock
from urllib.parse import urlsplit, parse_qs
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
os.environ['RADAR_VAR'] = tempfile.mkdtemp(prefix='radar-var-')  # место перебора ЕИС (eis-cursor.json) — не в рабочую папку
import requests
from radar import sources as S


def page(q, n):
    blocks = ''.join(f'''<div class="search-registry-entry-block">
      <div class="registry-entry__header-top__title">44-ФЗ Электронный аукцион</div>
      <div class="registry-entry__header-mid__number"><a href="/epz/order/notice/view?regNumber={q}{i}">№ {q}{i}</a></div>
      <div class="registry-entry__body-block"><div class="registry-entry__body-title">Объект закупки</div>
        <div class="registry-entry__body-value">Поставка {q} {i}</div></div>
    </div>''' for i in range(n))
    return '<html>' + blocks + '</html>'


class R:
    def __init__(self, text, status=200): self.text, self.status_code = text, status


class FakeGet:
    def __init__(self, good, timeout=()):
        self.good, self.calls, self.repass, self.timeout = good, [], 0, set(timeout)

    def __call__(self, s, url, tries=4, **kw):
        if 'home.html' in url:
            self.repass += 1
            return R('<html>ЕИС</html>')
        q = parse_qs(urlsplit(url).query)['searchString'][0]
        self.calls.append(q)
        if q in self.good:
            return R(page(q, self.good[q]))
        if q in self.timeout:
            raise requests.ConnectTimeout('timed out: ' + url)
        raise requests.HTTPError('403 Client Error: Forbidden for url: ' + url, response=R('', 403))


s = requests.Session()
ids = lambda res: [x['t'].replace('Поставка', '').replace(' ', '') for x in res]  # «Поставка a 0» → a0
with mock.patch.object(S.time, 'sleep'):
    # 1) a, b — успешно; x, y, z — 403 подряд → стоп; c не запрашивается; собранное возвращается
    S._eis_last_repass = 0.0
    fg = FakeGet({'a': 3, 'b': 2, 'c': 5})
    with mock.patch.object(S, 'get', fg):
        S.begin(None)
        res = S.eis(s, ['a', 'b', 'x', 'y', 'z', 'c'], [], [])
        assert ids(res) == ['a0', 'a1', 'a2', 'b0', 'b1'], res
        assert fg.calls == ['a', 'b', 'x', 'y', 'z'], fg.calls
        assert fg.repass == 1, fg.repass  # проверка браузера заново — после 1-го 403, второй раз не раньше чем через 2 мин
        assert S.partial(), 'площадка должна быть отмечена как неполная'

    # 2) одиночный 403 в середине не останавливает перебор, счётчик сбрасывается после успеха
    fg = FakeGet({'a': 1, 'b': 1, 'c': 1, 'd': 1})
    S._eis_last_repass = 0.0
    with mock.patch.object(S, 'get', fg), mock.patch.object(S, 'EIS_REPASS_EVERY', 0):
        S.begin(None)
        res = S.eis(s, ['a', 'x', 'b', 'y', 'c', 'z', 'd'], [], [])
        assert ids(res) == ['a0', 'b0', 'c0', 'd0'], res
        assert fg.repass == 3 and S.partial()

    # 3) не удался ни один запрос — исключение, как раньше (площадка «не ответила», прежние закупки сохраняются)
    fg = FakeGet({})
    with mock.patch.object(S, 'get', fg):
        S.begin(None)
        try:
            S.eis(s, ['x', 'y', 'z', 'w'], [], [])
            raise AssertionError('ожидалось исключение')
        except requests.HTTPError:
            pass
        assert fg.calls == ['x', 'y', 'z'], fg.calls

    # 4) без ошибок — неполной не считается; при 50 записях запрашивается 2-я страница (заглушка отдаёт 50 и на ней)
    fg = FakeGet({'a': 50, 'b': 1})
    with mock.patch.object(S, 'get', fg):
        S.begin(None)
        res = S.eis(s, ['a', 'b'], [], [])
        assert len(res) == 101 and fg.calls == ['a', 'a', 'b'] and not S.partial(), (len(res), fg.calls)
    # 5) таймаут по URL, в котором есть «403» (ИНН, слово), — не ответ 403: проверку заново не проходим, 403 не считаем
    fg = FakeGet({'a': 1}, timeout={'7704030000', '403'})
    S._eis_last_repass = 0.0
    with mock.patch.object(S, 'get', fg):
        S.begin(None)
        res = S.eis(s, ['a', '403', '7704030000'], [], [])
        assert ids(res) == ['a0'] and fg.repass == 0 and S.partial() and 'ответа 403' not in S.partial(), (fg.repass, S.partial())
    assert S.status_of(requests.ConnectTimeout('x 403')) is None
    assert S.status_of(requests.HTTPError('x', response=R('', 403))) == 403

# 6) get(): 403 и 5xx бросаются с response — код ответа виден вызывающему
class Sess:
    def __init__(self, code): self.code, self.cookies = code, requests.cookies.RequestsCookieJar()
    def get(self, url, **kw): return R('<html></html>', self.code)
with mock.patch.object(S.time, 'sleep'):
    for code in (403, 503):
        try:
            S.get(Sess(code), 'https://zakupki.gov.ru/x?inn=7704030000', tries=1)
            raise AssertionError('ожидалось исключение')
        except requests.HTTPError as e:
            assert S.status_of(e) == code, (code, e)
print('test_eis_403: OK')
