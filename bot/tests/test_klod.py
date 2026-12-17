import os, sys, time, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from radar import klod

POS = [
 'Поставка вакуумных выключателей ВВ/TEL-10-20/1000', 'Поставка выключателей BB/TEL-10 с электромагнитной защелкой',
 'Закупка реклоузеров 10 кВ', 'Поставка пунктов секционирования столбовых', 'Ретрофит ячеек КРУ-6 кВ ПС Северная',
 'Выкатные элементы для КРУ К-59', 'Поставка трансформаторов ТМГ-1000/10', 'Трансформатор силовой масляный 110 кВ ТДН-16000',
 'Сухой трансформатор ТСЗ-630 6/0,4 кВ', 'Терминалы РЗА Сириус-2-МЛ', 'Поставка БМРЗ-100', 'Блоки БЭМП для ячеек',
 'Модернизация подстанции 110 кВ Западная (замена выключателей)', 'Микропроцессорные терминалы защиты 35 кВ',
 'Поставка ВВ/ТЭЛ-10 в комплекте', 'Трансформаторы тока ТОЛ-10-I', 'Трансформатор напряжения НАМИ-10', 'Измерительные трансформаторы тока 110 кВ']
NEG = [
 'Поставка однофазных трансформаторов 10 кВ', 'Трансформатор сварочный для цеха', 'Нагревательный трансформатор печи',
 'Трансформаторы тока 0,66 кВ', 'Трансформатор тока Т-0,66', 'Силовой трансформатор 0,4 кВ', 'Поставка канцелярских товаров', 'Образовательный центр Сириус: питание',
 'Реконструкция здания административного корпуса', 'Продажа трансформаторов неликвид', 'Услуги охраны',
 'Поставка кабеля АВБбШв 4х16']
bad = 0
for t in POS:
    h = klod.title_hits(t)
    if not h or klod.excluded(t): print('MISS +', t, h); bad += 1
for t in NEG:
    h = klod.title_hits(t)
    if h and not klod.excluded(t) and not klod.SALE.search(t): print('FALSE +', t, h); bad += 1

class R:  # минимальная заглушка HTTP
    def __init__(s, text='', status=200): s.text, s.status_code, s.headers = text, status, {}
    def raise_for_status(s): pass
class S:
    def __init__(s, pages): s.pages, s.n = pages, 0
    def get(s, u, **k): s.n += 1; return R(s.pages[u])
d = tempfile.mkdtemp()
tpl = {'exclude': ['однофазн'], 'deep': {'enabled': True, 'maxPerRun': 2}}
s = S({'u1': '<html>Предмет: вакуумный выключатель ВВ/TEL-10, реклоузер</html>', 'u2': '<html>Канцелярия</html>', 'u3': '<html>x</html>'})
k = klod.Klod(tpl, d, s)
it = lambda t, u: {'t': t, 'c': 'ПАО Россети Центр', 'u': u}
assert k.match('a:1', it('Поставка электрооборудования для подстанций', 'u1'))[0] is True
assert k.match('a:2', it('Поставка комплектующих', 'u2'))[0] is False
assert k.match('a:3', it('Поставка оборудования', 'u3'))[0] is False   # бюджет 2 исчерпан
assert k.stats['deep_checked'] == 2 and k.stats['skipped_budget'] == 1, k.stats
n = s.n
assert k.match('a:1', it('Поставка электрооборудования для подстанций', 'u1'))[0] is True and s.n == n  # из кэша
assert k.match('a:9', it('Поставка однофазных трансформаторов', 'u1'))[0] is False
assert k.match('a:8', it('Поставка канцтоваров', 'u1'))[0] is False and s.n == n   # не кандидат: без загрузок
k.save(); assert os.path.exists(os.path.join(d, 'deep-cache.json'))
assert klod.weak_transformer('Поставка трансформаторов тока') and not klod.weak_transformer('Трансформаторы тока 0,66 кВ')
print('FAILED' if bad else 'OK', bad)

# ОКПД2, приоритетные заказчики, баллы
tpl2 = {'okpd': ['27.11.4', '27.12'], 'deep': {'enabled': True, 'maxPerRun': 5}}
k2 = klod.Klod(tpl2, tempfile.mkdtemp(), S({'p1': '<html>Код ОКПД2: 27.12.40.000, 26.20.1</html>', 'p2': '<html>Мебель</html>'}))
ok, why, sc = k2.match('b:1', {'t': 'Услуга', 'c': 'x', 'okpd': [{'code': '27.12.40.110'}]})
assert ok and 'ОКПД2' in why and sc == 2, (ok, why, sc)
ok, why, sc = k2.match('b:2', {'t': 'Вакуумные выключатели ВВ/TEL', 'c': 'x'})
assert ok and sc >= 4
ok, why, sc = k2.match('b:3', {'t': 'Поставка оборудования', 'c': 'ПАО Газпром', 'u': 'p1'})
assert ok and 'ОКПД2 27.12.40' in why and sc == 3, (ok, why, sc)
k2.prio_names = ['ТЕСТОВЫЙ ЗАКАЗЧИК']
ok, why, sc = k2.match('b:4', {'t': 'Поставка продукции', 'c': 'ООО Тестовый заказчик', 'u': 'p1'})
assert ok and sc == 4, (ok, why, sc)  # приоритетный заказчик: общее название проверяется, +1 балл
print('OKPD/priority OK')

# только проектирование (ПИР, РД) — не подходит; ПИР вместе с СМР или поставкой — подходит
ok, why, sc = k2.match('c:1', {'t': 'ПИР. Реконструкция ПС 110 кВ Южная с заменой силовых трансформаторов 110 кВ', 'c': 'x'})
assert not ok, why
ok, why, sc = k2.match('c:2', {'t': 'ПИР, СМР, поставка МТР: реконструкция ПС 110 кВ, замена трансформатора ТДН-16000/110', 'c': 'x'})
assert ok, why
print('design OK')
