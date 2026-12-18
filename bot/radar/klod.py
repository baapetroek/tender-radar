"""Шаблон «Дилерство_Клод»: поиск по названию и (экономно) по содержимому закупки.

Алгоритм (дёшево -> дорого):
 1. Название: регулярные выражения по группам оборудования + исключения. Совпало — закупка принята без загрузок.
 2. Кандидат на глубокую проверку: название не совпало, но оно «общее» (оборудование, комплектующие, ЗИП, подстанция,
    трансформатор без напряжения…) и это не явный нерелевант. Остальные закупки не проверяются вообще.
 3. Глубокая проверка: страница лота (текст) -> при необходимости до 3 файлов ТЗ/спецификаций (docx/pdf/xlsx, до 6 МБ).
    Каждая закупка проверяется один раз (кэш deep-cache.json), за прогон не больше maxPerRun загрузок, пауза между запросами.
"""
import io, json, logging, os, re, time, zipfile
from urllib.parse import urljoin

from . import smart, anubis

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


class Klod:
    def __init__(self, tpl, base, session, max_per_run=None, similar=None):
        self.tpl = tpl
        self.extra_ex = tpl.get('exclude') or []
        d = tpl.get('deep') or {}
        self.deep_on = d.get('enabled', True)
        self.max = int(os.environ.get('RADAR_DEEP_MAX') or max_per_run or d.get('maxPerRun') or 40)
        self.pmin = tpl.get('priceMin') or 0
        self.okpd = tpl.get('okpd') or []
        self.prio_inn, self.prio_names = set(), []
        self.s = session
        self.sim = similar
        self.path = os.path.join(base, 'deep-cache.json')
        try:
            self.cache = json.load(open(self.path, encoding='utf-8'))
        except (OSError, ValueError):
            self.cache = {}
        self.stats = dict(title=0, deep_checked=0, deep_hit=0, cached=0, skipped_budget=0, errors=0)
        self.deadline = None  # крайний срок (time.time()): после него глубокая проверка не начинается (skipped_budget)
        self.hosts = {}  # сайт -> [проверено, страница почти пустая, ссылок на файлы, файлов прочитано, проверка браузера]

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
        if self.hosts:
            self.stats['hosts'] = '; '.join(f'{h} {v[0]} (пустых {v[1]}, ссылок {v[2]}, файлов {v[3]}' + (f', проверка {v[4]}' if v[4] else '') + ')'
                                            for h, v in sorted(self.hosts.items(), key=lambda x: -x[1][0]))
        cut = time.time() - 90 * 86400  # храним 90 дней
        self.cache = {k: v for k, v in self.cache.items() if v.get('at', 0) > cut}
        try:
            json.dump(self.cache, open(self.path, 'w', encoding='utf-8'), ensure_ascii=False)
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
                                            bool(re.search(norm(r'электро|подстанц|энерг|кру|ксо|ктп'), t)))

    def match(self, key, it):
        """-> (подходит?, пояснение, баллы). Баллы: название 4–6, документация 3, ОКПД2 2 (+1 приоритетный заказчик)."""
        title = it.get('t') or ''
        if SALE.search(title) or excluded(title, self.extra_ex):
            return False, '', 0
        if design_only(title):
            self.stats['design'] = self.stats.get('design', 0) + 1
            return False, '', 0
        if self.pmin and it.get('pr') is not None and it['pr'] < self.pmin:
            return False, '', 0
        bonus = 1 if (self.prio_inn or self.prio_names) and self.is_priority(it) else 0
        kd = smart.kind(title)
        hits = title_hits(title)
        if hits:
            soft = {'ретрофит', 'модернизация ПС'}
            if kd == 'service' and not (set(hits) & soft):
                self.stats['service'] = self.stats.get('service', 0) + 1
                return False, '', 0  # услуги (обслуживание, аренда, проектирование…) не поставка
            if not smart.kv_ok(title) and not set(hits) <= (soft | {'терминал РЗА'}):
                self.stats['kv_out'] = self.stats.get('kv_out', 0) + 1
                return False, '', 0  # названо напряжение вне 6–110 кВ
            if hits == ['модернизация ПС'] and any(w in norm(title) for w in CIVIL):
                pass  # строительная часть: сначала проверим содержимое
            else:
                self.stats['title'] += 1
                par = smart.params(title)
                sc = min(6, 3 + len(hits)) + bonus - (1 if kd == 'work' and not (set(hits) & soft) else 0)
                return True, 'в названии: ' + ', '.join(hits) + ((' · ' + par) if par else ''), sc
        okp = okpd_hits(okpd_codes(it.get('okpd')), self.okpd)
        if okp and not any(w in norm(title) for w in NOT_EE):
            self.stats['okpd'] = self.stats.get('okpd', 0) + 1
            return True, 'ОКПД2 ' + ', '.join(okp[:3]), 2 + bonus
        if not self.deep_on or not it.get('u') or not self.is_candidate(it):
            return False, '', 0
        c = self.cache.get(key)
        ttl = 86400 if c and c.get('err') else 14 * 86400
        if c and time.time() - c.get('at', 0) < ttl:
            self.stats['cached'] += 1
            return (True, self._why(c['hit'], c.get('pos')), 3 + bonus) if c.get('hit') else (False, '', 0)
        if self.stats['deep_checked'] >= self.max or self.late():
            self.stats['skipped_budget'] += 1
            return False, '', 0
        self.stats['deep_checked'] += 1
        try:
            hit, pos = self.deep(it['u'])
            self.cache[key] = {'at': time.time(), 'hit': hit, 'pos': pos}
        except Exception as e:
            self.stats['errors'] += 1
            self.cache[key] = {'at': time.time(), 'hit': [], 'err': type(e).__name__}
            log.info('Глубокая проверка %s: %s', key, type(e).__name__)
            return False, '', 0
        if hit:
            self.stats['deep_hit'] += 1
            return True, self._why(hit, pos), 3 + bonus
        return False, '', 0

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
        hs = self.hosts.setdefault(url.split('/')[2] if '//' in url else '?', [0, 0, 0, 0, 0])
        hs[0] += 1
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
        links = []
        for a in soup.find_all('a', href=True):
            h, label = a['href'], a.get_text(' ', strip=True)
            if any(x in (h.split('?')[0] + ' ' + label).lower() for x in DOC_EXT):
                links.append((0 if DOC_PRIO.search(label + ' ' + h) else 1, label or h, urljoin(url, h)))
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
