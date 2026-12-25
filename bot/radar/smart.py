"""Дополнительные алгоритмы отбора: тип закупки, параметры (кВ, кВА), синонимы, обучение на пометках, профиль заказчика и повторы."""
import math, re
from collections import Counter
from .textmatch import tokens, stem

# ---------------------------------------------------------------- 1. тип закупки: поставка / работы / услуги
SUPPLY = {'поставка', 'поставки', 'поставку', 'закупка', 'закупки', 'приобретение', 'покупка'}
SERVICE = {'услуги', 'услуг', 'оказание', 'обслуживание', 'обслуживанию', 'техобслуживание', 'аренда', 'аренды', 'сопровождение',
           'проектирование', 'разработка', 'обследование', 'испытание', 'испытания', 'поверка', 'аудит', 'страхование', 'охрана', 'обучение'}
WORK = {'работы', 'работ', 'ремонт', 'ремонта', 'капремонт', 'монтаж', 'демонтаж', 'строительство', 'реконструкция', 'модернизация',
        'пусконаладочные', 'пнр', 'смр', 'прокладка', 'замена', 'выполнение', 'техперевооружение'}


def kind(title):
    """'supply' | 'work' | 'service' | '' — по первым словам названия. «Поставка и монтаж» считается поставкой."""
    t = tokens(title)[:8]
    if any(w in SUPPLY for w in t):
        return 'supply'
    for w in t[:5]:
        if w in SERVICE:
            return 'service'
        if w in WORK:
            return 'work'
    return ''


KIND_RU = {'supply': 'поставка', 'work': 'работы', 'service': 'услуги'}

# ---------------------------------------------------------------- 1а. предварительный (квалификационный) отбор
_PQ = r'(?:предварительн\w*|квалификационн\w*)'
_OTB = (r'отбор\w*\b(?!\s+(?:проб\w*|образц\w*|керн\w*|грунт\w*|вод[аыуе]\b|кадр\w*|персонал\w*|сотрудник\w*|материал\w*|мусор\w*'
        r'|мощност\w*|газ\w*|кандидат\w*|воздух\w*|нефт\w*|тепл\w*|пар(?:а|ы|у|ом)?\b))')
_SUP = r'(?:участник|поставщик|исполнител|подрядчик|контрагент)\w*'
_BY = [re.compile(x) for x in (
    # «по результатам/итогам (проведённого) предварительного (квалификационного) отбора»
    r'(?:результат|итог)\w*\s+(?:\w+\s+){0,3}?' + _PQ + r'\s+(?:' + _PQ + r'\s+)?' + _OTB,
    # «среди/из числа участников, прошедших предварительный отбор»
    r'(?<!не)\s+прошедш\w*\s+(?:\w+\s+){0,3}?' + _PQ + r'\s+(?:' + _PQ + r'\s+)?' + _OTB,
    r'(?<!не)\s+прошедш\w*\s+' + _OTB,
    r'(?:проведенн|состоявш|завершенн)\w*\s+' + _PQ + r'\s+(?:' + _PQ + r'\s+)?' + _OTB,
    # реестр / перечень квалифицированных поставщиков
    r'(?:у|среди|из)\s+' + _SUP + r'\s+(?:из\s+)?(?:реестр|перечн|список)\w*\s+квалифицированн',
    r'(?:среди|у)\s+квалифицированн\w*\s+(?:поставщик|подрядчик|исполнител|участник)',
)]
_PQS = [re.compile(x) for x in (
    _PQ + r'\s+(?:' + _PQ + r'\s+)?' + _OTB,
    r'отбор\w*\s+(?:' + _SUP + r'|контрагент\w*)[^.;]{0,60}(?:включени\w*|вклю[чк]\w*)\s+в\s+(?:реестр|перечен|перечн|список)',
    r'(?:формирован|ведени|пополнен)\w*\s+(?:реестр|перечн|список)\w*\s+(?:квалифицированн|аккредитованн)',
    r'(?:аккредитац|квалификац)\w*\s+' + _SUP + r'[^.;]{0,60}(?:отбор|реестр|перечен|перечн)',
    r'(?:отбор|реестр|перечен|перечн)\w*[^.;]{0,60}(?:аккредитац|квалификац)\w*\s+' + _SUP,
    r'предварительн\w*\s+квалификац',
)]
_PQ_START = re.compile(r'^(?:открыт\w*\s+|электронн\w*\s+)?' + _PQ + r'\s+(?:' + _PQ + r'\s+)?' + _OTB)


def _norm_pq(s):
    return re.sub(r'\s+', ' ', re.sub(r'[^\w\s]', ' ', (s or '').lower().replace('ё', 'е'))).strip()


