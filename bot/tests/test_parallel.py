"""Параллельный опрос площадок: у каждой своя сессия, мягкий лимит останавливает медленную, собранное не теряется,
зависшая площадка не держит прогон."""
import os, subprocess, sys, tempfile, threading, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
os.environ['RADAR_BASE'] = tempfile.mkdtemp()
from radar import sources as S
S._bundle = True  # без загрузки сертификатов из сети

seen = {}


def fast(s, kw, cu, inn):
    seen['fast'] = (id(s), threading.current_thread().name)
    time.sleep(0.2)
    return [{'n': 'f' + q} for q in kw]


def slow(s, kw, cu, inn):
    seen['slow'] = (id(s), threading.current_thread().name)
    res = []
    for q in kw * 20:
        if S.time_up():
            break
        time.sleep(0.1)
        res.append({'n': 's' + q})
    return res


def broken(s, kw, cu, inn):
    raise RuntimeError('сбой площадки')


def hung(s, kw, cu, inn):
    time.sleep(30)  # висит в одном запросе, time_up не проверяет
    return [{'n': 'h'}]


src = {'Медленная': slow, 'Быстрая': fast, 'Сломанная': broken, 'Зависшая': hung}
t0 = time.time()
got = S.collect(['Медленная', 'Быстрая', 'Сломанная'], ['a', 'b'], [], [], run_end=time.time() + 60, soft=1, workers=3, sources=src)
took = time.time() - t0
assert list(got) == ['Медленная', 'Быстрая', 'Сломанная'], list(got)  # порядок прежний
st, raw, why, secs, cut = got['Медленная']
assert st == 'ok' and why and not cut and 0 < len(raw) < 40, (st, why, cut, len(raw))  # мягкий лимит: собранное возвращено
assert got['Быстрая'][0] == 'ok' and got['Быстрая'][1] == [{'n': 'fa'}, {'n': 'fb'}] and not got['Быстрая'][2], got['Быстрая']
assert got['Сломанная'][0] == 'err' and 'сбой' in str(got['Сломанная'][1])
assert took < 3, took  # параллельно, и не 4 с полного перебора медленной
assert seen['slow'][0] != seen['fast'][0], 'у каждой площадки своя сессия'
assert seen['slow'][1] != seen['fast'][1], 'площадки в разных потоках'

# лимит опроса истёк — площадки пропускаются («пропущенные в следующий раз идут первыми» — в radar_bot)
got = S.collect(['Быстрая', 'Медленная'], ['a'], [], [], run_end=time.time() - 1, soft=1, sources=src, grace=0.5)
assert [g[0] for g in got.values()] == ['skip', 'skip'], got

# лимит опроса наступает раньше мягкого — площадка останавливается по нему и отмечается (в radar_bot идёт в skipped)
got = S.collect(['Медленная'], ['a'], [], [], run_end=time.time() + 0.5, soft=100, sources=src)
g = got['Медленная']
assert g[0] == 'ok' and g[2] and g[4] is True and g[3] < 1.5, g

# зависшая площадка: collect возвращается к run_end + grace, площадка пропущена, остальные собраны
t0 = time.time()
got = S.collect(['Зависшая', 'Быстрая'], ['a'], [], [], run_end=time.time() + 0.5, soft=100, workers=2, sources=src, grace=0.5)
took = time.time() - t0
assert took < 2, took
assert got['Зависшая'][0] == 'skip' and got['Быстрая'][0] == 'ok', got
# не начатая к сроку площадка тоже пропускается (один поток занят зависшей)
got = S.collect(['Зависшая', 'Быстрая'], ['a'], [], [], run_end=time.time() + 0.3, soft=100, workers=1, sources=src, grace=0.3)
assert got['Зависшая'][0] == 'skip' and got['Быстрая'][0] == 'skip', got

# процесс с зависшим потоком площадки завершается сам (потоки — демоны)
code = ('import os,sys,time,tempfile; sys.path.insert(0, %r); os.environ["RADAR_BASE"]=tempfile.mkdtemp()\n'
        'from radar import sources as S; S._bundle=True\n'
        'def hung(s,k,c,i): time.sleep(60)\n'
        'g=S.collect(["h"],["a"],[],[],run_end=time.time()+0.3,sources={"h":hung},grace=0.2); print(g["h"][0])\n'
        % os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
t0 = time.time()
r = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=20)
assert r.returncode == 0 and r.stdout.strip() == 'skip' and time.time() - t0 < 10, (r.returncode, r.stdout, r.stderr[-500:], time.time() - t0)

# площадка закончила перебор целиком, но позже мягкого лимита, — не неполная
def late_full(s, kw, cu, inn):
    res = []
    for q in kw:
        if S.time_up():
            break
        time.sleep(0.6)
        res.append({'n': q})
    return res


got = S.collect(['Поздняя'], ['a', 'b'], [], [], run_end=time.time() + 60, soft=1, sources={'Поздняя': late_full})
g = got['Поздняя']
assert g[0] == 'ok' and len(g[1]) == 2 and g[2] == '' and g[4] is False and g[3] > 1, g

# вне collect() мягкого лимита нет (поиск по запросу из бота)
S.begin(None)
assert S.time_up() is False
print('test_parallel: OK')
