"""Крайние сроки после опроса: Клод с истёкшим сроком не проверяет документацию; скачивание файла ограничено по времени;
удаление дублей после возврата прежних закупок; сообщение о неполных площадках."""
import os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
os.environ['RADAR_BASE'] = tempfile.mkdtemp()
from radar import klod, tgbot
import radar_bot as B


class R:
    def __init__(self, text='', status=200, chunks=None, delay=0):
        self.text, self.status_code, self.headers = text, status, {}
        self.chunks, self.delay, self.closed = list(chunks or []), delay, False
        self.raw = self

    def raise_for_status(self): pass

    def read(self, n, decode_content=True):
        time.sleep(self.delay)
        return self.chunks.pop(0) if self.chunks else b''

    def close(self): self.closed = True


class Sess:
    def __init__(self, pages): self.pages, self.n = pages, 0

    def get(self, u, **k):
        self.n += 1
        return self.pages[u]


# 1) Клод: срок истёк — глубокая проверка не начинается и считается как skipped_budget
s = Sess({'u1': R('<html>Предмет: вакуумный выключатель ВВ/TEL-10, реклоузер</html>')})
k = klod.Klod({'deep': {'enabled': True, 'maxPerRun': 40}}, tempfile.mkdtemp(), s)
k.deadline = time.time() - 1
it = {'t': 'Поставка электрооборудования для подстанций', 'c': 'ПАО Россети Центр', 'u': 'u1'}
assert k.match('a:1', it)[0] is False
assert s.n == 0 and k.stats['deep_checked'] == 0 and k.stats['skipped_budget'] == 1, (s.n, k.stats)
k.deadline = time.time() + 60
assert k.match('a:2', it)[0] is True and s.n == 1, k.stats  # до срока — проверяет как раньше

# 2) скачивание файла: медленная отдача обрывается по FILE_SECONDS, обычная — читается целиком
k.FILE_SECONDS = 0.3
slow = R(chunks=[b'x' * 10] * 100, delay=0.1)
k.s = Sess({'f': slow})
t0 = time.time()
assert k._download('f') is None and time.time() - t0 < 1 and slow.closed
k.s = Sess({'f': R(chunks=[b'ab', b'cd'])})
assert k._download('f') == b'abcd'
k.s = Sess({'f': R(status=404)})
assert k._download('f') is None

# 3) дубли 223-ФЗ удаляются и среди возвращённых прежних закупок; по номеру и по полю eis; пометки не трогаем
fresh = {
    'eis-1': {'id': 'eis-1', 'platform': 'ЕИС', 'number': '32616727702'},      # прежняя закупка неполной ЕИС (kept)
    'fb-1': {'id': 'fb-1', 'platform': 'Фабрикант', 'number': '5610608-1', 'eis': '32616727702'},
    'eis-2': {'id': 'eis-2', 'platform': 'ЕИС', 'number': '0132200001426000084'},
    'rt-2': {'id': 'rt-2', 'platform': 'Росэлторг', 'number': '0132200001426000084'},
    'eis-3': {'id': 'eis-3', 'platform': 'ЕИС', 'number': '31111111111'},       # с пометкой — остаётся
    'tp-3': {'id': 'tp-3', 'platform': 'Tender.Pro', 'number': '31111111111'},
    'tek-4': {'id': 'tek-4', 'platform': 'ТЭК-Торг', 'number': '32222222222', 'agg': True},
    'eis-4': {'id': 'eis-4', 'platform': 'ЕИС', 'number': '32222222222'},
    'eis-5': {'id': 'eis-5', 'platform': 'ЕИС', 'number': '39999999999'},       # без дубля — остаётся
}
assert B.dedupe(fresh, tracked=set(), marked={'eis-3'}) == 3
assert sorted(fresh) == ['eis-3', 'eis-4', 'eis-5', 'fb-1', 'rt-2', 'tp-3'], sorted(fresh)
t = B.to_tender('Фабрикант', {'n': '5610608-1', 'eis': '32616727702', 't': 'x'}, ['k'], 'now')
assert t['number'] == '5610608-1' and t['eis'] == '32616727702' and t['id'] == 'fb-5610608-1', t
assert 'eis' not in B.to_tender('ЕИС', {'n': '1', 't': 'x'}, ['k'], 'now')

