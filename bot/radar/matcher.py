"""Сопоставление закупок с шаблонами (ключевые слова, заказчики, исключения, цена, регион)."""
import logging, re
from . import geo, kwquery, smart
from .textmatch import phrase_in, tokens, stem as _tstem, tok_match

LEGAL = r'\b(ПАО|АО|ООО|ОАО|ЗАО|ФАУ|МП|ГУП|СПБ|ГБУ|УК)\b'
SZ = ['санкт-петербург', 'ленинград', 'карел', 'коми', 'архангельск', 'ненец', 'вологод', 'калининград', 'мурман', 'новгород', 'псков']
SZ_CODES = {'78', '47', '10', '11', '29', '83', '35', '39', '51', '53', '60'}  # коды субъектов Северо-Запада
# названия, содержащие «новгород» или «ненец», но это не Северо-Запад
NOT_SZ = re.compile(r'нижн\w* новгород\w*|нижегород\w*|ямало[-– ]ненец\w*')
B = '[^а-яёa-z0-9]'
# Короткие/общие ключевые слова: сами по себе не дают совпадения (Контур отсекал их отраслевым фильтром)
GENERIC = {'блок', 'элемент', 'ток', 'тп', 'рп', 'тм', 'тс', 'мин', 'автомат', 'провод', 'сухой', 'автоматики', 'терминал',
           'модернизация', 'реконструкция', 'счетчик', 'инновационный', 'выкаткой', 'подстанция', 'ру 0', 'ру0', 'ру 4', 'ру 6',
           'ру6', 'ру 10', 'ру10', 'ру 35', 'ру35', 'ру нн', 'ртп', 'брп', 'столбов', 'масляно', 'блочн', 'строительство', 'монтаж',
           'проект', 'проектирование', 'поставка', 'приобретение', 'закупка'}
# Приближение «электротехнических» отраслей Контура
EE = ['трансформ', 'выключ', 'разъедин', 'реклоуз', 'кабел', 'провод', 'ктп', 'подстанц', 'щит', 'шкаф', 'рза', 'реле', 'счетчик',
      'счётчик', 'светильн', 'освещ', 'насос', 'компрессор', 'генератор', 'электр', 'изолятор', 'ячей', 'кру', 'ксо', 'нку', 'автомат',
      'предохранит', 'ограничител', 'опн', 'арматур', 'измерит', 'прибор', 'аккумулят', 'ибп', 'источник', 'двигател', 'муфт',
      'конденсатор', 'реактор', 'лэп']
NOT_EE = ['охран', 'обув', 'одежд', 'сиз', 'индивидуальной защиты', 'питани', 'уборк', 'клининг', 'страхов', 'юридич', 'консульт',
          'обучен', 'медицин', 'автомобил', 'топлив', 'гсм', 'канцеляр', 'мебел']
# Согласованные правила «уточнённых» шаблонов (_ГПТ)
EXTRA_DROP = {
    'zakupki-ee-gpt': ['насос', 'труб', 'датчик', 'привод', 'радио', 'связ', 'телемеханик', 'асу тп', 'преобразовател', 'ибп',
                       'разрядник', 'инструмент', 'средств защиты', 'запчаст', 'запасн', '220 кв', '330 кв', 'акб', 'батаре', 'аккумулят'],
    'dilerstvo-ee-gpt': ['220 кв', '330 кв', 'невостребованн', 'неликвид'],
}
SALE = re.compile(r'^(продажа|реализация(?!\s+(?:мероприяти|проект(?:а|ов)?\b|программ(?:ы)?\b)))|реализует|неликвид', re.I)


# ---------------------------------------------------------------- поставка или работы (по названию)
# Отбор по типу намеренно мягкий: потерять закупку хуже, чем показать не в том шаблоне (пересечения решает порядок).
# Из шаблона поставок убирается только явная работа, из шаблона работ — только явная поставка; спорное проходит в оба.
_AS_SUPPLY = re.compile(r'\b(?:(?:оказани|выполнени)\w*\s+)?(?:услуг\w*|работ\w*)\s+(?:по\s+)?(?:организаци\w+\s+)?(?=поставк)')  # «услуги по поставке»
_DOC = r'(?:договор|контракт|соглашени)\w*'
_MSP = r'(?:с?мсп\b|(?:субъект\w+\s+)?мало\w+(?:\s+и\s+средне\w+)?\s+предпринимательств\w*)'
_PROC = (r'(?:(?:открыт|закрыт|электронн|конкурентн)\w+\s+)*'
         r'(?:запрос\w*\s+(?:\w+\s+)?(?:предложени|котиров|цен|оферт)\w*|конкурс\w*|аукцион\w*|тендер\w*'
         r'|(?:предварительн|квалификационн)\w+\s+отбор\w*)(?:\s+(?:в\s+)?электронн\w+\s+форм\w+)?')