# рамочный договор: «рамочный (генеральный) договор/соглашение/контракт», «договор рамочного типа», «договор … рамочный характер».
# Между словами — только прилагательные; само по себе «рамочного типа» не признак (бывает у оборудования).
_DOG = r'(?:договор|соглашени|контракт)\w*'
_FRAME = [re.compile(x) for x in (
    r'\bрамочн\w*\s+(?:\w+(?:ый|ий|ой|ого|его|ому|ему|ым|им|ом|ем|ое|ее|ые|ие|ых|их|ыми|ими)\s+){0,2}' + _DOG,
    r'\b' + _DOG + r',?\s+(?:(?:а|ов|носящ\w*|носит|имеющ\w*|имеет|подряда|поставки),?\s+){0,3}рамочн\w*\s+(?:тип|характер)',
    r'\b' + _DOG + r'\s*\(\s*рамочн',                       # «договора (рамочного)»
    r'\bрамочн\w*\s+(?:тип|характер)\w*\s+' + _DOG,           # «рамочного типа договора»
)]


def _norm_fr(s):
    """Как _norm_pq, но знаки препинания остаются: «(рамочный). Договор» и «рамочного, контракт» — не признак."""
    s = re.sub(r'(?<=\w)\((?:а|ов|ы|и|ей)\)', '', (s or '').lower().replace('ё', 'е'))  # «договор(а)» → «договор»
    return re.sub(r'\s+', ' ', s).strip()


def frame(title, method=''):
    """True — закупка на заключение рамочного договора (соглашения): признак в названии или в способе/форме закупки."""
    return any(r.search(hay) for hay in (_norm_fr(title), _norm_fr(method)) for r in _FRAME)


def prequal(title, method=''):
    """'by' — закупка по итогам предварительного (квалификационного) отбора, участвовать могут только прошедшие;
    'pq' — сам предварительный (квалификационный) отбор; '' — обычная закупка.
    Название, начинающееся с «Предварительный отбор…», — всегда 'pq'; иначе признаки «по отбору» проверяются раньше.
    Рамочный договор (см. frame) — настоящая закупка: 'pq' для него не ставится."""
    t = _norm_pq(title)
    m = _norm_pq(method)
    if re.search(r'\bне\s+прошедш', t) or re.search(r'\bне\s+прошедш', m):
        return ''  # про непрошедших — не метка
    is_frame = frame(title, method)
    if _PQ_START.search(t):
        return '' if is_frame else 'pq'
    for hay in (t, m):
        if any(r.search(hay) for r in _BY):
            return 'by'
    if is_frame:
        return ''
    for hay in (t, m):
        if any(r.search(hay) for r in _PQS):
            return 'pq'
    return ''


PREQUAL_RU = {'by': 'по отбору', 'pq': 'предварительный отбор'}

# ---------------------------------------------------------------- 2. параметры: напряжение и мощность
_NUM = r'\d{1,3}(?:[,.]\d{1,2})?'
KV = re.compile(r'(?<![\d,.])(' + _NUM + r'(?:\s*[-–/]\s*' + _NUM + r')*)\s*(?:кв|kv)(?![а-яa-z])', re.I)
MARK = re.compile(r'\bт[а-я]{1,4}[-\s]?(\d{2,5})\s*/\s*(\d{1,3}(?:[,.]\d{1,2})?)(?!\d)', re.I)
KVA = re.compile(r'(?<![\d,.])(\d{2,5})\s*(?:ква|kva|кв\.?а)(?![а-яa-z])', re.I)


def _f(x):
    return float(x.replace(',', '.'))


def kv_values(text):
    t = (text or '').lower().replace('ё', 'е')
    out = []
    for m in KV.finditer(t):
        out += [_f(x) for x in re.findall(_NUM, m.group(1))]
    for m in MARK.finditer(t):
        out.append(_f(m.group(2)))
    return out


def kv_ok(text, lo=6.0, hi=110.0):
    """Если в тексте названо напряжение, то хотя бы одно значение должно лежать в [lo, hi] кВ."""
    v = kv_values(text)
    return not v or any(lo <= x <= hi for x in v)


def params(text):
    t = (text or '').lower().replace('ё', 'е')
    v = sorted({x for x in kv_values(t) if x >= 1})
    a = sorted({int(x) for x in KVA.findall(t)} | {int(m.group(1)) for m in MARK.finditer(t)})
    out = []
    if v:
        out.append('/'.join(str(int(x)) if x == int(x) else str(x) for x in v[-2:]) + ' кВ')
    if a:
        out.append(f'{a[-1]} кВА')
    return ', '.join(out)


