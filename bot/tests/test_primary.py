"""Один шаблон на закупку: поставка/работы по названию, тип шаблона, порядок, основной шаблон, выгрузки и сайт (JS — тот же порядок)."""
import datetime, json, os, re, shutil, subprocess, sys, unittest

BOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, BOT)
import radar_bot
from radar import daily, kontur_sheet, sheet
from radar.matcher import Matcher, is_supply, is_works, norm_name, order_key, primary, template_label, TEMPLATE_DEFAULTS, UNKNOWN_ORDER

SUPPLY = [
    'Поставка трансформаторов ТМГ-1000/10', 'Приобретение реклоузеров 10 кВ', 'Приобретение реклоузеров', 'Поставка КТП', 'Купля-продажа кабеля',
    'Закупка товара: щиты освещения', 'Изготовление и поставка ячеек КСО', 'Оказание услуг по поставке электрооборудования',
    'Поставка ремонтных комплектов для выключателей', 'Поставка запасных частей для ремонта трансформатора',
    'Поставка оборудования для реконструкции ПС 110 кВ', 'Поставка материалов для выполнения строительно-монтажных работ',
    'Поставка материалов для монтажа и пусконаладки', 'Поставка кабеля и монтажных материалов', 'Поставка комплектов ретрофита ячеек КРУ',
    'Поставка оборудования по объекту «Реконструкция и строительство ВЛ-10 кВ»', 'Приобретение средств защиты для работы на высоте',
    'Закупка трансформаторов по инвестиционному проекту «Реконструкция ПС 110 кВ»', 'Закупка кабельной продукции по объекту «Строительство КЛ 10 кВ»',
    'Оборудование КТП по объекту «Реконструкция ВЛ 10 кВ»', 'Трансформаторы (объект: Строительство ПС Южная)', 
    'МТР на ремонт и эксплуатацию', 'Ретрофит-комплект ВВ/TEL',
    'Ретрофитный комплект выключателя', 'Поставка выключателей и услуги по доставке',
    'Поставка терминалов РЗА, техподдержка и лицензии', 'Трансформатор силовой', 'Реклоузер РВА/TEL-10', 'Выключатель вакуумный для КРУ',
    'Ремонтный комплект выключателя', 'Трансформатор для ремонта ПС', 'Монтажная пена', 'Комплект монтажный для КТП',
    'Установка компрессорная', 'Право заключения договора на поставку трансформаторов', 'Запрос предложений на поставку КТП',
    'Выбор поставщика на поставку кабеля', 'ОКПД2 27.11 Трансформаторы силовые', '',
]
MIXED = [
    'Шкафы РЗА, реконструкция ПС 35 кВ', 'Запасные части для выключателей (капитальный ремонт)', 'Выключатель вакуумный (ретрофит)',
    'Поставка щитов, монтаж, пусконаладка', 'Поставка, установка и настройка терминалов', 'Выполнение работ по изготовлению и поставке щитов',
    'Разработка, изготовление и поставка щитов', 'Замена и поставка вводов', 'Выполнение работ по реконструкции ПС с поставкой оборудования',
    'Лот №3. Реконструкция ПС 35 кВ (поставка оборудования)',
    'Поставка и монтаж ячеек КСО', 'Поставка КТП с монтажом', 'Поставка и монтаж КТП', 'Поставка, монтаж и пусконаладка ячеек КРУ',
    'Поставка оборудования с выполнением шеф-монтажных и пусконаладочных работ', 'Поставка и выполнение работ по установке приборов учета',
    'Выполнение работ по поставке и монтажу КТП', 'Поставка силового трансформатора, включая монтаж', 'Поставка КРУ, в т.ч. ПНР',
    'Поставка щитов и их установка',
]
WORKS = [
    'Замена выключателей на ПС 110 кВ', 'Установка реклоузеров на ВЛ 10 кВ', 'Расчистка просек ВЛ', 'Благоустройство территории ПС',
    'Определение подрядчика на замену ячеек КРУ', 'Испытания и диагностика трансформаторов', 'Поверка счетчиков',
    'Выполнение СМР по реконструкции ПС', 'Капитальный ремонт трансформаторной подстанции', 'Оказание услуг по ремонту выключателей',
    'Ретрофит ячеек КРУ', 'Закупка услуг по ремонту трансформаторных подстанций', 
    'Работы по капитальному ремонту ВЛ-10 кВ', 'СМР на объекте ПС Северная', 'ПИР по титулу КЛ 6 кВ', 'Пусконаладочные работы на ПС',
    'Строительно-монтажные работы', 'Демонтаж трансформатора', 'Ремонт силовых трансформаторов', 'Проектно-изыскательские работы',
    'Разработка проектной и рабочей документации', 'Техническое перевооружение РП-10 кВ', 'Модернизация системы РЗА',
    'Техническое обслуживание кабельных линий', 'Закупка работ по монтажу освещения', 'Отбор подрядчика для выполнения работ по ремонту ПС',
    'Строительство КЛ 10 кВ', 'Право заключения договора на выполнение СМР и ПНР',
    'Запрос предложений на право заключения договора на выполнение работ по замене опор', 
    '(ЗК-№ 125) Открытый конкурс на оказание услуг по обслуживанию ПС', '2027-15 Комплекс работ по строительству ВЛ',
]


