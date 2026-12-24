"""Региональные шаблоны: только Северо-Запад (по КПП/ИНН/тексту, а не только по полю reg), флаг anyIndustry."""
import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from radar import geo
from radar.matcher import Matcher, resolve
from radar.textmatch import phrase_in

with open(os.path.join(os.path.dirname(__file__), '..', 'radar', 'builtin', 'sz-cod-ee.json'), encoding='utf-8') as f:
    TPL = json.load(f)
M = Matcher([TPL])


def hit(m=M, **it):
    return 'sz-cod-ee' in m.match(it)


# должны совпадать: ЦОД + электрическая часть или строительство; регион из КПП (ЕИС не заполняет reg)
for t in ['Строительство ЦОД', 'Электроснабжение центра обработки данных', 'Поставка трансформаторов для ЦОД',
          'Монтаж ГРЩ и ВРУ в ЦОД', 'Поставка ИБП для дата-центра', 'Поставка ДГУ для ЦОД', 'Поставка КТП для ЦОД',
          'Проектирование и строительство ЦОД', 'Поставка и сборка КТП для ЦОД']:
    assert hit(t=t, kpp='781001001'), t

# не должны: нет ЦОД, ИТ/связь/услуги, нет электрической части, не Северо-Запад
for t in ['Поставка КТП 10/0,4 кВ', 'Поставка серверного оборудования для ЦОД', 'Услуги ЦОД по размещению оборудования',
          'Монтаж СКС в ЦОД', 'Поставка коммутаторов для дата-центра', 'Лицензии программного обеспечения ЦОД',
          'Уборка помещений ЦОД', 'Уборка территории ЦОД у КТП', 'Поставка канцтоваров для ЦОД', 'Канцелярские товары для ЦОД',
          'Вырубка деревьев у КТП ЦОД', 'Расчистка трассы у КТП ЦОД', 'Страхование КТП ЦОД']:
    assert not hit(t=t, kpp='781001001'), t
assert not hit(t='Электроснабжение ЦОД', kpp='500101001')
assert hit(t='Электроснабжение ЦОД', inn='4703000006')

# requireAny: условие «И» к словам; без поля и с пустым списком — как раньше; «слово*» — начало слова, без звёздочки — слово целиком, без нечёткости
base = {'id': 'x', 'keywords': ['ЦОД']}
for extra in ({}, {'requireAny': []}):
    assert 'x' in Matcher([{**base, **extra}]).match({'t': 'Охрана ЦОД'})
req = Matcher([{**base, 'requireAny': ['ТРАНСФОРМ*']}])
assert 'x' in req.match({'t': 'Трансформаторы для ЦОД'})
assert 'x' not in req.match({'t': 'Охрана ЦОД'})
assert 'x' not in req.match({'t': 'Трансфарматоры для ЦОД'})  # опечатка не прощается
assert 'x' not in req.match({'t': 'Поставка трансформаторов'})  # одного requireAny мало
# поле наследуется через inheritFrom и переопределяется своим
T = resolve([{**base, 'requireAny': ['трансформ']}, {'id': 'child', 'inheritFrom': 'x'},
             {'id': 'own', 'inheritFrom': 'x', 'requireAny': ['кабел']}])
assert T['x']['requireAny'] == T['child']['requireAny'] == ['трансформ'] and T['own']['requireAny'] == ['кабел']
inh = Matcher([{**base, 'requireAny': ['трансформ*']}, {'id': 'child', 'inheritFrom': 'x'}])
assert inh.match({'t': 'Трансформаторы для ЦОД'}) == ['x', 'child'] and inh.match({'t': 'Охрана ЦОД'}) == []

# region-логика на упрощённом шаблоне (без requireAny и слов про ЦОД)
M = Matcher([{'id': 'sz-cod-ee', 'regions': True, 'anyIndustry': True, 'keywords': ['КТП', 'КСО*']}])

# Нижний Новгород — не Северо-Запад, Новгородская область — Северо-Запад
assert not hit(M, t='Поставка КСО', reg='Нижегородская обл., г. Нижний Новгород')
assert not hit(M, t='Поставка КСО', reg='Нижегородская обл.')
assert hit(M, t='Поставка КСО', reg='Новгородская область')

