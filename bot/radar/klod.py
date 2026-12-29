"""Шаблон «Дилерство_Клод»: поиск по названию и (экономно) по содержимому закупки.

Алгоритм (дёшево -> дорого):
 1. Название: регулярные выражения по группам оборудования + исключения. Совпало — закупка принята без загрузок.
 2. Кандидат на глубокую проверку: название не совпало, но оно «общее» (оборудование, комплектующие, ЗИП, подстанция,
    трансформатор без напряжения…) и это не явный нерелевант. Остальные закупки не проверяются вообще.
 3. Глубокая проверка: страница лота (текст) -> при необходимости до 3 файлов ТЗ/спецификаций (docx/pdf/xlsx, до 6 МБ).
    Каждая закупка проверяется один раз (кэш deep-cache.json), за прогон не больше maxPerRun уникальных закупок (по
    умолчанию 100) и не позже крайнего срока Klod.deadline, пауза между запросами.
 4. Очередь (prefetch): сначала ближайший срок подачи (по дням, МСК), затем частичное совпадение по названию, затем
    приоритетный заказчик. Закупки без ссылки лимит не тратят.
 5. Статистика сайтов (в deep-cache.json, ключ __hosts__): сайт, у которого за последние 3 прогона 10+ проверок и ни
    одной находки, пропускается 3 дня («пустой»), потом пробуется снова с чистой историей.
"""
import datetime, io, json, logging, os, re, time, zipfile
from urllib.parse import urljoin, urlparse

from . import smart, anubis, paths

log = logging.getLogger('radar.klod')

_LAT = str.maketrans('ВТЕАКНОРСМХвтеакнорсмх', 'BTEAKHOPCMXbteakhopcmx')


def norm(s):
    return re.sub(r'\s+', ' ', (s or '').replace('ё', 'е').replace('Ё', 'Е').translate(_LAT).lower())


def _n(p):  # шаблон пишем по-русски, приводим так же, как текст
    return re.compile(norm(p))


V = r'(6|10|20|35|110|6[,.]3|10[,.]5)\s*(кв|kv)'
NB = r'(?<![\d,.])'  # число не должно быть хвостом другого (0,66 кВ не равно 6 кВ)
VOLT = re.compile(NB + norm(V) + r'|' + NB + r'6\s*[-–/]\s*110\s*кв|' + NB + r'(6|10|20)\s*/\s*(0[,.]4|6|10)|' + NB + r'110\s*/\s*(35|10|6)')
LOW = re.compile(norm(r'0[,.]\s?(66|4|38|23|22)\s*кв|0[,.]\s?(66|4)\s*kv|(?<!\d)(660|380)\s*в\b'))
# имя группы -> список шаблонов; transformer обрабатывается отдельно (нужно напряжение)
GROUPS = {
    'вакуумный выключатель': [
        r'вакуумн\w*\s+(\w+\s+){0,2}(выключател|коммутатор)', r'выключател\w*\s+(\w+\s+){0,2}вакуумн',
        r'\bвв\s*[/-]?\s*t[еэe]l?\b', r'\bвв\s*[/-]?\s*тэл\b', r'электромагнитн\w*\s+защелк'],
    'реклоузер': [r'реклоуз', r'реклоз', r'пункт\w*\s+секционирован', r'секционирующ\w*\s+пункт'],
    'ретрофит': [r'ретрофит', r'retrofit'],
    'выкатной элемент': [r'выкатн\w*\s+(элемент|блок|тележк|модул)', r'тележк\w*\s+выкатн'],
    'терминал РЗА': [
        r'терминал\w*\s+(\w+\s+){0,2}(защит|рза|релейн)', r'\bрза\b', r'релейн\w*\s+защит', r'микропроцессорн\w*\s+(защит|терминал|устройств)',
        r'сириус[\s-]*(2|3|ми|л|т|вл|ум|\d)', r'терминал\w*[^.]{0,40}сириус', r'бмрз', r'бэмп', r'sepam', r'siprotec', r'micom',
        r'шкаф\w*\s+(\w+\s+){0,2}(рза|релейн)'],
}
GROUPS = {k: [_n(p) for p in v] for k, v in GROUPS.items()}
TRAFO = _n(r'трансформатор\w*')
TRAFO_MARK = _n(r'\b(тмг|тмн|тдн|трдн|трдцн|тсз|тсзн|тмз|тмф|тмфг|тднг|тсгл|тлс|твт|тм|тс)[-\s]?\d')
TRAFO_NOT = _n(r'трансформатор\w*\s+(нулев|заземл)')
MEAS = _n(r'трансформатор\w*\s+(тока|напряжени)|измерительн\w*\s+трансформатор|\b(тол|тпол|тпл|тлк|тшл|тфзм|тв|нтми|нами|знол|знолп|нол|нкф|нало)[-\s]?\d')
MODERN = _n(r'(модернизац|реконструкц|техническ\w*\s+перевооружен|замен|капитальн\w*\s+ремонт|ремонт)\w*[^.]{0,80}'
            r'(подстанц|ячеек|ячейк|\bкру|\bксо|распределительн\w*\s+устройств|\bору\b|\bзру\b|\bрп\b|\bтп\b|ктп|\bпс\b)')