# вступление перед предметом закупки: процедура, участники, метки, объект
_PREAMBLE = [re.compile(x) for x in (
    r'[\s"«»“”„\'()\[\].,:;\-–—]+',
    r'№\s*[\w./\-]+',
    r'(?:зк|зп|ок|оа|аэ)[\s\-]*№\s*[\w./\-]+|(?:зк|зп|ок|оа|аэ)-\d[\w./\-]*',
    r'лот\w*\s*(?:№\s*)?\d+',
    r'окпд\s*-?2?\s*:?\s*\d[\d.]*',
    r'(?:с?мсп|тпир|тоир)\s*[\].:)]',  # «[МСП]», «СМСП:», «ТПиР:», «ТОиР.»
    r'\d+(?:[.,/]\d+)*\s*кв\b',  # напряжение: «35 кВ», «0,4 кВ»
    r'(?:пс|вл|кл|тп|рп|филиал)\b[^:]{0,100}?[.:](?=\s)',  # объект: «ПС 110 кВ Южная.», «Филиал …:»
    r'\d[\d./\-_]*[\d)](?=[\s.:)]+[а-яa-z"«\[])[.)]?',
    r'участник\w*\s+котор\w+[^«»"]{0,120}?' + _MSP + r'\s*,?\s*(?:на|по)\b',
    r'(?:только\s+)?(?:среди|для|у)\s+' + _MSP + r'(?:\s*,?\s*(?:на|по)\b)?',
    r'(?:на\s+)?понижени\w*(?:\s+цены)?(?:\s+(?:на|по)\b)?',
    r'закупк\w*\s+у\s+единственн\w+\s+(?:поставщик|исполнител|подрядчик)\w*(?:\s*\([^)]*\))?(?:\s+(?:на|по)\b)?',
    r'закупк\w*\s*№\s*[\w./\-]+(?:\s+(?:на|по)\b)?',
    # «… на право заключения договора (на)», в том числе после «выбор/отбор …»
    r'(?:(?:' + _PROC + r'|(?:выбор|отбор|определени)\w*)\b[^«»"]{0,120}?)?(?:на\s+)?прав[оа]\s+(?:на\s+)?заключени\w*\s+(?:[\w-]+\s+){0,3}?'
    + _DOC + r'(?:\s+на\b|\s+по\b)?',
    r'(?:на\s+)?заключени\w*\s+(?:[\w-]+\s+){0,3}?' + _DOC + r'(?:\s+на\b|\s+по\b)?',
    r'(?:договор|контракт)\w*(?:\s+(?:на|по)\b|(?=\s+(?:суб)?подряд|\s+возмездн))',
    _PROC + r'(?:\s+(?:на|по)\b(?!\s+понижени))?',
    r'(?:выбор|отбор|определени)\w*\s+(?:поставщик|организаци|исполнител|контрагент|участник)\w*(?:\s+(?:на|для)\b)?',
    r'(?:проведени|осуществлени|организаци)\w*\s+(?=(?:запрос|конкурс|аукцион|закупк|тендер|отбор|торг))',  # «Проведение закупки …»
    r'(?:на|по)\s',
)]
_INSTALL = (r'установк(?:а|и|у|е|ой)\b(?!\s+[\w-]+(?:ая|яя|ые|ие|ую|ой|ых)\b)'
            r'(?!\s+(?:компенсаци|постоянного\s+тока|гарантированн|бесперебойн|плазменн|резки|электролиз))')  # действие, а не оборудование («установка компрессорная», «установка компенсации»)