WORKS += [
    'Право заключения договора подряда на выполнение СМР', 'Договор подряда на ремонт ВЛ',
    'Заключение договора возмездного оказания услуг по ремонту трансформаторов',
    'Запрос предложений, участниками которого могут быть только субъекты МСП, на ремонт ВЛ',
    'Конкурс среди МСП на реконструкцию ПС', 'Аукцион на понижение на ремонт КЛ', 'Закупка у единственного поставщика на ремонт выключателей',
    'Закупка №5 по ремонту трансформаторов', '[МСП] Ремонт ВЛ', 'МСП. Замена опор', 'СМСП: монтаж КТП', 'ТПиР: Реконструкция ВЛ',
    'ТОиР. Ремонт трансформаторов', 'ПС 110 кВ Южная. Замена выключателей', 'ВЛ 10 кВ. Замена опор', '35 кВ реконструкция ПС',
    '0,4 кВ реконструкция линий', 'Филиал ПАО «Россети»: выполнение СМР', 'Осуществление ремонта ВЛ', 'Проведение ремонта',
    'Производство работ по замене опор', 'Аварийно-восстановительный ремонт', 'Сервисное обслуживание ДГУ', 'Техобслуживание РЗА',
    'ТО и ремонт выключателей', 'Высоковольтные испытания', 'Техническое освидетельствование ВЛ', 'Корректировка проектной документации',
    'Обследование зданий ПС', 'Реализация мероприятий по реконструкции ПС',
]


class TestClassifier(unittest.TestCase):
    def check(self, titles, want):
        for t in titles:
            self.assertEqual((is_supply(t), is_works(t)), want, t)

    def test_supply_only(self):
        self.check(SUPPLY, (True, False))

    def test_mixed(self):
        self.check(MIXED, (True, True))

    def test_works(self):
        self.check(WORKS, (False, True))

    def test_review3(self):
        for t in ('Проведение запроса предложений на приобретение трансформаторов', 'Проведение закупки трансформаторов ТМГ',
                  'Осуществление закупки щитов распределительных', 'Установка компенсации реактивной мощности',
                  'Установка постоянного тока ШОТ', 'Разработка и производство шкафов управления'):
            self.assertTrue(is_supply(t), t)
        for t in ('Осуществление ремонта ВЛ', 'Проведение ремонта', 'Проведение испытаний трансформаторов'):
            self.assertTrue(is_works(t), t)
        from radar.matcher import SALE
        self.assertTrue(SALE.search('реализация программного обеспечения'))
        self.assertTrue(SALE.search('реализация проектора б/у'))
        self.assertFalse(SALE.search('реализация мероприятий по реконструкции пс'))

    def test_no_catastrophic_backtracking(self):
        import time
        for t in ('комплексный ' * 40 + 'трансформатор', 'Поставка ' + 'полного ' * 40 + 'х', 'а' * 100000, ('ремонт, ' * 2000)):
            t0 = time.time(); is_supply(t); is_works(t)
            self.assertLess(time.time() - t0, 1.0, t[:40])

    def test_matcher_not_sale(self):  # «реализация мероприятий» — не продажа имущества
        m = Matcher([{'id': 'w', 'name': 'Работы СЗ', 'keywords': ['реконструкция']}])
        self.assertEqual(m.match({'t': 'Реализация мероприятий по реконструкции ПС'}), ['w'])
        self.assertEqual(m.match({'t': 'Реализация имущества после реконструкции'}), [])


