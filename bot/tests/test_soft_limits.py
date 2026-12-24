"""Мягкий лимит по площадкам: ТЭК-Торг 26 мин, ЕИС 25, остальные 15; строка RADAR_PLATFORM_SOFT_BY; collect со словарём лимитов;
порядок опроса; расчёт по времени прогона 18.12 — опрос укладывается в лимит опроса (30 мин) и общий срок."""
import heapq, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
os.environ['RADAR_BASE'] = tempfile.mkdtemp()
os.environ.pop('RADAR_PLATFORM_SOFT_BY', None)
from radar import sources as S
import radar_bot as B
S._bundle = True

# 1) лимиты по умолчанию и из переменной окружения
assert B.PLATFORM_SOFT_LIMIT == 15 * 60
assert B.PLATFORM_SOFT_LIMITS == {'ТЭК-Торг': 26 * 60, 'ЕИС': 25 * 60}, B.PLATFORM_SOFT_LIMITS
assert B.parse_soft_limits(' ЕИС = 10 , ТЭК-Торг=25') == {'ТЭК-Торг': 25 * 60, 'ЕИС': 10 * 60}
assert B.parse_soft_limits('мусор, РАД=0, Bidzaar=x, =5') == {'ТЭК-Торг': 26 * 60, 'ЕИС': 25 * 60}
sl = B.soft_limits(['ЕИС', 'ТЭК-Торг', 'РАД'])
assert sl == {'ЕИС': 1500, 'ТЭК-Торг': 1560, 'РАД': 900}, sl
B.PLATFORM_SOFT_LIMITS = B.parse_soft_limits('ТЭК-Торг=45')
assert B.soft_limits(['ТЭК-Торг'])['ТЭК-Торг'] == min(B.POLL_BUDGET, B.RUN_BUDGET)  # не больше лимита опроса
B.PLATFORM_SOFT_LIMITS = B.parse_soft_limits('')

# 2) порядок: пропущенные в прошлый раз, затем площадки с увеличенным лимитом, затем остальные
want = ['ЕИС', 'РАД', 'ТЭК-Торг', 'B2B-Center', 'Фабрикант']
assert B.poll_order(want, []) == ['ЕИС', 'ТЭК-Торг', 'РАД', 'B2B-Center', 'Фабрикант']
assert B.poll_order(want, ['Фабрикант']) == ['Фабрикант', 'ЕИС', 'ТЭК-Торг', 'РАД', 'B2B-Center']
assert B.poll_order(want, ['ТЭК-Торг', 'РАД']) == ['ТЭК-Торг', 'РАД', 'ЕИС', 'B2B-Center', 'Фабрикант']


# 3) collect: у каждой площадки свой мягкий лимит
def slow(s, kw, cu, inn):
    res = []
    for i in range(40):
        if S.time_up():
            break
        time.sleep(0.05)
        res.append({'n': str(i)})
    return res


S_SOFT = S.SOFT_LIMIT
S.SOFT_LIMIT = 0.4  # кого нет в словаре — общий лимит модуля
try:
    got = S.collect(['Короткая', 'Длинная'], ['a'], [], [], soft={'Длинная': 1.2}, workers=2,
                    sources={'Короткая': slow, 'Длинная': slow})
finally:
    S.SOFT_LIMIT = S_SOFT
k, d = got['Короткая'], got['Длинная']
assert k[0] == 'ok' and k[2] == 'мягкий лимит площадки' and 0.3 < k[3] < 0.9, k[2:]
assert d[0] == 'ok' and d[2] == 'мягкий лимит площадки' and 1.1 < d[3] < 1.8 and len(d[1]) > 2 * len(k[1]), d[2:]
got = S.collect(['Одна'], ['a'], [], [], soft=0.3, sources={'Одна': slow})  # число — как раньше
assert got['Одна'][2] == 'мягкий лимит площадки' and got['Одна'][3] < 0.9


