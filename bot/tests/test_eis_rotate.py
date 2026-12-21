"""ЕИС: перебор запросов по кругу (место остановки — в RADAR_VAR/eis-cursor.json) и пауза при ответе 429."""
import json, os, sys, tempfile, time
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
os.environ['RADAR_VAR'] = tempfile.mkdtemp(prefix='radar-var-')
os.environ['RADAR_BASE'] = tempfile.mkdtemp(prefix='radar-base-')  # прежнее место — тоже временное
import requests
from radar import sources as S

CUR = os.path.join(os.environ['RADAR_VAR'], 'eis-cursor.json')


class R:
    def __init__(self, status): self.status_code, self.text = status, ''


def err(code):
    return requests.HTTPError(f'HTTP {code}', response=R(code))


class FakePage:
    """plan: {запрос: [исход, …]} — исход для очередного обращения: число записей или код ошибки (строкой '429', '403', '500').
    Запросы без плана — 1 запись. После исчерпания списка — последний исход."""
    def __init__(self, plan=None, down_after=None):
        self.plan, self.calls, self.down_after = plan or {}, [], down_after

    def __call__(self, s, q, page, any_stage=False, tries=4):
        self.calls.append(q)
        if self.down_after is not None and len(self.calls) > self.down_after:
            raise err(500)  # сайт «лёг»: все ответы с ошибкой
        seq = self.plan.get(q)
        r = (seq.pop(0) if len(seq) > 1 else seq[0]) if seq else 1
        if isinstance(r, str):
            raise err(int(r))
        return [dict(n=f'{q}-{page}-{i}', t=q) for i in range(r)]


def cursor():
    with open(CUR, encoding='utf-8') as f:
        return json.load(f)


def run(qs, fp, inn=(), up=lambda: False, deadline=None):
    sleeps = []
    with mock.patch.object(S, '_eis_page', fp), mock.patch.object(S.time, 'sleep', sleeps.append), \
            mock.patch.object(S, 'time_up', up), mock.patch.object(S, '_eis_repass', lambda s: None):
        S.begin(deadline)
        try:
            return S.eis(None, list(qs), [], list(inn)), sleeps, None
        except Exception as e:
            return None, sleeps, e


Q = [f'q{i}' for i in range(10)]

# (а) остановка по ошибкам: q4 — сайт лёг (6 ошибок подряд, q4…q9) → следующий прогон начинает с q4
if os.path.exists(CUR):
    os.unlink(CUR)
fp = FakePage(down_after=4)
res, _, e = run(Q, fp)
assert e is None and len(res) == 4, (res, e)
assert fp.calls == Q, fp.calls
assert cursor()['next'] == 4, cursor()
fp = FakePage()
res, _, _ = run(Q, fp)
assert fp.calls[0] == 'q4', fp.calls

# (ж) полный круг при offset>0: все запросы ровно по разу; (б) после полного круга next=0
assert sorted(fp.calls) == sorted(Q) and len(fp.calls) == len(Q), fp.calls
assert fp.calls == Q[4:] + Q[:4], fp.calls
assert cursor()['next'] == 0 and cursor()['at'], cursor()
fp = FakePage()
run(Q, fp)
assert fp.calls == Q, fp.calls

# остановка по лимиту времени: q0…q2 проверены, на q3 время вышло → следующий прогон с q3
n = {'k': 0}
def up():
    n['k'] += 1
    return n['k'] > 7  # 1-я проверка перед запросом + 1 перед страницей = 2 на запрос; 4-й запрос не начат
fp = FakePage()
res, _, _ = run(Q, fp, up=up)
assert fp.calls == ['q0', 'q1', 'q2'], fp.calls
assert cursor()['next'] == 3, cursor()

# (в) список изменился (другой хеш) → с начала
Q2 = Q + ['новое слово']
fp = FakePage()
run(Q2, fp)
assert fp.calls[0] == 'q0' and len(fp.calls) == len(Q2), fp.calls
# ИНН входят в тот же список (после слов)
fp = FakePage(down_after=11)
run(Q, fp, inn=['7704030000'])
assert fp.calls[10] == '7704030000', fp.calls
assert cursor()['next'] == 0, cursor()