# порядок в списке намеренно не совпадает с порядком первенства
TPLS = [{'id': i, 'name': n} for i, n in (
    ('gaz', 'Газпром'), ('dil', 'Дилерство'), ('ee', 'Поставки ЭЭ'), ('all', 'Всё  по заказчику'), ('ural', 'Поставка ЛЭ/Урал'),
    ('ram', 'Рамки'), ('by', 'По действ. рамкам'), ('work', 'Работы СЗ'), ('my', 'Мой шаблон'))]
ORDER = ['by', 'ram', 'ural', 'ee', 'all', 'work', 'dil', 'my', 'gaz']
ALL = [t['id'] for t in TPLS]


class TestOrder(unittest.TestCase):
    def test_names(self):
        self.assertEqual(norm_name(' Поставка  ЛЭ/Урал '), 'поставка лэ урал')
        self.assertEqual(norm_name('Поставка ЛЭ / Урал'), 'поставка лэ урал')
        self.assertEqual(norm_name('Всё по заказчику'), 'все по заказчику')

    def test_primary(self):
        self.assertEqual(primary(ALL + ['gone'], TPLS), (ORDER[0], ORDER[1:]))
        self.assertEqual(primary(['dil', 'gaz'], TPLS), ('dil', ['gaz']))
        self.assertEqual(primary(['gone'], TPLS), (None, []))
        self.assertEqual(primary(None, TPLS), (None, []))

    def test_off_and_override(self):
        t = [{'id': 'a', 'name': 'Рамки', 'on': False}, {'id': 'b', 'name': 'Дилерство'}, {'id': 'c', 'name': 'Своё', 'order': 0}]
        self.assertEqual(primary(['a', 'b', 'c'], t), ('c', ['b']))
        self.assertEqual(order_key({'name': 'Рамки', 'order': 20}, 3), (20, 3))
        self.assertEqual(order_key({'name': 'Своё'}, 1), (UNKNOWN_ORDER, 1))
        self.assertLess(TEMPLATE_DEFAULTS['дилерство'][0], UNKNOWN_ORDER)
        self.assertLess(UNKNOWN_ORDER, TEMPLATE_DEFAULTS['газпром'][0])

    def test_test_group_ignored(self):
        t = [{'id': 'a', 'name': 'Рамки', 'group': 'test'}, {'id': 'b', 'name': 'Дилерство'}]
        self.assertEqual(primary(['a', 'b'], t), ('b', []))
        self.assertEqual(primary(['a'], t), (None, []))

    def test_unknown_keep_list_order(self):
        self.assertEqual(primary(['y', 'x'], [{'id': 'x', 'name': 'Икс'}, {'id': 'y', 'name': 'Игрек'}]), ('x', ['y']))

    def test_label(self):
        self.assertEqual(template_label(['dil', 'ee', 'ram'], TPLS), 'Рамки (также: Поставки ЭЭ, Дилерство)')
        self.assertEqual(template_label(['dil'], TPLS), 'Дилерство')
        self.assertEqual(template_label([], TPLS), '')


def it(title, **kw):
    return {'t': title, 'c': 'АО Тест', **kw}