# предмет начинается как работы или услуги
_WORKS_HEAD = re.compile(
    r'(?:(?:комплекс\w*|полн\w+|капитальн\w+|текущ\w+|аварийн\w+|планов\w+|средн\w+|техническ\w+|инженерн\w+'
    r'|сервисн\w+|высоковольтн\w+)\s+){0,5}'
    r'(?:выполнени\w*|оказани\w*|услуг\w*|работ(?:а|ы|у|ам|ами|ах)?\b|(?:кап)?ремонт(?:а|у|ы)?\b|реконструкци\w*|строительств\w*'
    r'|(?:смр|пир|пнр)\b|(?:де|шеф-?\s?)?монтаж(?:а|у)?\b|замен[аыу]\b|' + _INSTALL +
    r'|(?:тех|технического\s+)?перевооружени\w*|модернизаци\w*|проектировани\w*|разработк\w*|изыскани\w*|испытани[ея]\b|диагностик\w*'
    r'|поверк[аиу]\b|(?:тех(?:нического\s+)?)?обслуживани\w*|расчистк\w*|благоустройств\w*|(?:пуско-?\s?)?наладк\w*'
    r'|(?:суб)?подряд\w*|возмездн\w+\s+оказани\w*|(?:осуществлени|проведени)\w*\s+(?:[\w-]+\s+){0,2}?(?:работ|услуг|ремонт|монтаж|испытани|обследовани|диагностик|реконструкци|строительств|наладк|замен|обслуживани|проверк|измерени)\w*|производств\w+\s+(?:[\w-]+\s+)?(?:работ|ремонт)\w*'
    r'|то\s+и\s+(?:р\b|ремонт)\w*|тоир\b|тпир\b|освидетельствовани\w*|обследовани\w*|корректировк\w+\s+проектн\w+'
    r'|реализаци\w+\s+мероприяти\w*|(?:определени|выбор|отбор)\w*\s+подрядчик\w*'
    r'|(?:(?:строительн|ремонтн|монтажн|наладочн|проектн|изыскательск|электромонтажн|пусконаладочн'
    r'|[\w-]+-(?:монтажн|изыскательск|наладочн|восстановительн|сметн|строительн))\w*\s+(?:и\s+[\w-]+\s+)?)работ\w*'
    r'|(?:строительно|проектно|ремонтно|аварийно|пусконаладочн\w+)-\s?\w+|электромонтажн\w+|проектн\w+\s+документаци\w*'
    r'|(?:закупк|приобретени)\w*\s+(?:(?:на|по)\s+)?(?:выполнени|оказани|работ|услуг)\w*'
    r'|ретрофит(?:ы)?\b(?!\s*-|\s+(?:комплект|набор)))')
_SUPPLY_HEAD = re.compile(r'(?:поставк|поставить\b|купл|изготовлени|приобретени(?!\w*\s+(?:\w+\s+)?(?:работ|услуг|прав))'
                          r'|закупк(?!\w*\s+(?:(?:на|по)\s+)?(?:выполнени|оказани|работ|услуг)))')
# слова работ где угодно в названии
_WORKS = re.compile(
    r'\b(?:работ(?:а|ы|е|у|ам|ами|ах|ой)?\b|услуг\w*|(?:кап)?ремонт(?:а|у|е|ом|ы|ов)?\b|(?:де|шеф-?)?монтаж(?:а|у|е|ом)?\b'
    r'|(?:пуско-?\s?)?наладк\w*|реконструкци\w*|строительств\w*|проектировани\w*|изыскани\w*|модернизаци\w*|перевооружени\w*'
    r'|ретрофит(?:а|у|ом|ы)?\b(?!\s*-)|(?:тех)?обслуживани\w*|испытани\w*|освидетельствовани\w*|обследовани\w*|диагностик(?:а|и|у|е|ой)\b'
    r'|поверк(?:а|и|у|е|ой)\b|расчистк\w*|благоустройств\w*|разработк\w*|(?:смр|пир|пнр|тоир|тпир)\b|то\s+и\s+(?:р|ремонт)\b'
    r'|замен(?:а|ы|у|е|ой)\b|' + _INSTALL +
    r'|(?:суб)?подряд\w*|возмездн\w+\s+оказани\w*|реализаци\w+\s+мероприяти\w*|корректировк\w+\s+проектн\w+'
    r'|(?:аварийно-\s?восстановительн|строительно-\s?монтажн|электромонтажн)\w*|проектн\w+(?:\s+и\s+\w+)?\s+документаци\w*'
    r'|(?:проектно|ремонтно|пусконаладочно)-\w+)')