# (е) битый файл курсора → с начала, без исключения; чужие значения next — тоже с начала
for bad in ('{не json', '[]', json.dumps({'key': S._eis_key(Q), 'next': 99}), json.dumps({'key': S._eis_key(Q), 'next': 'x'})):
    with open(CUR, 'w', encoding='utf-8') as f:
        f.write(bad)
    fp = FakePage()
    res, _, e = run(Q, fp)
    assert e is None and fp.calls[0] == 'q0' and len(res) == 10, (bad, fp.calls, e)

# прежнее место файла (RADAR_BASE) читается, если в RADAR_VAR его ещё нет
os.unlink(CUR)
with open(os.path.join(os.environ['RADAR_BASE'], 'eis-cursor.json'), 'w', encoding='utf-8') as f:
    json.dump({'key': S._eis_key(Q), 'next': 7}, f)
fp = FakePage()
run(Q, fp)
assert fp.calls[0] == 'q7', fp.calls
os.unlink(os.path.join(os.environ['RADAR_BASE'], 'eis-cursor.json'))

# ошибка записи курсора — только в журнал, прогон не ломается
with mock.patch.object(S.paths, 'path', lambda name: '/nonexistent-dir/x/' + name):
    fp = FakePage()
    res, _, e = run(Q, fp)
    assert e is None and len(res) == 10, e

# (г) 429 → пауза EIS_429_PAUSE и повтор той же страницы; запрос не потерян, пауза между запросами выросла
if os.path.exists(CUR):
    os.unlink(CUR)
fp = FakePage({'q3': ['429', 1]})
res, sleeps, e = run(Q, fp)
assert e is None and len(res) == 10, (res, e)
assert fp.calls == Q[:4] + ['q3'] + Q[4:], fp.calls
assert S.EIS_429_PAUSE in sleeps, sleeps
i = sleeps.index(S.EIS_429_PAUSE)
assert all(x == S.EIS_PAUSE for x in sleeps[:i]) and all(x == min(S.EIS_PAUSE * 2, S.EIS_PAUSE_MAX) for x in sleeps[i + 1:]), sleeps
assert not S.partial(), S.partial()
assert cursor()['next'] == 0
assert S.EIS_PAUSE == 1.2  # глобальная пауза не меняется (бот живёт долго)

# 429 на 2-й странице — повторяется именно она
fp = FakePage({'q1': [50, '429', 2]})
res, sleeps, e = run(Q, fp)
assert fp.calls == ['q0', 'q1', 'q1', 'q1'] + Q[2:] and len(res) == 61, (fp.calls, len(res))

# (д) 429 больше EIS_429_RETRIES раз → дальше обычная ошибка (запрос пропускается, площадка неполная)
fp = FakePage({'q1': ['429'] * 3 + [1], 'q5': ['429']})
res, sleeps, e = run(Q, fp)
assert sleeps.count(S.EIS_429_PAUSE) == S.EIS_429_RETRIES, sleeps
assert fp.calls == ['q0', 'q1', 'q1', 'q1'] + Q[2:], fp.calls
assert len(res) == 8 and S.partial().startswith('ошибок запросов: 2'), (len(res), S.partial())
# и 6 ответов 429 подряд после исчерпания пауз — стоп, как раньше; следующий прогон начнёт с первого из них
fp = FakePage({q: ['429'] for q in Q[2:]})
res, sleeps, e = run(Q, fp)
assert sleeps.count(S.EIS_429_PAUSE) == 2 and len(res) == 2, sleeps
assert fp.calls == ['q0', 'q1', 'q2', 'q2', 'q2', 'q3', 'q4', 'q5', 'q6', 'q7'], fp.calls
assert cursor()['next'] == 2, cursor()
assert '6 ошибок подряд' in S.partial(), S.partial()

# 429, а до конца лимита площадки меньше паузы — не ждём, останавливаемся; место сохраняется
os.unlink(CUR)
fp = FakePage({'q3': ['429']})
res, sleeps, e = run(Q, fp, deadline=time.time() + 30)
assert S.EIS_429_PAUSE not in sleeps and fp.calls == Q[:4] and len(res) == 3, (sleeps, fp.calls)
assert cursor()['next'] == 3 and S.partial(), (cursor(), S.partial())