class TestKinds(unittest.TestCase):
    def setUp(self):
        kw = {'keywords': ['трансформатор']}
        self.m = Matcher([{'id': i, 'name': n, **kw} for i, n in (('dil', 'Дилерство'), ('work', 'Работы СЗ'), ('ram', 'Рамки'),
                                                                  ('by', 'По действ. рамкам'), ('any', 'Свой'))])

    def ids(self, title, **kw):
        return set(self.m.match(it(title, **kw)))

    def test_supply_works(self):
        self.assertEqual(self.ids('Поставка трансформаторов'), {'dil', 'any'})
        self.assertEqual(self.ids('Трансформатор силовой'), {'dil', 'any'})
        self.assertEqual(self.ids('Ремонт трансформатора'), {'work', 'any'})
        self.assertEqual(self.ids('Поставка и монтаж трансформатора'), {'dil', 'work', 'any'})

    def test_frames(self):
        byf = self.ids('Поставка трансформаторов по рамочному договору')  # помечена и как рамочная — первенство у «По действ. рамкам»
        self.assertEqual(byf, {'dil', 'by', 'ram', 'any'})
        self.assertEqual(primary(byf, list(self.m.T.values()))[0], 'by')
        self.assertEqual(self.ids('Заключение рамочного договора на поставку трансформаторов'), {'dil', 'ram', 'any'})
        self.assertEqual(self.ids('Предварительный отбор поставщиков трансформаторов'), {'dil', 'ram', 'any'})
        self.assertEqual(self.ids('Поставка трансформаторов', form='Рамочный договор'), {'dil', 'ram', 'any'})
        self.assertEqual(self.ids('Поставка трансформаторов', prequal='by', frame=False), {'dil', 'by', 'any'})

    def test_kind_field_overrides(self):
        m = Matcher([{'id': 'a', 'name': 'Дилерство', 'kind': 'any', 'keywords': ['трансформатор']},
                     {'id': 'b', 'name': 'Свой', 'kind': 'works', 'keywords': ['трансформатор']}])
        self.assertEqual(m.match(it('Ремонт трансформатора')), ['a', 'b'])
        self.assertEqual(m.match(it('Поставка трансформатора')), ['a'])

    def test_eis_record_gets_marks_by_number(self):
        raw = it('Поставка трансформаторов', n='32600000001')
        mr = radar_bot.match_record
        self.assertEqual(mr('РАД', raw, {}, {'32600000001': 'by'}, set(), {}), raw)
        self.assertEqual(mr('ЕИС', raw, {}, {'32600000001': 'by'}, set(), {})['prequal'], 'by')
        self.assertTrue(mr('ЕИС', raw, {}, {}, {'32600000001'}, {})['frame'])
        old = {radar_bot.make_id('ЕИС', '32600000001'): {'prequal': 'by', 'frame': True}}
        self.assertEqual({k: mr('ЕИС', raw, {}, {}, set(), old)[k] for k in ('prequal', 'frame')}, {'prequal': 'by', 'frame': True})
        answered = mr('ЕИС', raw, {'32600000001': ('РАД', 'https://x')}, {}, set(), old)
        self.assertEqual((answered['prequal'], answered['frame']), ('', False))


class TestCarryMarked(unittest.TestCase):
    def test_marked_kept_while_current(self):
        def t(i, deadline):
            return {'id': i, 'platform': 'ЕИС', 'title': 'Ремонт трансформатора', 'customer': 'АО Тест', 'deadline': deadline}
        def found(days):
            return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).isoformat()
        old = [t('open', '2099-01-01T00:00:00Z'), {**t('nodl', ''), 'foundAt': found(59)}, {**t('stale', ''), 'foundAt': found(61)},
               t('past', '2020-01-01T00:00:00Z'), t('plain', '2099-01-01T00:00:00Z')]
        fresh = {}  # площадка ответила, но закупки больше не проходят в шаблоны
        radar_bot.carry_over(old, fresh, ok=['ЕИС'], partial=[], marked={'open', 'nodl', 'stale', 'past'})
        self.assertEqual(sorted(fresh), ['nodl', 'open'])


class TestExports(unittest.TestCase):
    def test_daily_one_sheet_per_tender(self):
        tenders = [{'id': '1', 'templateIds': ['dil', 'ee']}, {'id': '2', 'templateIds': ['gaz', 'dil']},
                   {'id': '3', 'templateIds': ['gone']}]
        g = daily.group(tenders, TPLS)
        self.assertEqual([(n, [t['id'] for t in ts]) for n, ts in g],
                         [('Поставки ЭЭ', ['1']), ('Дилерство', ['2']), (daily.NO_TEMPLATE, ['3'])])

    def test_sheet_columns(self):
        data = {'templates': TPLS, 'tenders': [{'id': '1', 'number': 'N1', 'templateIds': ['dil', 'ee'], 'foundAt': '2026-12-30T10:00:00Z'}]}
        want = 'Поставки ЭЭ (также: Дилерство)'
        self.assertEqual(sheet.rows(data)[0]['templates'], want)
        now = kontur_sheet._dt('2026-12-30T12:00:00Z')
        self.assertEqual(kontur_sheet.radar_items(data, now)[0]['template'], want)