CIVIL = [norm(x) for x in ('строительн', 'здани', 'кровл', 'благоустро', 'фундамент', 'ограждени', 'дорог', 'фасад', 'помещени')]
EXCL = [norm(x) for x in ('однофазн', 'нагревательн', 'сварочн', 'печн', 'для сварки')]
# только проектирование (ПИР, проект, РД) без поставки и монтажа — дилеру не подходит
DESIGN = _n(r'(^|[^а-яa-z])пир([^а-яa-z]|$)|проектн\w*\s+(работ|документ|решени)|проектировани|изыскательск|'
            r'разработк\w*\s+(\w+\s+){0,3}(проект|документац)|(^|[^а-яa-z])(псд|пд|рд|ткд|тчкд)([^а-яa-z]|$)')
BUILD = _n(r'поставк|(^|[^а-яa-z])(мтр|смр|пнр|смнр)|монтаж|строительно|изготовлен')


def design_only(title):
    t = norm(title)
    return bool(DESIGN.search(t)) and not BUILD.search(t)


SALE = re.compile(r'^(продажа|реализация)|реализует|неликвид', re.I)

# «общие» названия, под которыми может прятаться нужное оборудование
GENERIC = _n(r'оборудован|комплектующ|запасн|\bзип\b|материал|мтр|тмц|продукци|товар|аппарат|устройств|изделия|электро|подстанц|'
             r'\bкру|\bксо|ктп|распределительн|коммутацион|трансформатор|энергетическ|\bпс\b|\bру\b|лот\b')
ENERGY_CUST = _n(r'россет|фск|мрск|ЭС\b|энерго|электросет|сетев|сетей|генерац|тэс|тэц|гэс|огк|тгк|газпром|русгидро|роснефтегаз|'
                 r'сетевая компания|электрическ|атомэнерго|ржд')
NOT_EE = [norm(x) for x in ('охран', 'обув', 'одежд', 'сиз', 'питани', 'уборк', 'клининг', 'страхов', 'юридич', 'консул',
                            'обучен', 'медицин', 'автомобил', 'топлив', 'гсм', 'канцеляр', 'мебел', 'продукт', 'услуг по')]


GROUPS_TRAFO_FREE = ()  # группы, на которые низкое напряжение не влияет (все текущие группы остаются)


OKPD_RE = re.compile(r'(?<![\d.])(\d{2}\.\d{1,2}(?:\.\d{1,2}){0,2})(?![\d])')
OKPD_CTX = re.compile(r'окпд\s*2?|okpd\s*2?', re.I)


def okpd_codes(it_okpd=None, text=None):
    """Коды ОКПД2: из поля площадки (любой формат) или из текста рядом со словом «ОКПД2»."""
    out = set()
    if it_okpd:
        out |= set(OKPD_RE.findall(it_okpd if isinstance(it_okpd, str) else json.dumps(it_okpd, ensure_ascii=False)))
    if text:
        for m in OKPD_CTX.finditer(text):
            out |= set(OKPD_RE.findall(text[m.end():m.end() + 160]))
    return out


def okpd_hits(codes, prefixes):
    return sorted(c for c in codes if any(c.startswith(p) for p in prefixes))


def title_hits(text):
    """Группы оборудования, найденные в тексте (без учёта исключений)."""
    t = norm(text)
    hits = [g for g, pats in GROUPS.items() if any(p.search(t) for p in pats)]
    low_only = bool(LOW.search(t)) and not VOLT.search(t)  # только 0,4/0,66 кВ — не наше
    if low_only:
        return [h for h in hits if h not in GROUPS_TRAFO_FREE]
    if TRAFO.search(t) and not TRAFO_NOT.search(t) and not MEAS.search(t) and (VOLT.search(t) or TRAFO_MARK.search(t)):
        hits.append('трансформатор 6–110 кВ')
    if MEAS.search(t) and (VOLT.search(t) or TRAFO_MARK.search(t) or re.search(norm(r'\b(тол|тпол|тпл|тлк|тшл|тфзм|нтми|нами|знол|знолп|нол)[-\s]?\d'), t)):
        hits.append('измерительный трансформатор 6–110 кВ')
    if MODERN.search(t):
        hits.append('модернизация ПС')
    return hits