# назначение и название объекта — не предмет закупки
_OBJECT = re.compile(r'\(\s*(?:объект|проект|титул)\w*\s*:[^()]*\)'
                     r'|\b(?:объект|проект|титул)\w*\s*:?\s*(?:«(?:[^«»]|«[^«»]*»)*»|"[^"]*"|“[^“”]*”)')
_W_ANY = (r'(?:(?:[\w-]*(?:монтажн|наладочн|строительн|ремонтн)\w+)\s+)?(?:(?:де|шеф-?)?монтаж\w*|(?:пуско-?)?наладк\w*|пнр\b|смр\b'
          r'|ремонт\w*|строительств\w*|работ\w*|установк\w*|эксплуатаци\w*|реконструкци\w*|модернизаци\w*|обслуживани\w*)')
_CHAIN = r'(?:(?:\s*,\s*|\s+и\s+)' + _W_ANY + r')*'
_PURPOSE = re.compile(r'\b(?:для|в\s+целях|под)\s+(?:нужд\w*\s+)?(?:(?:проведени|выполнени|производств|осуществлени|обеспечени)\w*\s+)?'
                      r'(?:(?!(?:и|с|со)\s|поставк)[\w-]+\s+){0,3}?' + _W_ANY + _CHAIN +
                      r'|\bна\s+(?:нужд\w*\s+)?(?:ремонт|реконструкци|эксплуатаци|строительств|монтаж|модернизаци|обслуживани)\w*' + _CHAIN +
                      r'|\bдля\s+нужд\w*')
# работы, добавленные к поставке: «и/с/включая/в т.ч./,» + монтаж, установка, наладка, ремонт, работы…
_MIXED = re.compile(r'(?:\bи\b|\bс\b|\bсо\b|\bвключая\b|\bа\s+также\b|\bв\s+том\s+числе\b|\bв\s+т\.\s?ч\.|[,;.+/])\s*'
                    r'(?:(?:последующ\w+|дальнейш\w+|выполнени\w+|проведени\w+|осуществлени\w+|полн\w+|комплекс\w*|их|его|услуг\w*\s+по|работ\w*\s+по)\s+){0,4}'
                    r'(?:(?:де|шеф-?\s?)?монтаж(?:а|у|е|ом)?\b|(?:пуско-?\s?)?наладк\w*|установк(?:а|и|е|у|ой)\b|ввод\w*\s+в\s+эксплуатацию'
                    r'|(?:смр|пнр)\b|строительств\w*|работ(?:а|ы|у|ой|ами)?\b|ремонт(?:а|у|ом)?\b|(?:тех\w*\s+)?обслуживани\w*|замен(?:а|ы|у|ой)\b'
                    r'|(?:[\w-]*(?:монтажн|наладочн)\w+|строительн\w+)\s+(?:(?:и\s+)?[\w-]+\s+)?работ\w*)')


TITLE_MAX = 2000  # длиннее — обрезаем: названия приходят с площадок, разбор регулярками не должен зависеть от их длины


def _norm_title(title):
    return _AS_SUPPLY.sub('', str(title or '')[:TITLE_MAX].lower().replace('ё', 'е'))


def _head(title):
    """Название без вступления о процедуре — с предмета закупки."""
    s = _norm_title(title)
    cut = True
    while cut:
        cut = False
        for rx in _PREAMBLE:
            m = rx.match(s)
            if m and m.end() and s[m.end():].strip():
                s, cut = s[m.end():], True
                break
    return s


def is_supply(title):
    """Проходит в шаблон поставок всё, кроме явной работы: начинается как работы и нигде нет поставки или изготовления."""
    return not _WORKS_HEAD.match(_head(title)) or bool(re.search(r'поставк|изготовлен|производств[оа]\s+(?!работ)', str(title or '')[:TITLE_MAX].lower()))


def is_works(title):
    """Проходит в шаблон работ всё, где названы работы, кроме явной поставки (начинается с поставки и работы к ней не добавлены)."""
    head = _head(title)
    rest = _PURPOSE.sub(' ', _OBJECT.sub(' ', _norm_title(title)))
    if not (_WORKS_HEAD.match(head) or _WORKS.search(rest)):
        return False
    return not _SUPPLY_HEAD.match(head) or bool(_MIXED.search(rest))