class TestSite(unittest.TestCase):
    def page(self):
        with open(os.path.join(BOT, '..', 'index.html'), encoding='utf-8') as f:
            return f.read()

    @unittest.skipUnless(shutil.which('node'), 'нет node — порядок на сайте не проверяется')
    def test_js_mirrors_robot(self):
        html = self.page()
        js = html[html.index('/*tpl-order*/'):html.index('/*tpl-order-end*/')]
        tpls = TPLS + [{'id': 'tst', 'name': 'Рамки', 'group': 'test'}, {'id': 'off', 'name': 'Рамки', 'on': False}, {'id': 'o', 'name': 'Своё', 'order': 2.5},
                       {'id': 'kid', 'name': 'Наследник', 'inheritFrom': 'o'}]
        ids = [t['id'] for t in tpls] + ['gone']
        js += (f'const T={json.dumps(tpls)},x={{templateIds:{json.dumps(ids)}}};'
               'console.log(JSON.stringify([tplHits(x,T).map(t=>t.id),TPL_DEF,UNKNOWN_ORDER]))')
        hits, table, unknown = json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout)
        first, rest = primary(ids, tpls)
        self.assertEqual(hits, [first] + rest)
        self.assertEqual({k: (o, None if v == 'any' else v) for k, (o, v) in table.items()}, TEMPLATE_DEFAULTS)
        self.assertEqual(unknown, UNKNOWN_ORDER)

    @unittest.skipUnless(shutil.which('node'), 'нет node — боковая панель не проверяется')
    def test_idle_templates_keep_tenders(self):
        html = self.page()
        js = html[html.index('/*tpl-order*/'):html.index('/*tpl-order-end*/')]
        tpls = [{'id': 'dil', 'name': 'Дилерство'}, {'id': 'ee', 'name': 'Поставки ЭЭ'}, {'id': 'off', 'name': 'Рамки', 'on': False},
                {'id': 'tst', 'name': 'Свой', 'group': 'test'}]
        js += f'console.log(JSON.stringify(tplListed({{templateIds:["dil","ee","off","tst"]}},{json.dumps(tpls)})))'
        got = json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(got, ['ee', 'off', 'tst'])

    @unittest.skipUnless(shutil.which('node'), 'нет node — поля редактора не проверяются')
    def test_editor_fields(self):
        html = self.page()
        js = html[html.index('/*tpl-order*/'):html.index('/*tpl-order-end*/')]
        js += """
const save=(old,ord,kind,name)=>{const t={...old,name:name||old.name},i=tplShown(old,t.name);tplFields(t,ord??i[0],kind??i[1],i);return t};
console.log(JSON.stringify([tplShown({},"Дилерство"),tplShown({},"Свой"),save({name:"Дилерство"}),save({name:"Дилерство"},null,"any"),
 save({name:"Дилерство",kind:"any"}),save({name:"Дилерство",kind:"any"},null,"supply"),save({name:"Свой"},"7",null,"Дилерство"),
 save({name:"Свой"},"3"),save({name:"Рамки",order:5},"")]))"""
        got = json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(got, [['7', 'supply'], ['', 'any'], {'name': 'Дилерство'}, {'name': 'Дилерство', 'kind': 'any'},
                               {'name': 'Дилерство', 'kind': 'any'}, {'name': 'Дилерство'}, {'name': 'Дилерство'},
                               {'name': 'Свой', 'order': 3}, {'name': 'Рамки'}])
        self.assertFalse('tpls=sortTpls(' in html)  # сохранённый список шаблонов не переставляется

    @unittest.skipUnless(shutil.which('node'), 'нет node — синтаксис страницы не проверяется')
    def test_js_syntax(self):
        html = self.page()
        for src in re.findall(r'<script>(.*?)</script>', html, re.S):
            p = subprocess.run(['node', '--check', '-'], input=src, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr[:2000])


if __name__ == '__main__':
    unittest.main()
