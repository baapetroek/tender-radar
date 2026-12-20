"""#6: глубокая проверка ТЭК-Торг — код ответа в журнал и статистику сайта, 4xx в кэше 3 дня, 5xx/сеть — сутки,
bi_* — карточка ЕИС по номеру (без номера не проверяется), 4xx страницы ТЭК-Торг -> запасная карточка ЕИС."""
import logging, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import requests
from radar import klod, sources as S

klod.time.sleep = lambda x: None
HIT = '<html>Предмет: вакуумный выключатель ВВ/TEL-10</html>'
EIS223 = S.eis_link('32616682980')


class R:
    def __init__(s, text='', code=200): s.text, s.status_code, s.headers = text, code, {}
    def raise_for_status(s):
        if s.status_code >= 400:
            raise requests.HTTPError(f'{s.status_code} Error', response=s)


class Sess:
    def __init__(s, pages): s.pages, s.calls = pages, []
    def get(s, u, **k):
        s.calls.append(u)
        v = s.pages.get(u, '<html></html>')
        if isinstance(v, Exception):
            raise v
        return R(*v) if isinstance(v, tuple) else R(v)


def it(u, n='ЗП-1', **kw):
    return {'t': 'Поставка электрооборудования для подстанций', 'c': 'ПАО Россети Центр', 'u': u, 'n': n, **kw}


def mk(pages):
    return klod.Klod({'deep': {'enabled': True, 'maxPerRun': 100}}, tempfile.mkdtemp(), Sess(pages))


logs = []
h = logging.Handler()
h.emit = lambda r: logs.append(r.getMessage())
klod.log.addHandler(h)
klod.log.setLevel(logging.INFO)

# 1) 404 ТЭК-Торг без номера ЕИС: код в журнале и в статистике сайта, в кэше с кодом; кэш 3 дня
TT = 'https://www.tektorg.ru/zakupki/procedures/101'
k = mk({TT: ('', 404)})
assert k.match('tek:1', it(TT)) == (False, '', 0)
assert k.cache['tek:1']['code'] == 404 and k.cache['tek:1']['err'] == 'HTTPError'
assert any('HTTPError 404 (www.tektorg.ru)' in m for m in logs), logs
k.save()
assert '[404×1]' in k.stats['hosts'] and 'ошибок 1' in k.stats['hosts'], k.stats['hosts']
k.cache['tek:1']['at'] = time.time() - 2 * 86400
assert k._fresh('tek:1')                      # 4xx: через 2 дня ещё в кэше
k.cache['tek:1']['at'] = time.time() - 3 * 86400 - 60
assert not k._fresh('tek:1')                  # через 3 дня — снова проверяется
for c403 in (403, 429):                        # антибот и частота — временный отказ: сутки
    k.cache['tek:x'] = {'at': time.time() - 86400 - 60, 'hit': [], 'err': 'HTTPError', 'code': c403}
    assert not k._fresh('tek:x'), c403

# 2) 5xx и сеть — как раньше, сутки
k = mk({TT: ('', 503), 'https://www.tektorg.ru/zakupki/procedures/102': requests.ConnectionError('down')})
k.match('tek:2', it(TT))
k.match('tek:3', it('https://www.tektorg.ru/zakupki/procedures/102'))
assert k.cache['tek:2']['code'] == 503 and 'code' not in k.cache['tek:3']
for key in ('tek:2', 'tek:3'):
    k.cache[key]['at'] = time.time() - 86400 - 60
    assert not k._fresh(key)
k.save()
assert '503×1' in k.stats['hosts'] and 'ConnectionError×1' in k.stats['hosts'], k.stats['hosts']

# 3) 4xx страницы ТЭК-Торг, номер ЕИС известен -> та же проверка по карточке ЕИС, лимит один
k = mk({TT: ('', 404), EIS223: HIT})
ok, why, sc = k.match('tek:4', it(TT, n='32616682980'))
assert ok and 'вакуумный выключатель' in why, why
assert k.s.calls == [TT, EIS223], k.s.calls
assert len(k.checked) == 1 and k.stats['errors'] == 0 and 'err' not in k.cache['tek:4']
assert any('проверяю карточку ЕИС' in m for m in logs)

# 4) bi_*: с номером ЕИС — сразу карточка ЕИС; без номера — не проверяется и лимит не тратит
k = mk({EIS223: HIT})
assert k.deep_url(it('https://www.tektorg.ru/bi_223fz/procedures/7', n='32616682980')) == EIS223
assert k.deep_url(it('https://www.tektorg.ru/bi_223fz/procedures/8')) is None
assert k.deep_url(it(TT)) == TT and k.deep_url(it(EIS223)) == EIS223
assert k.match('tek:5', it('https://www.tektorg.ru/bi_223fz/procedures/7', n='32616682980'))[0]
assert k.match('tek:6', it('https://www.tektorg.ru/bi_223fz/procedures/8')) == (False, '', 0)
assert k.s.calls == [EIS223] and len(k.checked) == 1

# 5) prefetch: bi_* без номера в очередь не попадает
k = mk({})
k.prefetch([('tek:7', it('https://www.tektorg.ru/bi_44fz/procedures/9'))])
assert k.s.calls == [] and not k.checked
print('ok')