# ---------------------------------------------------------------- порядок и тип шаблонов
# Закупка показывается ровно в одном шаблоне — первом подходящем по порядку. Значения по умолчанию берутся по названию
# (сохранённые шаблоны не меняются); поля шаблона order и kind их перекрывают.
TEMPLATE_DEFAULTS = {  # название после norm_name: (порядок, тип)
    'по действ. рамкам': (1, 'byframe'),
    'рамки': (2, 'frame'),
    'поставка лэ урал': (3, None),
    'поставки лэ урал': (3, None),
    'поставки ээ': (4, 'supply'),
    'все по заказчику': (5, None),
    'работы сз': (6, 'works'),
    'дилерство': (7, 'supply'),
    'газпром': (8, None),
    'гк автодор': (9, None),
    'цод и электрооборудование сз': (10, None),
}
UNKNOWN_ORDER = 7.5  # шаблон не из таблицы и без order: после 1–7, перед «Газпром», «ГК Автодор», «ЦОД…»


def norm_name(name):
    return re.sub(r'[/\s]+', ' ', str(name or '').lower().replace('ё', 'е')).strip()


def order_key(template, index):
    """Ключ сортировки: (порядок, место в списке шаблонов)."""
    v = template.get('order')
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        v = TEMPLATE_DEFAULTS.get(norm_name(template.get('name')), (UNKNOWN_ORDER, None))[0]
    return v, index


def template_kind(template):
    """'supply' | 'works' | 'byframe' | 'frame' | None (без отбора по типу)."""
    v = template.get('kind') or TEMPLATE_DEFAULTS.get(norm_name(template.get('name')), (None, None))[1]
    return v if v in ('supply', 'works', 'byframe', 'frame') else None


def marks(it):
    """(prequal, frame) сырой записи площадки — как их ставит робот; уже заданные в записи не пересчитываются."""
    method = ((it.get('m') or '') + ' ' + (it.get('form') or '')).strip()
    return (it['prequal'] if 'prequal' in it else smart.prequal(it.get('t'), method),
            it['frame'] if 'frame' in it else smart.frame(it.get('t'), method))


def kind_ok(kind, it):
    if kind == 'supply':
        return is_supply(it.get('t'))
    if kind == 'works':
        return is_works(it.get('t'))
    if kind == 'byframe':
        return marks(it)[0] == 'by'
    if kind == 'frame':
        pq, frame = marks(it)
        return bool(frame) or pq == 'pq'
    return True


def ordered(templates):
    """Шаблоны (с учётом inheritFrom) в порядке первенства."""
    T = resolve(templates)
    return [t for _i, t in sorted(enumerate(T.values()), key=lambda p: order_key(p[1], p[0]))]


def primary(template_ids, templates):
    """(основной шаблон или None, [остальные по порядку]). Выключенные, тестовые и неизвестные шаблоны не считаются."""
    ids = set(template_ids or [])
    hit = [t['id'] for t in ordered(templates) if t['id'] in ids and t.get('on') is not False and t.get('group') != 'test']
    return (hit[0], hit[1:]) if hit else (None, [])


def template_label(template_ids, templates):
    """«Основной (также: A, B)»; '' — ни одного действующего шаблона."""
    first, rest = primary(template_ids, templates)
    if first is None:
        return ''
    names = {t.get('id'): t.get('name') or t.get('id') for t in ordered(templates)}
    return names[first] + (f' (также: {", ".join(names[i] for i in rest)})' if rest else '')


def resolve(templates):
    """Шаблоны с inheritFrom получают поля базового; custDropInn убирает заказчиков."""
    T = {t['id']: dict(t) for t in templates}
    for k, t in list(T.items()):
        b = T.get(t.get('inheritFrom'))
        if b and not b.get('inheritFrom'):
            r = {**b, **t}
            drop = t.get('custDropInn') or []
            if drop:
                r['customers'] = [c for c in r.get('customers', []) if c.get('inn') not in drop]
            T[k] = r
    return T


def _toks(name):
    out = []
    for p in re.split(r'",\s*', name):
        s = re.sub(LEGAL, '', p, flags=re.I).replace('"', '').replace('«', '').replace('»', '').strip(' ,')
        s = re.sub(r'\s+', ' ', s).upper()
        if len(s) >= 3:
            out.append(s)
    return out