def weak_transformer(text):
    t = norm(text)
    if LOW.search(t) and not VOLT.search(t):
        return False
    return bool((TRAFO.search(t) or MEAS.search(t)) and not TRAFO_NOT.search(t) and not VOLT.search(t) and not TRAFO_MARK.search(t))


def excluded(title, extra=()):
    t = norm(title)
    return any(w in t for w in EXCL) or any(norm(w) in t for w in extra if len(w) > 1)


def _docx(b):
    z = zipfile.ZipFile(io.BytesIO(b))
    x = z.read('word/document.xml').decode('utf8', 'ignore')
    return re.sub(r'<[^>]+>', ' ', x.replace('</w:p>', '\n'))


def _xlsx(b):
    z = zipfile.ZipFile(io.BytesIO(b))
    out = []
    for n in z.namelist():
        if n.endswith('sharedStrings.xml'):
            out.append(re.sub(r'<[^>]+>', ' ', z.read(n).decode('utf8', 'ignore').replace('</si>', '\n')))
    return '\n'.join(out)


def _pdf(b):
    try:
        from pypdf import PdfReader
    except ImportError:
        return ''
    r = PdfReader(io.BytesIO(b))
    return '\n'.join((p.extract_text() or '') for p in r.pages[:40])


def extract(name, b):
    n = name.lower()
    try:
        if n.endswith('.docx'):
            return _docx(b)
        if n.endswith('.xlsx'):
            return _xlsx(b)
        if n.endswith('.pdf'):
            return _pdf(b)
    except Exception as e:  # битый файл — просто пропускаем
        log.info('Файл %s не разобран: %s', name, type(e).__name__)
    return ''


DOC_EXT = ('.docx', '.xlsx', '.pdf')
DOC_PRIO = re.compile(r'тз|техническ|специфик|задани|описани|опросн|приложени|характеристик|ведомост', re.I)


def doc_links(soup, url, exts=DOC_EXT):
    """Ссылки на файлы документации на странице закупки: [(приоритет, подпись, адрес)]; приоритет 0 — ТЗ, спецификации и т. п.
    Общий сбор: глубокая проверка Клода (exts=DOC_EXT) и кнопка «Документация» на сайте (radar.docs, шире список расширений).
    Общесайтовые ссылки ЕИС не берутся: отчёты /rpt/ (в подвале каждой страницы «Отчет о посещаемости» .xlsx), а на странице
    ЕИС из ссылок на сам ЕИС — только вложения (sources.EIS_FILE)."""
    from .sources import is_eis_url, EIS_FILE
    links, eis_page = [], is_eis_url(url)
    for a in soup.find_all('a', href=True):
        h, label = a['href'], a.get_text(' ', strip=True)
        if any(x in (h.split('?')[0] + ' ' + label).lower() for x in exts):
            full = urljoin(url, h)
            if is_eis_url(full) and (urlparse(full).path.startswith('/rpt/') or eis_page and not EIS_FILE.search(full)):
                continue
            links.append((0 if DOC_PRIO.search(label + ' ' + h) else 1, label or h, full))
    return links


MSK = datetime.timezone(datetime.timedelta(hours=3))
ELECTRO_T = _n(r'электро|подстанц|энерг|кру|ксо|ктп')


def _eis_host(host):
    h = (host or '').lower().split(':')[0]
    return h == 'zakupki.gov.ru' or h.endswith('.zakupki.gov.ru')


def http_code(e):
    """Код ответа HTTP из исключения (requests.HTTPError и т. п.) или None (сеть, таймаут, разбор)."""
    c = getattr(getattr(e, 'response', None), 'status_code', None)
    return c if isinstance(c, int) else None


def host_of(url):
    return (urlparse(url).netloc or '?').lower() if '//' in (url or '') else '?'