# регион не определён geo.locate — запасной путь по подстрокам reg
assert hit(M, t='Поставка КСО', reg='Новгород')
assert not hit(M, t='Поставка КСО')
assert not hit(M, t='Поставка КСО', reg='78000000000')  # ОКАТО без КПП/ИНН

# без anyIndustry отраслевая проверка остаётся
plain = Matcher([{'id': 'sz-cod-ee', 'regions': True, 'keywords': ['ЦОД']}])
assert not hit(plain, t='Строительство ЦОД', kpp='780101001')
assert hit(plain, t='Электроснабжение ЦОД', kpp='780101001')

# исключения не должны срабатывать на проектирование, сборку и т. п.
for t in ['проектирование', 'сборка', 'поставка КТП по проекту', 'Поставка и сборка КТП', 'Поставка КТП бренда',
          'Поставка КТП для ЦОД', 'Монтаж ГРЩ и ВРУ в ЦОД']:
    assert not [w for w in TPL['exclude'] if phrase_in(w, t.lower())], t

# Ямало-Ненецкий АО — не Ненецкий АО и не Северо-Запад
for s in ['Ямало-Ненецкий АО', 'Ямало-Ненецкий автономный округ', 'в Ямало-Ненецком автономном округе', 'Ямало-Ненецкого АО',
          'Ямало–Ненецкий АО', 'Ямало Ненецкий АО']:
    assert geo.locate({'reg': s})['rg'] == '89', s
    assert not hit(M, t='Поставка КТП', reg=s), s
assert not hit(M, t='Поставка КТП в Ямало-Ненецком автономном округе')
assert geo.locate({'reg': 'Ненецкий АО'})['rg'] == '83'
assert hit(M, t='Поставка КТП', reg='Ненецкий автономный округ')

# несколько регионов: достаточно одного северо-западного
for s in ['Псковская область, Брянская область', 'Мурманская область, Республика Татарстан', 'Санкт-Петербург, Москва',
          'Москва; Санкт-Петербург', 'Ямало-Ненецкий АО, Республика Коми']:
    assert hit(M, t='Поставка КТП', reg=s), s
for s in ['Москва, Тверская область', 'Нижегородская область, Москва']:
    assert not hit(M, t='Поставка КТП', reg=s), s

print('OK')


# 24.12: «Оказание» не должно читаться как «Казань» (geo.py, Татарстан), а услуги по электроснабжению ЦОД — проходить
from radar import geo as _geo
assert _geo._find_region('оказание услуг') is None
assert _geo._find_region('г. Казань') == '16'
_m2 = Matcher([json.load(open(os.path.join(os.path.dirname(__file__), '..', 'radar', 'builtin', 'sz-cod-ee.json'), encoding='utf-8'))])
assert _m2.match({'t': 'Оказание услуг по электроснабжению ЦОД', 'kpp': '781001001'})
assert _m2.match({'t': 'Строительство центра хранения и обработки данных', 'kpp': '781001001'})
assert not _m2.match({'t': 'Поставка круглых труб для ЦОД', 'kpp': '781001001'})
assert not _m2.match({'t': 'Услуги по защите информации в ЦОД', 'kpp': '781001001'})
print('test_matcher_region extra: OK')

# 24.12 (ревизия): границы слов в requireAny и регионах без левой границы
_w = Matcher([{**base, 'requireAny': ['кру', 'щит*', 'электрич*']}])
assert 'x' in _w.match({'t': 'Поставка ячеек (КРУ) для ЦОД'}) and 'x' in _w.match({'t': 'КРУ-10 для ЦОД'})
assert 'x' not in _w.match({'t': 'Поставка круглых труб для ЦОД'})
assert 'x' in _w.match({'t': 'Поставка щитов для ЦОД'}) and 'x' not in _w.match({'t': 'Средства защиты для ЦОД'})
assert 'x' not in _w.match({'t': 'Охрана ЦОД (конкурс в электронной форме)'})
for _t in ('никольск', 'сокольский', 'старооскольский', 'рубашки', 'текстовых', 'атомской'):
    assert geo._find_region(_t) is None and geo._find_city(_t) is None, _t
assert geo._find_region('кольский район') == '51' and geo._find_region('томская область') == '70'
print('test_matcher_region words: OK')