def _stem(w):
    if ' ' in w or not re.match('^[а-яё]+$', w):
        return w
    return w[:-2] if len(w) > 7 else (w[:-1] if len(w) > 5 else w)


def _hasw(h, w, pre, exact):
    if _hasw0(h, w, pre, exact):
        return True
    if exact or pre or ' ' in w or len(w) < 8 or not re.match('^[а-я]+$', w):
        return False
    s = _tstem(w)  # слово из 8+ букв: допускаем окончание и одну опечатку
    return any(tok_match(s, t) for t in tokens(h))


def _hasw0(h, w, pre, exact):
    if not exact and not pre and len(w) > 4:
        return w in h
    return re.search('(^|' + B + ')' + re.escape(w) + ('' if pre else '($|' + B + ')'), h) is not None


def _sz_part(text):
    """Один регион из перечня площадки — на Северо-Западе."""
    text = NOT_SZ.sub('', text)
    city = geo._find_city(text)
    return geo._find_region(text) in SZ_CODES or bool(city and city[1] in SZ_CODES) or any(x in text for x in SZ)


def in_northwest(it):
    """Закупка на Северо-Западе: хотя бы один из регионов площадки (их может быть несколько через «,» или «;»);
    иначе регион по geo.locate, а если он не определён — по тексту региона площадки."""
    reg = str(it.get('reg') or '').lower()
    if any(_sz_part(p) for p in re.split('[,;]', reg)):
        return True
    g = geo.locate(it)
    if g:
        return g['rg'] in SZ_CODES
    return any(x in NOT_SZ.sub('', reg) for x in SZ)


def _req_rx(w):
    """Слово requireAny: «щит*» — начало слова (щиты, щитов, но не «защита»), «КРУ» — слово целиком (КРУ-10, (КРУ), но не «круглых»)."""
    w = w.lower()
    pre = w.endswith('*')
    return re.compile('(^|' + B + ')' + re.escape(w.rstrip('*')) + ('' if pre else '($|' + B + ')'))


def _keywords(words):
    """[(строка, разбор или None для обычного слова)]."""
    out = []
    for w in words:
        try:
            q = kwquery.parse(w)
        except Exception as e:  # сбой разбора одного слова не должен останавливать прогон: слово ищется буквально
            logging.getLogger('radar').warning('Ключевое слово не разобрано (%s), ищется буквально', type(e).__name__)
            q = None
        out.append((w, q))
    return out


def _generic(q):
    """Все положительные слова выражения общие (или их нет) — само по себе оно слабое, как общее слово."""
    return all(t.text in GENERIC for alts in q.need for t in alts)


def _expand(q):
    """Добавляет к каждому варианту части его синонимы (точные фразы в кавычках не расширяются)."""
    return q._replace(need=[alts + [kwquery.Term(x, False, False) for a in alts if not a.quoted for x in smart.synonyms(a.text)]
                            for alts in q.need])


def _qhit(title, q, exact):
    """Ключевое слово с операторами: все части есть, ни одного запрещённого; из одних минусов — не находит ничего."""
    def has(t):
        return kwquery.phrase_exact(t.text, title) if t.quoted else _hasw(title, t.text, t.pre, exact)
    if not q.need or not all(any(has(t) for t in alts) for alts in q.need):
        return False
    return not any(has(t) if t.quoted else phrase_in(t.text, title) for t in q.ban)


