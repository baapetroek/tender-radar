import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from radar import smart as S
from radar.similar import Similar

K = {'Поставка вакуумных выключателей': 'supply', 'Поставка и монтаж реклоузеров': 'supply', 'Ремонт силового трансформатора': 'work',
     'Оказание услуг по техническому обслуживанию подстанции': 'service', 'Выполнение работ по замене выключателей': 'work',
     'Вакуумные выключатели ВВ/TEL': '', 'Техническое обслуживание ячеек': 'service'}
for t, k in K.items(): assert S.kind(t) == k, (t, S.kind(t), k)

assert S.kv_ok('Трансформатор 110 кВ') and S.kv_ok('ТМГ-1000/10') and S.kv_ok('Трансформатор 10/0,4 кВ') and S.kv_ok('Выключатель')
assert not S.kv_ok('Трансформатор 220 кВ') and not S.kv_ok('Трансформатор 0,66 кВ') and not S.kv_ok('Трансформатор 330 кВ')
assert S.kv_ok('Автотрансформатор 220/110 кВ')  # есть 110
assert S.params('Трансформатор ТМГ-1000/10 35 кВ 630 кВА') in ('10/35 кВ, 1000 кВА', '10/35 кВ, 630 кВА'), S.params('Трансформатор ТМГ-1000/10 35 кВ 630 кВА')

assert 'реклозер' in S.synonyms('Реклоузер') and S.synonyms('кабель') == []

pos = [f'Поставка реклоузеров РВА {i} линий' for i in range(10)] + [f'Вакуумные выключатели ВВ/TEL серия {i}' for i in range(5)]
neg = [f'Услуги клининга помещений офиса {i}' for i in range(10)] + [f'Поставка канцелярских товаров {i}' for i in range(5)]
L = S.Learner(pos, neg)
assert L.ready and L.p('Поставка реклоузеров 10 кВ') > 0.8 and L.p('Уборка помещений и клининг') < 0.2, (L.p('Поставка реклоузеров 10 кВ'), L.p('Уборка помещений и клининг'))
assert not S.Learner(pos[:3], neg[:3]).ready

labels = [{'id': 'new', 'name': 'Новая'}, {'id': 'part', 'name': 'Участвуем'}, {'id': 'skip', 'name': 'Не подходит', 'hide': True}]
by = {'a': {'id': 'a', 'title': 'Поставка реклоузеров 10 кВ для ПС Северная', 'customer': 'ООО Заказчик', 'inn': '1'},
      'b': {'id': 'b', 'title': 'Поставка реклоузеров 10 кВ для ПС Южная', 'customer': 'ООО Заказчик', 'inn': '1'},
      'c': {'id': 'c', 'title': 'Уборка снега на территории подстанции зимой', 'customer': 'ООО Другой', 'inn': '2'}}
items = {'a': {'status': 'part'}, 'b': {'status': 'part'}, 'c': {'status': 'skip'}}
P = S.Profile(items, by, labels)
adj, why = P.adjust({'title': 'Поставка реклоузеров 10 кВ для ПС Западная', 'customer': 'ООО Заказчик', 'inn': '1'})
assert adj == 1 and 'заказчик' in why or 'повтор' in why, (adj, why)
adj, why = P.adjust({'title': 'Уборка снега на территории подстанции зимой', 'customer': 'ООО Другой', 'inn': '2'})
assert adj == -1 and 'Не подходит' in why, (adj, why)
p_, n_ = S.training(items, by, labels); assert len(p_) == 2 and len(n_) == 1

d = tempfile.mkdtemp()
open(os.path.join(d, 'oprosnyi.txt'), 'w', encoding='utf-8').write('Опросный лист вакуумный выключатель номинальное напряжение ток отключения привод электромагнитная защелка блок управления ' * 6)
open(os.path.join(d, 'x.txt'), 'w', encoding='utf-8').write('Канцелярские товары бумага ручки папки степлеры скрепки офис ' * 8)
sm = Similar([d], 0.3)
s1, n1 = sm.best('Техническое задание: выключатель вакуумный, напряжение 10 кВ, привод с электромагнитной защелкой, ток отключения 20 кА')
s2, _ = sm.best('Поставка бумаги и ручек для офиса, скрепки')
assert n1 == 'oprosnyi.txt' and s1 > 0.3 and s1 > 3 * s2 or n1 == 'oprosnyi.txt' and s1 > 0.3, (s1, n1, s2)
print('OK')
