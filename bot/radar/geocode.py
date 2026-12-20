"""Точный адрес на карте: если в названии закупки указан адрес, ищем его координаты в Nominatim (OpenStreetMap).

Правила Nominatim: не чаще 1 запроса в секунду, понятный User-Agent, кэширование результатов.
Кэш — RADAR_VAR/geocache.json (по умолчанию RADAR_BASE/var) (адрес → координаты; ненайденные повторяем через 30 дней).
"""
import json, logging, os, re, time
import requests
from . import paths

log = logging.getLogger('radar')
URL = 'https://nominatim.openstreetmap.org/search'
UA = 'TenderRadar/1.0 (+https://github.com/baapetroek/tender-radar)'
MAX_NEW = 80          # новых запросов к геокодеру за прогон
MISS_DAYS = 30

_SETTL = r'(?:г\.|гор\.|город|с\.|село|пос\.|п\.|пгт\.?|рп\.?|р\.п\.|д\.|дер\.|деревня|ст-ца|станица|х\.|хутор|аул)'
_STREET = r'(?:ул\.|улица|пр\.|пр-т\.?|просп\.|проспект|пер\.|переулок|ш\.|шоссе|б-р|бульвар|пл\.|площадь|наб\.|набережная|мкр\.?|микрорайон|туп\.|тупик|проезд|тракт|кв-л|квартал)'
_STOP = r'(?=\s*[;()]|\s+(?:для|в\s+целях|с\s+целью|согласно|на\s+условиях|в\s+соответствии|по\s+объекту|объект[уа]?:|лот)\b|$)'
ADDR_KW = re.compile(r'(?:по\s+)?(?:адрес[уа]?|место\s+(?:поставки|выполнения\s+работ|оказания\s+услуг))(?:\s+(?:объекта|поставки|выполнения\s+работ|оказания\s+услуг|места\s+поставки))?\s*[:\-–—]?\s*(.{6,220}?)' + _STOP, re.I)
ADDR_SS = re.compile(r'((?:\d{6},\s*)?(?:(?:(?:[А-ЯЁ][а-яё\-]+\s+){1,3}(?:обл\.|область|край)|(?:Республика|респ\.)\s+[А-ЯЁ][а-яё\-]+(?:\s+[А-ЯЁ][а-яё\-]+)?),\s*)?'
                     r'(?:[А-ЯЁ][а-яё\-]+\s+(?:р-н|район),\s*)?' + _SETTL + r'\s*[А-ЯЁ][^,;()]{1,40},\s*' + _STREET + r'[^;()]{1,80}?)' + _STOP)


def extract(title):
    """Адрес из названия закупки или ''. Нужен хотя бы населённый пункт или улица."""
    title = ' '.join(str(title or '').split())
    m = ADDR_KW.search(title)
    cand = m.group(1) if m else ''
    if not cand:
        m = ADDR_SS.search(title)
        cand = m.group(1) if m else ''
    cand = cand.split(':')[-1].strip(' ,.:-–—"«»')
    if not cand or not (re.search(_SETTL + r'\s*[А-ЯЁ]', cand) or re.search(_STREET, cand, re.I)):
        return ''
    return cand[:200]


def clean(addr):
    a = re.sub(r'\b\d{6},?\s*', '', addr)                      # индекс
    a = re.sub(r'Российская Федерация,?\s*|РФ,\s*', '', a, flags=re.I)
    a = re.sub(r'\b(?:д|дом)\.\s*(?=\d)', '', a)                # «д. 5» → «5»
    a = re.sub(r',?\s*(?:корп|кор|стр|строение|к)\.?\s*\d+\S*', '', a)  # корпус/строение мешают поиску
    a = re.sub(r',?\s*(?:кв|оф|офис|пом|помещение|каб)\.?\s*[\w/-]+', '', a, flags=re.I)
    for rx, full in ABBR:
        a = rx.sub(full, a)
    return ' '.join(a.split()).strip(' ,')