# 4) расчёт по прогону 18.12 (секунды из журнала; ТЭК-Торг — полный перебор ~988 с), 3 потока, порядок poll_order
def poll_end(dur, order, workers=3):  # 3 — как в прогоне 18.12
    free = [0.0] * workers
    for n in order:
        t = heapq.heappop(free)
        heapq.heappush(free, t + dur[n])
    return max(free)


run_1812 = {'ЕИС': 154, 'ТЭК-Торг': 988, 'РАД': 99, 'B2B-Center': 92, 'Bidzaar': 16, 'Фабрикант': 182,
            'Росэлторг': 735, 'ЭТП ГПБ': 759}
order = B.poll_order(list(run_1812), [])
lim = B.soft_limits(order)
typical = poll_end({n: min(v, lim[n]) for n, v in run_1812.items()}, order)
assert typical < 20 * 60, typical  # ~18,5 мин: ТЭК-Торг целиком (988 с), остальные в двух других потоках
worst_tek = poll_end({**{n: min(v, lim[n]) for n, v in run_1812.items()}, 'ТЭК-Торг': lim['ТЭК-Торг']}, order)
assert worst_tek <= 26 * 60 + 1 < B.POLL_BUDGET, worst_tek  # ТЭК-Торг до упора: опрос 26 мин < 30
# все до своего лимита: дольше лимита опроса — остановит run_end (30 мин), опоздавшие площадки уйдут в skipped
worst_all = poll_end(lim, order)
assert worst_all > B.POLL_BUDGET
# 5) прогон 23.12 (секунды из журнала) при ЕИС до упора (25 мин) и ЭТП ГПБ медленной (759 с, как 18.12): опрос < 30 мин
run_2312 = {'ЕИС': 1500, 'ТЭК-Торг': 1330, 'РАД': 94, 'B2B-Center': 101, 'Bidzaar': 14, 'Фабрикант': 166,
            'Росэлторг': 713, 'ЭТП ГПБ': 759, 'ЭТП ТМК': 54}
o2 = B.poll_order(list(run_2312), [])
lim2 = B.soft_limits(o2)
t2 = poll_end({n: min(v, lim2[n]) for n, v in run_2312.items()}, o2, B.PARALLEL_SOURCES)
assert t2 < B.POLL_BUDGET - 60, t2
assert poll_end({n: min(v, lim2[n]) for n, v in run_2312.items()}, o2, 3) > B.POLL_BUDGET  # при 3 потоках ГПБ не успевал бы
# 6) прогон 24.12 13:01 с офисного сервера РФ (секунды из журнала; ТЭК-Торг обрезан на 22 мин, полное время неизвестно):
#    лимит ТЭК-Торга 26 мин, прежняя длительность умещается с запасом, опрос < 30
run_2412 = {'ЕИС': 813, 'ТЭК-Торг': 1320, 'РАД': 88, 'B2B-Center': 89, 'Bidzaar': 12, 'Фабрикант': 165,
            'Росэлторг': 623, 'ЭТП ГПБ': 200, 'ЭТП ТМК': 50}
o3 = B.poll_order(list(run_2412), [])
lim3 = B.soft_limits(o3)
assert lim3['ТЭК-Торг'] == 26 * 60 and run_2412['ТЭК-Торг'] < lim3['ТЭК-Торг']  # прежняя обрезка ниже нового лимита
t3 = poll_end({n: min(v, lim3[n]) for n, v in run_2412.items()}, o3, B.PARALLEL_SOURCES)
assert t3 < B.POLL_BUDGET - 60, t3
assert B.POLL_BUDGET < B.DEEP_DEADLINE <= B.POST_DEADLINE < 48 * 60  # опрос 30 < Клод 42 <= итоги 43 < 48 (служба — 50)
print(f'test_soft_limits: OK (опрос 18.12: обычно {typical / 60:.1f} мин, ТЭК-Торг до упора {worst_tek / 60:.1f} мин, '
      f'все до лимита {worst_all / 60:.1f} мин -> обрезается на {B.POLL_BUDGET // 60})')