# быстрый режим (бот): место не читается и не пишется, 429 не пережидается
os.unlink(CUR)
with mock.patch.object(S, 'FAST', True):
    fp = FakePage({'q0': ['429']})
    res, sleeps, e = run(Q, fp)
    assert S.EIS_429_PAUSE not in sleeps and fp.calls == Q and not os.path.exists(CUR), (sleeps, fp.calls)

# пустой список — ничего не делаем
fp = FakePage()
res, _, e = run([], fp)
assert res == [] and e is None and fp.calls == []

# журнал публичный (ветка diag): ни текстов запросов, ни ИНН, ни адресов с ними — только номера «N из M»
import logging, threading
class Cap(logging.Handler):
    def __init__(self): super().__init__(); self.lines = []
    def emit(self, r): self.lines.append(r.getMessage())
cap = Cap()
logging.getLogger('radar').addHandler(cap)
logging.getLogger('radar').setLevel(logging.INFO)
QS = ['секретное слово', 'насос', 'кран', 'ковш']
INN = ['7704030000']
def tmo(q):
    return requests.ConnectTimeout(f"HTTPSConnectionPool(host='zakupki.gov.ru', port=443): Max retries exceeded with url: "
                                   f"/epz/order/extendedsearch/results.html?searchString={q} (timed out) https://zakupki.gov.ru/x?searchString={q}")
class Mixed(FakePage):
    def __call__(self, s, q, page, any_stage=False, tries=4):
        self.calls.append(q)
        if q == 'насос':
            raise tmo(q)
        if q == '7704030000':
            raise requests.HTTPError(f'403 Client Error: Forbidden for url: https://zakupki.gov.ru/x?searchString={q}', response=R(403))
        if q == 'кран' and self.calls.count('кран') == 1:
            raise err(429)
        return [dict(n=q, t=q)]
if os.path.exists(CUR):
    os.unlink(CUR)
res, _, e = run(QS, Mixed(), inn=INN)
text = '\n'.join(cap.lines)
assert e is None and 'ЕИС: начинаю с запроса 1 из 5' in text and 'проверено запросов 5 из 5, следующий прогон начнёт с 1' in text, text
assert 'запрос 2 из 5, стр. 1 не выполнен' in text and 'на запросе 3 из 5' in text and 'запрос 5 из 5, стр. 1 не выполнен: HTTP 403' in text, text
for w in QS + INN + ['searchString', 'zakupki.gov.ru/x']:
    assert w not in text, (w, text)
logging.getLogger('radar').removeHandler(cap)

# поток ЕИС закончил после run_end + grace: collect() его уже отметил «skip», результат не принят — место не меняется
def via_collect(block):
    """collect() с настоящим временем: q3 отвечает через block с; лимит опроса 0.3 с, ожидание после него 0.5 с."""
    with open(CUR, 'w', encoding='utf-8') as f:
        json.dump({'key': S._eis_key(Q), 'next': 0, 'at': 'было'}, f)
    fin = threading.Event()
    def page(s, q, p, any_stage=False, tries=4):
        threading.Event().wait(block if q == 'q3' else 0.01)
        return [dict(n=q, t=q)]
    def src(*a):
        try:
            return S.eis(*a)
        finally:
            fin.set()
    with mock.patch.object(S, '_eis_page', page), mock.patch.object(S.time, 'sleep', lambda x: None), \
            mock.patch.object(S, 'session', lambda: None):
        got = S.collect(['ЕИС'], Q, [], [], run_end=time.time() + 0.3, grace=0.5, sources={'ЕИС': src})
        assert fin.wait(5), 'поток ЕИС не закончил'
    return got['ЕИС'], cursor()
r, c = via_collect(1.2)   # q3 закончился после 0.8 с — поздно
assert r[0] == 'skip' and c == {'key': S._eis_key(Q), 'next': 0, 'at': 'было'}, (r, c)
r, c = via_collect(0.4)   # q3 закончился до 0.8 с: лимит опроса прервал перебор, но результат принят — место q4
assert r[0] == 'ok' and c['next'] == 4 and c['at'] != 'было', (r, c)
print('test_eis_rotate: OK')