ABBR = [(re.compile(r'(?<![А-Яа-яЁё])' + k, re.I), v) for k, v in (
    (r'(?:г|гор)\.\s*', ''), (r'город\s+', ''), (r'ул\.\s*', 'улица '), (r'(?:пр-т|просп)\.?\s*', 'проспект '),
    (r'пер\.\s*', 'переулок '), (r'ш\.\s*', 'шоссе '), (r'б-р\s*', 'бульвар '), (r'пл\.\s*', 'площадь '),
    (r'наб\.\s*', 'набережная '), (r'мкр\.?\s*', 'микрорайон '), (r'пос\.\s*', 'посёлок '), (r'пгт\.?\s*', 'посёлок '),
    (r'с\.\s*', 'село '), (r'(?:д|дер)\.\s*(?=[А-ЯЁ])', 'деревня '), (r'обл\.', 'область'), (r'р-н', 'район'), (r'респ\.', 'Республика'))]


def _stem(s):
    return {w[:5] for w in re.findall(r'[а-яё]{4,}', (s or '').lower()) if w not in ('область', 'республика', 'край', 'автономный', 'округ', 'город')}


class Geocoder:
    def __init__(self, base=None):
        # base=None — рабочая папка робота (paths: RADAR_VAR, с запасным чтением прежнего места)
        self.path = os.path.join(base, 'geocache.json') if base else paths.path('geocache.json')
        try:
            self.cache = json.load(open(self.path if base else paths.read_path('geocache.json'), encoding='utf-8'))
        except Exception:
            self.cache = {}
        self.new = self.hits = self.found = 0
        self._last = 0.0
        self.s = requests.Session()
        self.s.headers.update({'User-Agent': UA, 'Accept-Language': 'ru'})
        self.down = False

    def _query(self, q):
        wait = 1.1 - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()
        self.new += 1
        r = self.s.get(URL, params={'q': q, 'format': 'jsonv2', 'limit': 1, 'countrycodes': 'ru', 'addressdetails': 1}, timeout=20)
        r.raise_for_status()
        j = r.json()
        return j[0] if j else None

    def lookup(self, addr, region=''):
        """{'lat','lon','label','precise'} или None."""
        key = (clean(addr) + '|' + (region or '')).lower()
        c = self.cache.get(key)
        if c is not None and (c.get('lat') is not None or time.time() - c.get('ts', 0) < MISS_DAYS * 86400):
            self.hits += 1
            return c if c.get('lat') is not None else None
        if self.down or self.new >= MAX_NEW:
            return None
        a = clean(addr)
        tries = [a]
        no_house = re.sub(r',?\s*\d+[а-яА-Я]?(?:/\d+)?\s*$', '', a)
        if no_house != a:
            tries.append(no_house)  # без номера дома — хотя бы улица
        res = None
        try:
            for q in tries:
                if region and not (_stem(region) & _stem(q)):
                    q = q + ', ' + region
                hit = self._query(q)
                if hit and hit.get('lat'):
                    st = (hit.get('address') or {}).get('state', '')
                    if region and st and not (_stem(region) & _stem(st)):
                        continue  # нашлось в другом регионе — не верим
                    if hit.get('addresstype') in ('country', 'state', 'region'):
                        continue  # слишком грубо, регион у нас и так есть
                    res = {'lat': round(float(hit['lat']), 6), 'lon': round(float(hit['lon']), 6),
                           'label': ', '.join(x for x in (hit.get('display_name') or '').split(', ')[:4]),
                           'precise': hit.get('addresstype') in ('building', 'house', 'amenity', 'office', 'industrial', 'road', 'place')}
                    break
        except Exception as e:
            log.warning('Геокодер недоступен: %s', str(e)[:200])
            self.down = True
            return None
        self.cache[key] = dict(res or {'lat': None}, ts=int(time.time()))
        if res:
            self.found += 1
        return res

    def save(self):
        try:
            tmp = self.path + '.tmp'
            json.dump(self.cache, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning('Кэш адресов не сохранён: %s', e)