# 4) сообщение о сбоях: неполные площадки — отдельной строкой, повторяющиеся с прошлого прогона не пишем
said = []
tgbot.say = lambda m: said.append(m) or True
tgbot.report_failures(['Tender.Pro'], {'Tender.Pro': 'HTTP 503'}, [], partial={'ЕИС': 'ошибок запросов: 4'}, old_partial=[])
assert len(said) == 1 and 'Tender.Pro (HTTP 503)' in said[0] and 'собрано не полностью: ЕИС (ошибок запросов: 4)' in said[0], said
said.clear()
tgbot.report_failures(['Tender.Pro'], {}, ['Tender.Pro'], partial={'ЕИС': 'x'}, old_partial=['ЕИС'])
assert not said, said
print('test_deadline: OK')

# 5) уведомления: чередование failed и partial по одной площадке — одно сообщение за сутки; мягкий лимит — без сообщения
said.clear()
day = 86400
meta = {'failed': [], 'partial': [], 'notified': {}}
runs = [(['ЕИС'], {}), ([], {'ЕИС': 'ошибок запросов: 2'}), (['ЕИС'], {}), ([], {}), ([], {'ЕИС': 'ошибок запросов: 1'}),
        (['ЕИС'], {})]
for i, (fl, pt) in enumerate(runs):
    meta['notified'] = tgbot.report_failures(fl, {'ЕИС': 'HTTP 403'}, meta['failed'], partial=pt, old_partial=meta['partial'],
                                             notified=meta['notified'], now=1000 + i * 7200)
    meta['failed'], meta['partial'] = fl, list(pt)
assert len(said) == 1 and 'ЕИС' in said[0], said
# через сутки — снова можно
meta['notified'] = tgbot.report_failures(['ЕИС'], {}, [], partial={}, old_partial=[], notified=meta['notified'], now=1000 + 2 * day)
assert len(said) == 2, said
said.clear()
tgbot.report_failures([], {}, [], partial={'ТЭК-Торг': 'мягкий лимит площадки'}, old_partial=[], notified={})
assert not said, said

# 6) порядок сроков: неверные — предупреждение и значения по умолчанию
B.POLL_BUDGET, B.DEEP_DEADLINE, B.POST_DEADLINE = 45 * 60, 42 * 60, 43 * 60
assert B.check_deadlines() is False and (B.POLL_BUDGET, B.DEEP_DEADLINE, B.POST_DEADLINE) == B.DEADLINES_DEFAULT
B.POLL_BUDGET, B.DEEP_DEADLINE, B.POST_DEADLINE = 30 * 60, 44 * 60, 49 * 60
assert B.check_deadlines() is False
assert B.check_deadlines() is True

# 7) итоги: после крайнего срока новые страницы не запрашиваются, возвращается собранное
from unittest import mock
from radar import sources as S
calls = []
CARD = ('<div class="search-registry-entry-block"><div class="registry-entry__header-mid__title">Определение поставщика завершено</div>'
        '<div class="registry-entry__header-mid__number"><a href="/epz/order/notice/ea20/view/common-info.html?regNumber=1">№ 1</a></div></div>')


def fake_get(s, url, tries=4, **kw):
    calls.append((url, tries))
    return type('R', (), {'text': CARD})()


with mock.patch.object(S, 'get', fake_get), mock.patch.object(S.time, 'sleep'):
    r = S.result_for(None, {'number': '32616727702', 'url': 'https://x/1'}, deadline=time.time() - 1, tries=2)
    assert len(calls) == 1 and calls[0][1] == 2 and r['stage'].startswith('Определение'), (calls, r)
    calls.clear()
    r = S.result_for(None, {'number': 'ABC', 'url': 'https://x/1'}, deadline=time.time() - 1, tries=2)
    assert not calls and r == {'stage': '', 'protocols': []}
    r = S.result_for(None, {'number': '32616727702', 'url': ''}, deadline=time.time() + 60, tries=2)
    assert len(calls) == 4, calls  # поиск + 3 страницы карточки до срока

# 8) поиск по номеру находит закупку Фабриканта по реестровому номеру (поле eis)
import types
from radar import archive
fake = types.SimpleNamespace(session=lambda: None, eis_any_stage=lambda s, n: [],
                             SOURCES={'ЕИС': None, 'Фабрикант': lambda s, kw, cu, inn: [{'n': '5610608-1', 'eis': '32616727702'}]})
hits = archive.search_number(fake, '32616727702', budget=5)
assert [h[0] for h in hits] == ['Фабрикант'], hits
print('test_deadline (сроки, уведомления, итоги, поиск): OK')