# ---------------------------------------------------------------- 3. синонимы и сокращения
SYN_GROUPS = [
    ['вакуумный выключатель', 'вакуумные выключатели', 'выключатель вакуумный', 'вв/tel', 'вв/тэл', 'вв tel'],
    ['реклоузер', 'реклоузеры', 'реклозер', 'реклозеры', 'пункт секционирования', 'секционирующий пункт'],
    ['комплектное распределительное устройство', 'ячейки кру', 'ячейка кру', 'крун', 'ксо'],
    ['терминал рза', 'терминалы рза', 'микропроцессорная защита', 'устройство релейной защиты', 'блок релейной защиты', 'мп рза'],
    ['ктп', 'комплектная трансформаторная подстанция', 'ктпн', 'бктп', 'мктп'],
    ['силовой трансформатор', 'трансформатор силовой', 'силовые трансформаторы', 'трансформаторы силовые'],
    ['выкатной элемент', 'выкатные элементы', 'выкатной блок', 'тележка выкатная'],
    ['ретрофит', 'retrofit', 'модернизация ячеек'],
]
_SYN = {}
for _g in SYN_GROUPS:
    for _w in _g:
        _SYN[_w] = _g


def synonyms(word):
    """Другие названия того же понятия (пусто, если слова нет в словаре)."""
    w = re.sub(r'\s+', ' ', (word or '').replace('*', '').lower().replace('ё', 'е')).strip()
    return [x for x in _SYN.get(w, []) if x != w]


# ---------------------------------------------------------------- 5. обучение на пометках (наивный Байес по словам названия)
def _feat(text):
    return {stem(w) for w in tokens(text) if len(w) >= 4 and re.match('^[а-я]+$', w)}


class Learner:
    MIN = 8  # минимум закупок каждого класса

    def __init__(self, pos_titles, neg_titles):
        self.np, self.nn = len(pos_titles), len(neg_titles)
        self.cp, self.cn = Counter(), Counter()
        for t in pos_titles:
            self.cp.update(_feat(t))
        for t in neg_titles:
            self.cn.update(_feat(t))
        self.vocab = len(set(self.cp) | set(self.cn)) or 1
        self.ready = self.np >= self.MIN and self.nn >= self.MIN

    def p(self, title):
        """Вероятность «нужная» (0..1), None если обучающих данных мало."""
        if not self.ready:
            return None
        f = _feat(title)
        z = math.log((self.np + 1) / (self.nn + 1))
        s = 0.0
        for w in f:
            s += math.log((self.cp[w] + 1) / (self.np + 2)) - math.log((self.cn[w] + 1) / (self.nn + 2))
        z += s / math.sqrt(max(1, len(f)))
        return 1 / (1 + math.exp(-max(-30, min(30, z))))


def training(items, by_id, labels):
    """(нужные названия, ненужные названия) по пометкам: «Не подходит» (скрывающая пометка) — минус, остальные кроме «Новая» — плюс."""
    neg_ids = {l['id'] for l in labels if l.get('hide')}
    pos_ids = {l['id'] for l in labels if l['id'] != 'new' and not l.get('hide')}
    pos, neg = [], []
    for i, v in (items or {}).items():
        t = by_id.get(i)
        st = (v or {}).get('status')
        if not t or not t.get('title'):
            continue
        (pos if st in pos_ids else neg if st in neg_ids else []).append(t['title'])
    return pos, neg


# ---------------------------------------------------------------- 6. профиль заказчика и повторяющиеся закупки
PRIO = ['part', 'apply', 'track', 'watch', 'skip']


def _ckey(t):
    return (t.get('inn') or re.sub(r'[^а-яa-z0-9]+', '', (t.get('customer') or t.get('c') or '').lower()))[:40]


def _series(t):
    ws = [stem(w) for w in tokens(t.get('title') or t.get('t')) if len(w) >= 4 and re.match('^[а-я]+$', w)][:8]
    return _ckey(t) + '|' + ' '.join(ws) if len(ws) >= 3 else ''


class Profile:
    def __init__(self, items, by_id, labels):
        neg_ids = {l['id'] for l in labels if l.get('hide')}
        self.names = {l['id']: l['name'] for l in labels}
        self.pos, self.neg, self.series = Counter(), Counter(), {}
        for i, v in (items or {}).items():
            t, st = by_id.get(i), (v or {}).get('status')
            if not t or not st or st == 'new':
                continue
            (self.neg if st in neg_ids else self.pos)[_ckey(t)] += 1
            k = _series(t)
            if k:
                old = self.series.get(k)
                if old is None or (st in PRIO and (old not in PRIO or PRIO.index(st) < PRIO.index(old))):
                    self.series[k] = st

    def adjust(self, it, neg_ids=('skip',)):
        """-> (поправка к баллам, пояснение). Повтор закупки сильнее профиля заказчика."""
        k = _series(it)
        st = self.series.get(k) if k else None
        if st:
            nm = self.names.get(st, st)
            return (-1 if st in neg_ids else 1), f'повтор: ранее «{nm}»'
        c = _ckey(it)
        if c and self.pos[c] >= 2 and self.pos[c] > self.neg[c]:
            return 1, f'заказчик: у вас {self.pos[c]} нужных закупок'
        return 0, ''
