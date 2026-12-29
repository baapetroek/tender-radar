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
SALE = re.compile(r'^(продажа|реализация)|реализует|неликвид', re.I)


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