class Matcher:
    def __init__(self, templates):
        self.T = resolve(templates)
        self.rules = []
        for k, t in self.T.items():
            if t.get('on') is False or t.get('group') == 'test' or t.get('engine') == 'klod':
                continue
            cus = t.get('customers', [])
            parsed = _keywords(t.get('keywords', []))
            plain = [w for w, q in parsed if not q]
            kws = [(w.replace('*', '').lower(), '*' in w) for w in plain]
            kws += [(x, False) for w, _p in list(kws) for x in smart.synonyms(w) if (x, False) not in kws]  # синонимы и сокращения
            self.rules.append(dict(
                id=k,
                kw=kws,
                q=[(_expand(q), _generic(q)) for _w, q in parsed if q],
                exact=bool(t.get('exact')),
                ex=[w.lower() for w in t.get('exclude', []) if len(w) > 1],
                req=[_req_rx(w) for w in t.get('requireAny') or [] if w.strip('*')],  # хотя бы одно слово в названии («И» к словам)
                inn={c['inn'] for c in cus if c.get('inn')},
                cn=sorted({x for c in cus for x in _toks(c['name'])}),
                min=t.get('priceMin') or 0,
                reg=bool(t.get('regions')),
                kind=template_kind(t),
                any_ind=bool(t.get('anyIndustry')),
                ee=('postavki-ee' in (k, t.get('inheritFrom'))) or k == 'zakupki-ee-gpt',
                strong=any(w.replace('*', '').lower() in GENERIC for w in plain) or any(q and q.need and _generic(q) for _w, q in parsed),
            ))

    def match(self, it):
        return list(self.match_scored(it))

    def match_scored(self, it):
        """{id шаблона: баллы}. 3 и больше — «Точно» (слово шаблона в названии), 1 — «Возможно» (только заказчик)."""
        title = (it.get('t') or '').lower()
        if SALE.search(title):
            return {}
        cust = (it.get('c') or '').upper().replace('"', '').replace('«', '').replace('»', '')
        out = {}
        northwest = None  # считаем не больше раза на закупку и только если она прошла слова регионального шаблона
        for r in self.rules:
            sc = 0
            if r['inn'] or r['cn']:
                ok = (it.get('inn') and it['inn'] in r['inn']) or any(
                    (re.search('(^|[^А-ЯЁA-Z0-9])' + re.escape(n) + '($|[^А-ЯЁA-Z0-9])', cust) if len(n) <= 5 else n in cust)
                    for n in r['cn'])
                if not ok:
                    continue
                sc = 1
            if r['kw'] or r['q']:
                kws, qs = r['kw'], [q for q, _g in r['q']]
                if r['strong']:  # общие слова отбрасываем, если есть хотя бы одно не общее
                    k2 = [(w, p) for w, p in kws if w not in GENERIC]
                    q2 = [q for q, g in r['q'] if not g]
                    if k2 or q2:
                        kws, qs = k2, q2
                hit = [w for w, p in kws if _hasw(title, w, p, r['exact'])]
                hit += [q for q in qs if _qhit(title, q, r['exact'])]
                if not hit:
                    continue
                sc += 3 + (1 if len(hit) > 1 else 0)
            if r['req'] and not any(rx.search(title) for rx in r['req']):
                continue
            if any(phrase_in(w, title) for w in r['ex']):
                continue
            if r['min'] and it.get('pr') is not None and it['pr'] < r['min']:
                continue
            if r['reg']:
                if northwest is None:
                    northwest = in_northwest(it)
                if not northwest:
                    continue
                if not r['any_ind'] and (not any(x in title for x in EE) or any(x in title for x in NOT_EE)):
                    continue
            if r['ee'] and (not any(s in title for s in EE) or any(s in title for s in NOT_EE)):
                continue
            if not kind_ok(r['kind'], it):
                continue
            if any(w in title for w in EXTRA_DROP.get(r['id'], [])):
                continue
            out[r['id']] = max(sc, 1)
        return out


def derive_queries(templates):
    """Поисковые запросы для площадок из активных шаблонов."""
    T = resolve(templates)
    kw, cu, inn = [], [], []
    seen = set()
    def add(lst, q):
        q = q.strip()
        if q and q.lower() not in seen:
            seen.add(q.lower()); lst.append(q)
    for t in T.values():
        if t.get('on') is False or t.get('group') == 'test':
            continue
        for raw, q in _keywords(list(t.get('keywords', [])) + list(t.get('seedQueries', []))):
            qs = kwquery.positive(q) if q else [raw]
            for w in qs:
                w = w.replace('*', '').strip()
                if w.lower() in GENERIC or len(w) < 3:
                    continue
                add(kw, w)
                if not q or (len(qs) == 1 and len(q.need) == 1 and not q.need[0][0].quoted):  # не для склеек и точных фраз
                    for x in smart.synonyms(w)[:2]:  # синонимы — только первые два, чтобы не раздувать число запросов
                        add(kw, x)
        for c in t.get('customers', []):
            if c.get('inn'):
                add(inn, c['inn'])
            for tk in _toks(c['name']):
                if len(tk) >= 4:
                    add(cu, tk.title() if not tk.isupper() or len(tk) > 6 else tk)
    return kw, cu, inn