class Klod:
    DEFAULT_MAX = 100        # если в шаблоне maxPerRun не задан; он же верхний предел для значения из шаблона
    HOST_KEY = '__hosts__'   # статистика сайтов в deep-cache.json (старый код этот ключ просто не использует)
    HOST_RUNS = 3            # окно: последние 3 прогона (включая текущий)
    HOST_MIN_CHECKS = 10     # столько проверок подряд с признаками пустоты (почти пустая страница или проверка браузера,
                             # ни ссылок на файлы, ни файлов) и без находок — сайт «пустой»
    HOST_MIN_PLAIN = 30      # запасное правило: столько проверок за окно без находок и без единой ссылки/файла
    HOST_PAUSE = 3 * 86400   # на сколько пропускаем пустой сайт

    @classmethod
    def tpl_max(cls, v):
        """maxPerRun из шаблона соблюдается как есть (40 значит 40), но не больше DEFAULT_MAX;
        не задан, ноль или мусор — DEFAULT_MAX. Переменная RADAR_DEEP_MAX (администратор) предел обходит."""
        try:
            v = int(v)
        except (TypeError, ValueError):
            return cls.DEFAULT_MAX
        return min(v, cls.DEFAULT_MAX) if v > 0 else cls.DEFAULT_MAX

    def __init__(self, tpl, base, session, max_per_run=None, similar=None):
        self.tpl = tpl
        self.extra_ex = tpl.get('exclude') or []
        d = tpl.get('deep') or {}
        self.deep_on = d.get('enabled', True)
        self.max = int(os.environ.get('RADAR_DEEP_MAX') or max_per_run or self.tpl_max(d.get('maxPerRun')))
        self.pmin = tpl.get('priceMin') or 0
        self.okpd = tpl.get('okpd') or []
        self.prio_inn, self.prio_names = set(), []
        self.s = session
        self.sim = similar
        # base=None — рабочая папка робота (paths: RADAR_VAR, с запасным чтением прежнего места); иначе заданная папка
        self.path = os.path.join(base, 'deep-cache.json') if base else paths.path('deep-cache.json')
        try:
            raw = json.load(open(self.path if base else paths.read_path('deep-cache.json'), encoding='utf-8'))
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        hs = raw.pop(self.HOST_KEY, None)
        self.hstat = hs['hosts'] if isinstance(hs, dict) and isinstance(hs.get('hosts'), dict) else {}
        self.cache = {k: v for k, v in raw.items() if isinstance(v, dict)}
        self.stats = dict(title=0, deep_checked=0, deep_hit=0, cached=0, skipped_budget=0, errors=0)
        self.deadline = None  # крайний срок (time.time()): после него глубокая проверка не начинается (skipped_budget)
        # сайт -> [проверено (успешно), страница почти пустая, ссылок на файлы, файлов прочитано, проверка браузера,
        #          найдено, пропущено как пустой, ошибок (сеть/таймаут — не проверки), проверок с признаками пустоты]
        self.hosts = {}
        self.planned = None    # True после prefetch: дальше глубокая проверка не запускается, только кэш
        self.checked = set()   # закупки, загруженные в этом прогоне (уникальные, по ним считается лимит)
        self.run_keys = set()  # закупки, результат которых получен в этом прогоне (не считаются как «из кэша»)
        self.skip_keys = {}    # закупка -> 'budget' | 'empty' (уникальные пропуски)
        self.hcodes = {}       # сайт -> {код ответа или имя ошибки: сколько} — для журнала
        self._saved = False
        now = time.time()
        for h, st in list(self.hstat.items()):
            if not isinstance(st, dict):
                self.hstat.pop(h)
                continue
            u = st.get('until')
            st['until'] = u if isinstance(u, (int, float)) and not isinstance(u, bool) else 0  # порченый кэш не роняет
            if not isinstance(st.get('runs'), list):
                st['runs'] = []
            if st['until'] and st['until'] <= now:  # пауза кончилась: пробуем снова с чистой историей
                st['until'], st['runs'], st['probation'] = 0, [], 1
                log.info('Клод: сайт %s снова проверяется после паузы', h)

    def _h(self, host):
        return self.hosts.setdefault(host, [0] * 9)

    @staticmethod
    def _run_row(v):
        """Итог прогона по сайту для истории: [проверено, найдено, с признаками пустоты, ссылок + файлов]."""
        return [v[0], v[5], v[8], v[2] + v[3]]

    def host_paused(self, host):
        """Сайт пропускается как пустой: пауза ещё идёт или по окну (прошлые прогоны + текущий) он пустой (см. _judge).
        Первый прогон после паузы сайт не судится до конца прогона (решение — в save())."""
        st = self.hstat.setdefault(host, {'runs': [], 'until': 0})
        if st.get('until', 0) > time.time():
            return True
        if st.get('probation') or self._saved:
            return False
        cur = self.hosts.get(host)
        return self._judge(host, st, [self._run_row(cur)] if cur else [])

    def _judge(self, host, st, cur):
        """Окно = последние прогоны из истории + cur. Пустой сайт: без находок и либо 10+ проверок, и все с признаками
        пустоты (почти пустая страница или проверка браузера, ни ссылок, ни файлов), либо 30+ проверок без единой
        ссылки/файла. Ошибки сети проверками не считаются. -> пауза 3 дня и предупреждение в журнал."""
        runs = [r for r in st.get('runs', []) if isinstance(r, list) and len(r) >= 4
                and all(isinstance(x, (int, float)) for x in r[:4])]  # прогоны старого формата [проверено, найдено] не судят
        win = (runs[-(self.HOST_RUNS - len(cur)):] if self.HOST_RUNS > len(cur) else []) + cur
        checked, hits, empty, docs = (sum(r[i] for r in win) for i in range(4))
        if hits or not checked:
            return False
        if checked >= self.HOST_MIN_CHECKS and empty == checked:
            why = f'{checked} проверок подряд — пустая страница или проверка браузера, без файлов'
        elif checked >= self.HOST_MIN_PLAIN and docs == 0 and not _eis_host(host):
            # у карточки ЕИС вложения на вкладке документов, глубокая проверка её не открывает: «нет ссылок» — норма
            why = f'{checked} проверок без находок и без единой ссылки на файл'
        else:
            return False
        st['until'] = time.time() + self.HOST_PAUSE
        log.warning('Клод: сайт %s на паузе 3 дня (%s)', host, why)
        return True

    def set_priority(self, matcher):
        """Заказчики из других шаблонов — приоритетные: для них глубокая проверка идёт и при очень общем названии."""
        for r in matcher.rules:
            self.prio_inn |= set(r['inn'])
            self.prio_names += list(r['cn'])
        self.prio_names = sorted(set(self.prio_names))

    def is_priority(self, it):
        c = (it.get('c') or '').upper()
        return bool((it.get('inn') and it['inn'] in self.prio_inn) or any(n in c for n in self.prio_names if len(n) >= 6))

    def save(self):
        now = time.time()
        if not self._saved:  # итоги прогона по сайтам -> история (последние 3 прогона)
            self._saved = True
            for h, v in self.hosts.items():
                if v[0]:
                    st = self.hstat.setdefault(h, {'runs': [], 'until': 0})
                    st['runs'] = (st.get('runs', []) + [self._run_row(v)])[-self.HOST_RUNS:]
                    st.pop('probation', None)
                    if v[5] == 0 and st.get('until', 0) <= now:
                        self._judge(h, st, [])
        if self.hosts:
            self.stats['hosts'] = '; '.join(
                f'{h}: проверено {v[0]}, найдено {v[5]}, пропущено как пустой {v[6]} (пустых страниц {v[1]}, ссылок {v[2]}, '
                f'файлов {v[3]}' + (f', проверка браузера {v[4]}' if v[4] else '') + (f', ошибок {v[7]}' if v[7] else '') +
                (' [' + ', '.join(f'{c}×{n}' for c, n in sorted(self.hcodes[h].items(), key=lambda x: -x[1])) + ']'
                 if self.hcodes.get(h) else '') + ')'
                for h, v in sorted(self.hosts.items(), key=lambda x: (-x[1][0], -x[1][6])))
        paused = sorted((h, st['until']) for h, st in self.hstat.items() if st.get('until', 0) > now)
        if paused:
            self.stats['empty_hosts'] = ', '.join(
                h + ' до ' + datetime.datetime.fromtimestamp(u, MSK).strftime('%d.%m %H:%M') for h, u in paused)
        cut = now - 90 * 86400  # храним 90 дней
        self.cache = {k: v for k, v in self.cache.items() if v.get('at', 0) > cut}
        self.hstat = {h: st for h, st in self.hstat.items() if st.get('runs') or st.get('until', 0) > now}
        out = dict(self.cache)
        out[self.HOST_KEY] = {'at': now, 'hosts': self.hstat}
        try:
            json.dump(out, open(self.path, 'w', encoding='utf-8'), ensure_ascii=False)
        except OSError as e:
            log.warning('Кэш глубокой проверки не сохранён: %s', e)

    def is_candidate(self, it):
        title = it.get('t') or ''
        t = norm(title)
        if any(w in t for w in NOT_EE):
            return False
        cust = norm(it.get('c') or '')
        if smart.kind(title) == 'service':
            return False  # услуги не проверяем: экономим лимит
        if weak_transformer(title):
            return True
        return bool(GENERIC.search(t)) and (bool(ENERGY_CUST.search(cust)) or self.is_priority(it) or
                                            bool(ELECTRO_T.search(t)))

    def _stage(self, it, count=True):
        """Дешёвая часть: -> (результат или None, если нужна глубокая проверка; бонус приоритетного заказчика)."""
        def inc(n):
            if count:
                self.stats[n] = self.stats.get(n, 0) + 1
        title = it.get('t') or ''
        if SALE.search(title) or excluded(title, self.extra_ex):
            return (False, '', 0), 0
        if design_only(title):
            inc('design')
            return (False, '', 0), 0
        if self.pmin and it.get('pr') is not None and it['pr'] < self.pmin:
            return (False, '', 0), 0
        bonus = 1 if (self.prio_inn or self.prio_names) and self.is_priority(it) else 0
        kd = smart.kind(title)
        hits = title_hits(title)
        if hits:
            soft = {'ретрофит', 'модернизация ПС'}
            if kd == 'service' and not (set(hits) & soft):
                inc('service')
                return (False, '', 0), 0  # услуги (обслуживание, аренда, проектирование…) не поставка
            if not smart.kv_ok(title) and not set(hits) <= (soft | {'терминал РЗА'}):
                inc('kv_out')
                return (False, '', 0), 0  # названо напряжение вне 6–110 кВ
            if hits == ['модернизация ПС'] and any(w in norm(title) for w in CIVIL):
                pass  # строительная часть: сначала проверим содержимое
            else:
                inc('title')
                par = smart.params(title)
                sc = min(6, 3 + len(hits)) + bonus - (1 if kd == 'work' and not (set(hits) & soft) else 0)
                return (True, 'в названии: ' + ', '.join(hits) + ((' · ' + par) if par else ''), sc), bonus
        okp = okpd_hits(okpd_codes(it.get('okpd')), self.okpd)
        if okp and not any(w in norm(title) for w in NOT_EE):
            inc('okpd')
            return (True, 'ОКПД2 ' + ', '.join(okp[:3]), 2 + bonus), bonus
        if not self.deep_on or not it.get('u') or not self.is_candidate(it) or not self.deep_url(it):
            return (False, '', 0), bonus  # без ссылки на лот (или с заведомо неоткрывающейся) лимит не тратим
        return None, bonus

    ERR_TTL = 86400          # ошибка сети, таймаут, 5xx: повтор через сутки
    ERR_TTL_4XX = 3 * 86400  # 400/404/410 (страницы нет): повтор через 3 дня — лимит на неё не тратим
    ERR_4XX_LONG = (400, 404, 410)  # 401/403/408/429 — временный отказ (антибот, частота): сутки, как ошибка сети

    def _fresh(self, key):
        c = self.cache.get(key)
        if not c:
            return None
        code = c.get('code')
        if c.get('err'):
            ttl = self.ERR_TTL_4XX if code in self.ERR_4XX_LONG and not isinstance(code, bool) else self.ERR_TTL
        else:
            ttl = 14 * 86400
        return c if time.time() - c.get('at', 0) < ttl else None

    @staticmethod
    def _tt_section(url):
        """Раздел ТЭК-Торг из ссылки www.tektorg.ru/{раздел}/procedures/{id} или None."""
        m = re.match(r'https?://(?:www\.)?tektorg\.ru/([^/?#]+)/procedures/', url or '')
        return m[1] if m else None

    @staticmethod
    def _eis_of(it):
        from .sources import eis_number
        return eis_number(it.get('eis')) or eis_number(it.get('n'))

    def deep_url(self, it):
        """Что открывать при глубокой проверке. ТЭК-Торг, разделы bi_* («закупки других площадок»): своя страница
        закупки не открывается («процедура более недоступна», 4xx) — берём карточку ЕИС по номеру, а без номера ЕИС
        не проверяем (None: лимит не тратится). Остальное — ссылка закупки как есть."""
        u = it.get('u') or ''
        sec = self._tt_section(u)
        if sec and sec.startswith('bi'):
            from .sources import eis_link
            return eis_link(self._eis_of(it)) or None
        return u or None

    def _eis_fallback(self, it, url):
        """Запасная ссылка ЕИС для страницы ТЭК-Торг, ответившей 4xx (если номер ЕИС известен), или ''."""
        if not self._tt_section(url):
            return ''
        from .sources import eis_link
        alt = eis_link(self._eis_of(it))
        return alt if alt != url else ''

    def match(self, key, it):
        """-> (подходит?, пояснение, баллы). Баллы: название 4–6, документация 3, ОКПД2 2 (+1 приоритетный заказчик)."""
        res, bonus = self._stage(it)
        if res is not None:
            return res
        c = self._fresh(key)
        if c:
            if key not in self.run_keys:
                self.stats['cached'] += 1
            return (True, self._why(c['hit'], c.get('pos')), 3 + bonus) if c.get('hit') else (False, '', 0)
        if self.planned:  # очередь уже отработана в prefetch: не проверенная там закупка пропущена
            self._skip(key, self.skip_keys.get(key, 'budget'), host_of(self.deep_url(it)))
            return False, '', 0
        hit = self._try_deep(key, it)
        return (True, self._why(*hit), 3 + bonus) if hit else (False, '', 0)

    def _skip(self, key, why, host):
        if key in self.skip_keys:  # одна закупка из разных запросов считается один раз
            return
        self.skip_keys[key] = why
        if why == 'empty':
            self.stats['skipped_empty'] = self.stats.get('skipped_empty', 0) + 1
            self._h(host)[6] += 1
        else:
            self.stats['skipped_budget'] += 1

    def _try_deep(self, key, it):
        """Глубокая проверка одной закупки с учётом лимита, срока и пустых сайтов. -> (hit, pos) или None.
        Ошибка пишется в журнал с кодом ответа и сайтом; страница ТЭК-Торг с ответом 4xx при известном номере ЕИС
        сразу проверяется по карточке ЕИС (та же закупка, лимит второй раз не тратится)."""
        url = self.deep_url(it)
        if not url:
            return None
        host = host_of(url)
        if self.host_paused(host):
            self._skip(key, 'empty', host)
            return None
        if len(self.checked) >= self.max or self.late():
            self._skip(key, 'budget', host)
            return None
        self.checked.add(key)
        self.run_keys.add(key)
        self.stats['deep_checked'] += 1
        while True:
            hs = self._h(host)
            before = list(hs)
            try:
                hit, pos = self.deep(url)
                self.cache[key] = {'at': time.time(), 'hit': hit, 'pos': pos}
                break
            except Exception as e:
                code = http_code(e)
                hs[1:5] = before[1:5]  # неудачная попытка в статистику сайта не идёт (кроме счётчика ошибок)
                hs[7] += 1
                hc = self.hcodes.setdefault(host, {})
                label = str(code) if code else type(e).__name__
                hc[label] = hc.get(label, 0) + 1
                alt = self._eis_fallback(it, url) if code and 400 <= code < 500 else ''
                log.info('Глубокая проверка %s: %s%s (%s)%s', key, type(e).__name__, f' {code}' if code else '', host,
                         ' — проверяю карточку ЕИС' if alt else '')
                if alt and not self.late() and not self.host_paused(host_of(alt)):
                    url, host = alt, host_of(alt)
                    continue
                self.stats['errors'] += 1
                self.cache[key] = {'at': time.time(), 'hit': [], 'err': type(e).__name__, **({'code': code} if code else {})}
                return None
        hs[0] += 1  # проверка состоялась
        if not hit and (hs[1] > before[1] or hs[4] > before[4]) and hs[2] == before[2] and hs[3] == before[3]:
            hs[8] += 1  # признаки пустоты: почти пустая страница или проверка браузера, ни ссылок, ни файлов
        if hit:
            self.stats['deep_hit'] += 1
            hs[5] += 1
            return hit, pos
        return None

    @staticmethod
    def due_day(it):
        """День окончания подачи (МСК, порядковый номер) — для очереди; без срока — в конец."""
        d = it.get('d')
        if not d:
            return 10 ** 9
        try:
            dt = datetime.datetime.fromisoformat(str(d).replace('Z', '+00:00'))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=MSK)
            return dt.astimezone(MSK).date().toordinal()
        except ValueError:
            return 10 ** 9

    def partial(self, it):
        """Насколько название похоже на шаблон, хотя полностью не совпало (больше — раньше в очереди)."""
        title = it.get('t') or ''
        p = 0
        if title_hits(title):
            p += 2  # группа есть, но отложена (строительная часть и т. п.)
        if weak_transformer(title):
            p += 2  # трансформатор без напряжения
        if ELECTRO_T.search(norm(title)):
            p += 1
        return p

    def prefetch(self, entries):
        """Глубокая проверка по очереди приоритета до основного прохода. entries: (ключ, закупка).
        Порядок: ближайший срок подачи (день) -> частичное совпадение по названию -> приоритетный заказчик -> как пришли.
        Дубли (ключ или ссылка) проверяются один раз."""
        queue, seen, urls = [], set(), {}
        for key, it in entries:
            if key in seen:
                continue
            seen.add(key)
            res, _ = self._stage(it, count=False)
            if res is not None or self._fresh(key):
                continue
            queue.append((self.due_day(it), -self.partial(it), -int(self.is_priority(it)), len(queue), key, it))
        queue.sort(key=lambda q: q[:4])
        for *_, key, it in queue:
            u = self.deep_url(it)
            if u in urls:  # та же закупка под другим ключом: берём готовый результат, лимит не тратим
                if urls[u] in self.cache:
                    self.cache[key] = dict(self.cache[urls[u]])
                    self.run_keys.add(key)
                continue
            self._try_deep(key, it)
            if key in self.checked:
                urls[u] = key
        self.planned = True
        log.info('Клод: в очереди %d, проверено %d, лимит %d', len(queue), len(self.checked), self.max)

    def late(self):
        return bool(self.deadline) and time.time() > self.deadline

    @staticmethod
    def _why(hit, pos):
        return 'в документации: ' + ', '.join(hit) + ((' · позиция: «' + ' | '.join(pos[:2]) + '»') if pos else '')

    FILE_SECONDS = 30   # скачивание одного файла (вместе с чтением) не дольше, с
    FILE_MAX = 6_000_000

    def _download(self, url):
        """Файл документации или None (не 200, больше FILE_MAX, дольше FILE_SECONDS)."""
        t_end = time.time() + self.FILE_SECONDS
        fr = self.s.get(url, timeout=(10, 10), stream=True)
        try:
            if fr.status_code != 200 or int(fr.headers.get('Content-Length') or 0) > self.FILE_MAX:
                return None
            buf = bytearray()
            while len(buf) <= self.FILE_MAX:
                if time.time() > t_end:
                    log.info('Файл %s: скачивание дольше %d с — пропущен', url.split('?')[0][-80:], self.FILE_SECONDS)
                    return None
                chunk = fr.raw.read(65536, decode_content=True)
                if not chunk:
                    return bytes(buf)
                buf += chunk
            return None
        finally:
            fr.close()

    def deep(self, url):
        """-> (найденные группы, найденные строки/позиции). Страница лота, затем до 3 файлов ТЗ/спецификаций."""
        from bs4 import BeautifulSoup
        hs = self._h(host_of(url))  # счётчик проверок (hs[0]) ведёт _try_deep: ошибка сети проверкой не считается
        r = self.s.get(url, timeout=20)
        time.sleep(1)
        if anubis.is_challenge(r.text):  # ЕИС и другие сайты с «проверкой браузера»
            hs[4] += 1
            if self.late():
                raise TimeoutError('крайний срок прогона: проверку браузера не прохожу')
            ok, _info = anubis.solve(self.s, r)
            if ok:
                r = self.s.get(url, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, 'html.parser')
        links = doc_links(soup, url)
        for sc in soup(['script', 'style', 'nav', 'footer']):
            sc.decompose()
        text = soup.get_text('\n', strip=True)[:300000]
        hs[2] += len(links)
        if len(text) < 800:
            hs[1] += 1
        alltext, hit, pos = [text], set(), []

        def scan(t):
            for g in title_hits(t):
                hit.add(g)
            hit.update('ОКПД2 ' + c for c in okpd_hits(okpd_codes(text=t), self.okpd)[:3])
            for line in t.split('\n'):
                if len(pos) < 3 and 8 < len(line) < 300 and title_hits(line) and line.strip() not in pos:
                    pos.append(line.strip()[:140])
        scan(text)
        need_docs = not hit or (self.sim and self.sim.ready)
        if need_docs:
            for _, label, h in sorted(links)[:3]:
                if not h.startswith('https://') or self.late():
                    continue
                data = self._download(h)
                time.sleep(1)
                if data is None:
                    continue
                name = label if label.lower().endswith(DOC_EXT) else h.split('?')[0]
                doc = extract(name, data)[:400000]
                hs[3] += 1
                alltext.append(doc)
                scan(doc)
                if hit and not (self.sim and self.sim.ready):
                    break
        if not hit and self.sim and self.sim.ready:
            sc_, nm = self.sim.best('\n'.join(alltext))
            if sc_ >= self.sim.thr:
                hit.add(f'похоже на образец «{nm}» ({int(sc_ * 100)}%)')
        if len(hit) > 1:
            hit.discard('модернизация ПС')
        return sorted(hit), pos
