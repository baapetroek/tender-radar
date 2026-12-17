"""Сборщики закупок с площадок. Каждый возвращает список словарей:
n — номер, t — название, c — заказчик, inn, pr — цена, cur, d — окончание подачи (ISO, МСК), reg — регион,
u — ссылка, law — тип торгов, m — способ/площадка, pub — дата объявления (ISO, МСК)."""
import re, time, html, datetime, logging
from urllib.parse import urlencode, urljoin
import requests
from bs4 import BeautifulSoup
from . import anubis

log = logging.getLogger('radar')
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
      'Chrome/131.0.0.0 Safari/537.36')
MSK = datetime.timezone(datetime.timedelta(hours=3))


RU_CA = ['https://gu-st.ru/content/lending/russian_trusted_root_ca_pem.crt',
         'https://gu-st.ru/content/lending/russian_trusted_sub_ca_pem.crt']
_bundle = None


def ca_bundle():
    """Сертификаты обычные + российского НУЦ Минцифры (ими подписаны ЕИС и ряд госсайтов)."""
    global _bundle
    if _bundle is not None:
        return _bundle
    import certifi, os
    path = os.path.join(os.environ.get('RADAR_BASE', '/opt/tender-radar'), 'ca-bundle.pem')
    try:
        if not os.path.exists(path) or os.path.getsize(path) < 1000:
            extra = b''
            for u in RU_CA:
                r = requests.get(u, timeout=30)
                r.raise_for_status()
                if b'BEGIN CERTIFICATE' not in r.content:
                    raise ValueError('не сертификат: ' + u)
                extra += b'\n' + r.content
            with open(certifi.where(), 'rb') as f:
                base = f.read()
            with open(path, 'wb') as f:
                f.write(base + extra)
        _bundle = path
    except Exception as e:
        log.warning('Российские корневые сертификаты не загружены (%s) — ЕИС может быть недоступна', e)
        _bundle = True
    return _bundle


def session():
    s = requests.Session()
    s.headers.update({'User-Agent': UA, 'Accept-Language': 'ru-RU,ru;q=0.9,en;q=0.5'})
    s.verify = ca_bundle()
    anubis.load(s)
    return s


FAST = False  # быстрый режим для поиска по запросу (бот, «Найти на площадках»): меньше повторов и короче ожидание


def get(s, url, tries=4, **kw):
    kw.setdefault('timeout', 40)
    if FAST:
        tries, kw['timeout'] = min(tries, 2), min(kw['timeout'], 9)
    for i in range(tries):
        try:
            r = s.get(url, **kw)
            if r.status_code in (429, 502, 503, 504):
                raise requests.HTTPError(f'HTTP {r.status_code}')
            if r.status_code == 403 and not anubis.is_challenge(r.text):
                # 403 без страницы проверки: чаще всего устарел cookie проверки браузера — сбрасываем и пробуем заново
                host = url.split('/')[2]
                for c in [c for c in s.cookies if host.endswith(c.domain.lstrip('.'))]:
                    s.cookies.clear(c.domain, c.path, c.name)
                raise requests.HTTPError(f'403 Client Error: Forbidden for url: {url}')
            if not anubis.is_challenge(r.text):
                r.raise_for_status()
            if anubis.is_challenge(r.text):
                ok, info = anubis.solve(s, r)
                log.info('%s: проверка браузера %s', url.split('/')[2], info)
                if not ok:
                    raise RuntimeError('проверка браузера не пройдена: ' + info)
                r = s.get(url, **kw)
                r.raise_for_status()
                if anubis.is_challenge(r.text):
                    raise RuntimeError('проверка браузера: после ответа сайт снова показывает проверку')
            return r
        except Exception as e:
            if i == tries - 1:
                raise
            time.sleep(1 if FAST else (20 if '403' in str(e) else 4) * (i + 1))


def post(s, url, tries=3, **kw):
    kw.setdefault('timeout', 40)
    for i in range(tries):
        try:
            r = s.post(url, **kw)
            r.raise_for_status()
            return r
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))


def post_json(s, url, tries=4, **kw):
    """POST и разбор JSON. Если площадка вместо JSON отдала страницу (проверка браузера, сбой) — проходим проверку
    или ждём и повторяем."""
    for i in range(tries):
        r = post(s, url, **kw)
        if anubis.is_challenge(r.text):
            ok, info = anubis.solve(s, r)
            log.info('%s: проверка браузера %s', url.split('/')[2], info)
            continue
        try:
            return r.json()
        except ValueError:
            if i == tries - 1:
                raise RuntimeError(f'ответ не JSON (HTTP {r.status_code}, {len(r.text)} байт): ' + ' '.join(r.text[:120].split()))
            time.sleep(1 if FAST else 10 * (i + 1))
    raise RuntimeError('проверка браузера не пройдена')


def num(x):
    if x is None:
        return None
    s = re.sub(r'[^\d,.]', '', str(x))
    if not s:
        return None
    if ',' in s and '.' in s:
        s = s.replace(',', '') if s.rfind('.') > s.rfind(',') else s.replace('.', '').replace(',', '.')
    else:
        s = s.replace(',', '.')
    try:
        v = float(s)
        return v if v > 0 else None
    except ValueError:
        return None


def ru_date(s, default_time='23:59'):
    m = re.search(r'(\d\d)\.(\d\d)\.(\d{4})(?:\s*(?:в\s*)?(\d\d:\d\d))?', s or '')
    if not m:
        return ''
    return f'{m[3]}-{m[2]}-{m[1]}T{m[4] or default_time}:00+03:00'


SAMPLE_KEYS = {}  # площадка → поля первой закупки (для журнала: проверить, откуда берётся дата объявления)


def sample(name, x):
    if name not in SAMPLE_KEYS and isinstance(x, dict):
        SAMPLE_KEYS[name] = sorted(k + ('{' + ','.join(sorted(v)) + '}' if isinstance(v, dict) else '') for k, v in x.items())


def any_date(v, default_time='00:00'):
    """Дата из любого формата площадки → ISO с часовым поясом МСК (или '')."""
    if not v:
        return ''
    if isinstance(v, dict):
        d = v.get('date') or v.get('value') or ''
        return f"{d}T{(v.get('time') or default_time)[:5]}:00+03:00" if re.match(r'\d{4}-\d\d-\d\d$', str(d)) else any_date(d, default_time)
    if isinstance(v, (int, float)) and v > 1e9:
        return datetime.datetime.fromtimestamp(v / 1000 if v > 1e11 else v, MSK).isoformat(timespec='seconds')
    v = str(v).strip()
    if re.match(r'\d{4}-\d\d-\d\d', v):
        return v if 'T' in v or ' ' in v else v + 'T' + default_time + ':00+03:00'
    return ru_date(v, default_time)


def first_date(x, *keys):
    for k in keys:
        cur = x
        for part in k.split('.'):
            cur = cur.get(part) if isinstance(cur, dict) else None
        d = any_date(cur)
        if d:
            return d
    return ''


def is_open(d):
    if not d:
        return True
    try:
        dt = datetime.datetime.fromisoformat(d.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=MSK)
        return dt > datetime.datetime.now(datetime.timezone.utc)
    except ValueError:
        return True


# ---------------------------------------------------------------- ЕИС (zakupki.gov.ru): 44-ФЗ, 223-ФЗ, 615 ПП
EIS = 'https://zakupki.gov.ru'


def _eis_page(s, q, page, any_stage=False):
    p = {'searchString': q, 'morphology': 'on', 'search-filter': 'Дате размещения', 'pageNumber': page,
         'sortDirection': 'false', 'recordsPerPage': '_50', 'showLotsInfoHidden': 'false', 'sortBy': 'UPDATE_DATE',
         'fz44': 'on', 'fz223': 'on', 'ppRf615': 'on', 'af': 'on', 'currencyIdGeneral': '-1'}
    if any_stage:  # поиск по номеру: и завершённые, и отменённые
        p.update({'ca': 'on', 'pc': 'on', 'pa': 'on'})
    r = get(s, EIS + '/epz/order/extendedsearch/results.html?' + urlencode(p))
    soup = BeautifulSoup(r.text, 'html.parser')
    out = []
    for b in soup.select('div.search-registry-entry-block'):
        a = b.select_one('.registry-entry__header-mid__number a')
        if not a:
            continue
        number = re.sub(r'\D', '', a.get_text())
        law = ' '.join(b.select_one('.registry-entry__header-top__title').get_text().split()) if b.select_one('.registry-entry__header-top__title') else ''
        title = cust = ''
        for blk in b.select('.registry-entry__body-block'):
            ttl = blk.select_one('.registry-entry__body-title')
            ttl = ttl.get_text(strip=True) if ttl else ''
            if 'Объект' in ttl:
                v = blk.select_one('.registry-entry__body-value')
                title = ' '.join(v.get_text().split()) if v else ''
            elif 'Заказчик' in ttl or 'Организация' in ttl:
                v = blk.select_one('.registry-entry__body-href a') or blk.select_one('.registry-entry__body-href')
                cust = ' '.join(v.get_text().split()) if v else ''
        price = b.select_one('.price-block__value')
        dl = pub = ''
        for db in b.select('.data-block__title'):
            v = db.find_next(class_='data-block__value')
            if 'Окончание' in db.get_text():
                dl = ru_date(v.get_text() if v else '')
            elif 'Размещено' in db.get_text():
                pub = ru_date(v.get_text() if v else '', '00:00')
        lawtype = '44-ФЗ' if '44' in law else ('223-ФЗ' if '223' in law else ('615 ПП РФ' if '615' in law else law[:20]))
        out.append(dict(n=number, t=title, c=cust, pr=num(price.get_text()) if price else None, cur='RUB', d=dl, pub=pub,
                        u=urljoin(EIS, a.get('href', '')), law=lawtype, m='ЕИС · ' + re.sub(r'^\S+\s*', '', law)))
    return out


def eis(s, kw, cu, inn):
    res = []
    for q in kw + inn:
        for page in (1, 2):
            items = _eis_page(s, q, page)
            res += items
            time.sleep(1.2)
            if len(items) < 50:
                break
    return res


# ---------------------------------------------------------------- ТЭК-Торг
TT_SECTIONS = {}  # раздел ТЭК-Торг → [число закупок, пример поля etp] (для журнала)
EIS_SEARCH = 'https://zakupki.gov.ru/epz/order/extendedsearch/results.html?searchString='


def tektorg(s, kw, cu, inn):
    """Разделы bi_* — «закупки других площадок», которые ТЭК-Торг только показывает. Их страницы на ТЭК-Торг
    часто пишут «Эта процедура более недоступна», поэтому ссылка ведёт в ЕИС по реестровому номеру."""
    res = []
    for q in kw + cu + inn:
        for page in (1, 2, 3):
            j = post_json(s, 'https://www.tektorg.ru/api/getProcedures', json={'params': {'name': q, 'page': page, 'sort': 'actual', 'limit': 50}})
            for x in j.get('data') or []:
                sample('ТЭК-Торг', x)
                sec = x.get('sectionAlias') or ''
                rn = str(x.get('registryNumber') or '').strip()
                agg = sec.startswith('bi')
                ts = TT_SECTIONS.setdefault(sec or '?', [0, ''])
                ts[0] += 1
                if not ts[1] and x.get('etp'):
                    ts[1] = str(x.get('etp'))[:120]
                u = (EIS_SEARCH + rn) if agg and re.fullmatch(r'\d{11,19}', rn) else f'https://www.tektorg.ru/{sec}/procedures/{x.get("id")}'
                res.append(dict(agg=agg, n=x.get('registryNumber'), t=x.get('title'), c=re.sub(r'^.*?«(.*)»$', r'\1', x.get('organizerName') or ''),
                                inn=x.get('inn') or '', pr=num(x.get('sumPrice')), cur='RUB', d=(x.get('dates') or {}).get('dateEndRegistration') or '',
                                u=u, law='44-ФЗ' if '44' in sec else '223-ФЗ / коммерческие',
                                m='ТЭК-Торг · ' + (x.get('typeName') or ''), okpd=x.get('okpd2') or '',
                                pub=first_date(x, 'datePublished', 'publishedAt', 'dates.datePublished', 'dates.datePublication', 'dates.dateCreate',
                                               'dates.dateStartRegistration', 'dates.dateStart', 'dateStart')))
            if page >= (j.get('totalPages') or 1):
                break
            time.sleep(0.4)
    return res


# ---------------------------------------------------------------- B2B-Center
def b2b(s, kw, cu, inn):
    res = []
    for q in kw + cu:
        p = {'query': q, 'fz_type': '', 'company_type': '', 'mod_derivatives': '1', 'mod_phrase': '0', 'page': '1', 'page_size': '50',
             'sort': '', 'macro_trade_type': 'buy', 'tab': 'actual', 'is_seo': '0'}
        j = get(s, 'https://www.b2b-center.ru/site/api/v1/market-search/?' + urlencode(p), headers={'Accept': 'application/json'}).json()
        for x in j.get('trades') or []:
            sample('B2B-Center', x)
            txt = lambda h: html.unescape(re.sub('<[^>]+>', '', h or '')).strip()
            res.append(dict(n=str(x.get('trade_id')), t=txt(x.get('description')), c=txt(x.get('org_name_short')), pr=num(x.get('price')),
                            cur='RUB', d=ru_date(x.get('date_actual')), reg=x.get('region') or '',
                            u='https://www.b2b-center.ru' + str(x.get('url') or '').split('#')[0], law='Коммерческие', m='B2B-Center',
                            pub=first_date(x, 'date_published', 'date_publication', 'date_start', 'date_create', 'date_created', 'published_at', 'date')))
        time.sleep(0.4)
    return res


# ---------------------------------------------------------------- РАД (tender.lot-online.ru, 223-ФЗ Россети и др.)
def _rad_hash(s):
    h = get(s, 'https://tender.lot-online.ru/').text
    m = re.search(r'hash["\']?\s*[:=]\s*["\']([A-Za-z0-9]{6,20})', h)
    if m:
        return m[1]
    for src in re.findall(r'src="([^"]+\.js)"', h)[:15]:
        try:
            js = get(s, urljoin('https://tender.lot-online.ru/', src), tries=1).text
            m = re.search(r'hash["\']?\s*[:=]\s*["\']([A-Za-z0-9]{6,20})', js)
            if m:
                return m[1]
        except Exception:
            pass
    return ''


def rad(s, kw, cu, inn):
    res, h = [], None
    for q in kw + inn:
        for page in range(5):
            p = {'limit': '100', 'page': str(page), 'search': q, 'sort': 'publicationDate', 'statusGroup': 'DEMANDS_STARTED'}
            if h:
                p['hash'] = h
            try:
                r = get(s, 'https://tender.lot-online.ru/api-gateway/indexer/api/lots/query-extended?' + urlencode(p), tries=1)
                j = r.json()
            except Exception:
                if h is None:
                    h = _rad_hash(s)
                    p['hash'] = h
                    j = get(s, 'https://tender.lot-online.ru/api-gateway/indexer/api/lots/query-extended?' + urlencode(p)).json()
                else:
                    raise
            for x in j.get('data') or []:
                sample('РАД', x)
                dd = x.get('demandEndDate') or {}
                num_ = x.get('eisNumber') or x.get('etpNumber')
                res.append(dict(n=num_, t=x.get('title'), c=x.get('organizationTitle') or '', inn=x.get('organizationInn') or x.get('customerInn') or '',
                                pr=num(x.get('price')), cur=x.get('currencyCode') or 'RUB', d=f"{dd['date']}T{dd['time']}+03:00" if dd.get('date') else '',
                                reg=x.get('customerOkato') or '', u=f'https://tender.lot-online.ru/procedure?procedureNumber={num_}&lotNumber={x.get("lotNumber") or 1}',
                                law='223-ФЗ' if x.get('eisNumber') else 'Коммерческие', m='РАД · ' + (x.get('purchaseMethod') or ''),
                                pub=first_date(x, 'publicationDate', 'publishDate', 'demandStartDate', 'createDate')))
            if len(j.get('data') or []) < 100:
                break
        time.sleep(0.4)
    return res


# ---------------------------------------------------------------- Bidzaar (выгружаем все открытые)
def bidzaar(s, kw, cu, inn):
    res = []
    for page in range(1, 61):
        p = {'paging.page': page, 'paging.size': 100, 'sorting.key': 'publishDate', 'sorting.direction': 'desc', 'logic': 'and',
             'filters[0].operator': 'in', 'filters[0].field': 'status', 'filters[0].value': '[1]',
             'filters[1].operator': 'eq', 'filters[1].field': 'procedureType', 'filters[1].value': '1'}
        j = get(s, 'https://bidzaar.com/api/process/light/procedures/available?' + urlencode(p)).json()
        items = j.get('items') or []
        for x in items:
            sample('Bidzaar', x)
            res.append(dict(n=str(x.get('number')), t=x.get('name'), pub=first_date(x, 'publishDate', 'publicationDate', 'createdDate', 'createDate'), c=x.get('companyName') or '', d=x.get('acceptanceEndDate') or '',
                            reg=', '.join(a.get('region') or '' for a in x.get('deliveryAddresses') or []),
                            u='https://bidzaar.com/process/light/' + str(x.get('id')), law='Коммерческие', m='Bidzaar'))
        if len(items) < 100:
            break
        time.sleep(0.3)
    return res


# ---------------------------------------------------------------- Tender.Pro
def tenderpro(s, kw, cu, inn):
    res = []
    for q in kw + cu:
        isc = q in cu
        p = {'sid': '', 'company_id': '', 'face_id': '0', 'order': '3', 'filtered': '1', 'ftext': '', 'tender_id': '',
             'tender_name': '' if isc else q, 'company_name': q if isc else '', 'good_name': '', 'tender_type': '100', 'tender_state': '1',
             'country': '1', 'region': '0_0', 'basis': '1', 'okved': '', 'dateb': '', 'datee': '', 'dateb2': '', 'datee2': ''}
        soup = BeautifulSoup(get(s, 'https://www.tender.pro/api/tenders/list?' + urlencode(p)).text, 'html.parser')
        for tr in soup.select('table tr')[1:]:
            c = [' '.join(td.get_text().split()) for td in tr.find_all('td')]
            if len(c) < 7 or not c[0].isdigit():
                continue
            mc = re.search(r'Создан:\s*(\d\d\.\d\d\.\d{4})', c[1])
            res.append(dict(n=c[0], t=re.sub(r'ID:\d+Создан:.*$', '', c[1]).strip(), c=c[6], d=ru_date(c[3]), pub=ru_date(mc[1], '00:00') if mc else '',
                            u=f'https://www.tender.pro/api/tender/{c[0]}/view_public', law='Коммерческие', m='Tender.Pro'))
        time.sleep(0.5)
    return res


# ---------------------------------------------------------------- Фабрикант
def fabrikant(s, kw, cu, inn):
    res = []
    for q in kw + cu:
        soup = BeautifulSoup(get(s, 'https://www.fabrikant.ru/procedure/search/purchases?query=' + requests.utils.quote(q)).text, 'html.parser')
        for card in soup.select('div.rounded-lg.border'):
            a = card.select_one('a[href*="procedure/view"], a[href*="ProcedurePurchase"]')
            if not a:
                continue
            lines = [x.strip() for x in card.find_all(string=True) if x.strip()]
            def after(prefix):
                for i, l in enumerate(lines):
                    if l.startswith(prefix) and i + 1 < len(lines):
                        return lines[i + 1]
                return ''
            numl = next((l for l in lines if l.startswith('№')), '')
            pr = next((l for l in lines if re.search(r'\d[\d\s]*,\d\d\s*(RUB|₽)', l)), None)
            res.append(dict(n=numl.replace('№', '').strip(), t=a.get_text(strip=True), c=after('Организатор'), pr=num(pr),
                            cur='RUB', d=ru_date(after('Дата окончания')), u=urljoin('https://www.fabrikant.ru', a.get('href')),
                            pub=ru_date(after('Дата публикации') or after('Опубликовано') or after('Дата размещения'), '00:00'),
                            law=next((l for l in lines if 'ФЗ' in l or 'Коммерч' in l), ''), m='Фабрикант'))
        time.sleep(0.6)
    return res


# ---------------------------------------------------------------- Росэлторг (44-ФЗ, 223-ФЗ, секции Россети, РусГидро и др.)
def _roseltorg_parse(text):
    soup = BeautifulSoup(text, 'html.parser')
    out = []
    for card in soup.select('div.search-results__item'):
        a = card.select_one('.search-results__subject a')
        lot = card.select_one('.search-results__lot a')
        if not a or not lot:
            continue
        number = re.sub(r'\s*\(.*$', '', lot.get_text(strip=True))
        cust_a = card.select_one('.search-results__customer a')
        inn_m = re.search(r'ИНН\s*(\d{10,12})', str(card.select_one('.search-results__customer') or ''))
        reg = card.select_one('.search-results__region .search-results__tooltip')
        sec = card.select_one('.search-results__section .search-results__tooltip')
        typ = card.select_one('.search-results__type')
        sm = card.select_one('.search-results__sum p') or card.select_one('.search-results__sum')
        tm = card.select_one('.search-results__time')
        law = sec.get_text(strip=True) if sec else ''
        out.append(dict(n=number, t=' '.join(a.get_text().split()), c=' '.join(cust_a.get_text().split()) if cust_a else '',
                        inn=inn_m[1] if inn_m else '', pr=num(sm.get_text(' ', strip=True).replace(' ,', ',')) if sm else None, cur='RUB',
                        d=ru_date(tm.get_text(' ', strip=True) if tm else ''), reg=re.sub(r'^\d+\.\s*', '', reg.get_text(strip=True)) if reg else '',
                        u=urljoin('https://www.roseltorg.ru', a.get('href', '')),
                        law='44-ФЗ' if '44' in law else ('223-ФЗ' if ('223' in law or law) else ''),
                        m='Росэлторг · ' + ' · '.join(x for x in (law, typ.get_text(strip=True) if typ else '') if x)))
    return out


def roseltorg(s, kw, cu, inn):
    res = []
    for q in kw + cu + inn:
        for page in range(4):
            r = get(s, 'https://www.roseltorg.ru/procedures/search?' + urlencode({'query_field': q, 'page': page}))
            items = [x for x in _roseltorg_parse(r.text) if is_open(x['d'])]
            res += items
            if 'page=' + str(page + 1) not in r.text or not items:
                break
            time.sleep(0.8)
    return res


# ---------------------------------------------------------------- ЭТП ГПБ (etpgpb.ru: 223-ФЗ, 44-ФЗ, коммерческие)
_RU_MONTHS = {m: i + 1 for i, m in enumerate(['январ', 'феврал', 'март', 'апрел', 'ма', 'июн', 'июл', 'август', 'сентябр', 'октябр', 'ноябр', 'декабр'])}


def gpb_date(t):
    """«20 мая 2026, 03:00 Z» → ISO по МСК."""
    m = re.search(r'(\d{1,2})\s+([а-яё]+)\s+(\d{4})(?:,\s*(\d\d):(\d\d))?\s*(Z)?', t or '', re.I)
    if not m:
        return ''
    mon = next((v for k, v in sorted(_RU_MONTHS.items(), key=lambda kv: -len(kv[0])) if m[2].lower().startswith(k)), None)
    if not mon:
        return ''
    dt = datetime.datetime(int(m[3]), mon, int(m[1]), int(m[4] or 23), int(m[5] or 59),
                           tzinfo=datetime.timezone.utc if m[6] else MSK)
    return dt.astimezone(MSK).isoformat(timespec='seconds')


def _gpb_parse(text):
    soup = BeautifulSoup(text, 'html.parser')
    out = []
    for card in soup.select('article.proceduresCard'):
        a = card.select_one('a.vTitle[href*="/procedures/"]') or card.select_one('.productCard__title a')
        if not a:
            continue
        head = ' '.join((card.select_one('header') or card).get_text(' ').split())
        nm = re.search(r'№\s*([A-Za-zА-Яа-я]*\d[\w-]*)', head)
        info = {}
        for it in card.select('.cardBody__infoItem'):
            parts = [x.strip() for x in it.stripped_strings]
            if parts:
                info[parts[0]] = ', '.join(parts[1:])
        dates = {}
        for it in card.select('.procedureDateExpired'):
            parts = [x.strip() for x in it.stripped_strings]
            if len(parts) >= 2:
                dates[parts[0]] = ' '.join(parts[1:])
        pr = card.select_one('.cardBody__price')
        sec = info.get('Секция', '')
        typ = re.search(r'№\s*\S+\s+(.*?)\s+Лоты', head)
        out.append(dict(n=nm[1] if nm else '', t=' '.join(a.get_text().split()), c=info.get('Заказчики') or info.get('Организатор') or '',
                        pr=num(pr.get_text()) if pr else None, cur='RUB', d=gpb_date(dates.get('Подача заявок до', '')),
                        pub=gpb_date(dates.get('Дата публикации', '')), reg=info.get('Регионы', ''),
                        u=urljoin('https://etpgpb.ru', a.get('href', '')),
                        law='44-ФЗ' if '44' in sec else ('223-ФЗ' if '223' in sec else 'Коммерческие'),
                        m='ЭТП ГПБ · ' + ' · '.join(x for x in (sec, typ[1] if typ else '') if x)))
    return out


def etpgpb(s, kw, cu, inn):
    res = []
    for q in kw + cu + inn:
        for page in range(1, 4):
            p = {'search': q, 'procedure[stage][0]': 'accepting', 'page': page, 'per': 50}
            r = get(s, 'https://etpgpb.ru/procedures/?' + urlencode(p))
            items = [x for x in _gpb_parse(r.text) if is_open(x['d'])]
            res += items
            if len(items) < 50:
                break
            time.sleep(0.8)
    return res



def eis_any_stage(s, number):
    """Закупка ЕИС по номеру на любом этапе (для поиска завершённых с сайта)."""
    return _eis_page(s, number, 1, any_stage=True)


SOURCES = {
    'ЕИС': eis,
    'ТЭК-Торг': tektorg,
    'РАД': rad,
    'B2B-Center': b2b,
    'Bidzaar': bidzaar,
    'Tender.Pro': tenderpro,
    'Фабрикант': fabrikant,
    'Росэлторг': roseltorg,
    'ЭТП ГПБ': etpgpb,
}

# Площадки, для которых парсер ещё не написан: probe сохраняет пример страницы для разработки
PROBE = {
    'Росэлторг': 'https://www.roseltorg.ru/procedures/search?query_field=%D1%80%D0%B5%D0%BA%D0%BB%D0%BE%D1%83%D0%B7%D0%B5%D1%80',
    'Сбербанк-АСТ': 'https://www.sberbank-ast.ru/purchaseList.aspx',
    'РТС-тендер': 'https://www.rts-tender.ru/poisk/search?keywords=%D1%80%D0%B5%D0%BA%D0%BB%D0%BE%D1%83%D0%B7%D0%B5%D1%80',
    'ЭТП ГПБ': 'https://etpgpb.ru/procedures/?search=%D1%80%D0%B5%D0%BA%D0%BB%D0%BE%D1%83%D0%B7%D0%B5%D1%80',
    'ЕИС': EIS + '/epz/order/extendedsearch/results.html?searchString=%D1%80%D0%B5%D0%BA%D0%BB%D0%BE%D1%83%D0%B7%D0%B5%D1%80&morphology=on&fz44=on&fz223=on&af=on&recordsPerPage=_10',
    'РусГидро': 'https://zakupki.rushydro.ru/',
}


# ---------------------------------------------------------------- итоги закупок (протоколы)
PROTO = re.compile(r'протокол', re.I)
FINAL = re.compile(r'итог|подведени|выбор|определени[ея] (поставщика|победителя)|заверш', re.I)


def _proto_links(html_text, base):
    soup = BeautifulSoup(html_text, 'html.parser')
    out, seen = [], set()
    for a in soup.find_all('a', href=True):
        txt = ' '.join((a.get_text() or a.get('title') or '').split())
        title = a.get('title') or ''
        if not (PROTO.search(txt) or PROTO.search(title)):
            continue
        u = urljoin(base, a['href'])
        if not u.startswith('http') or u in seen:
            continue
        seen.add(u)
        d = re.search(r'\d\d\.\d\d\.\d{4}', txt + ' ' + title)
        out.append({'name': (txt or title)[:140], 'url': u, 'date': d[0] if d else '', 'final': bool(FINAL.search(txt + ' ' + title))})
    out.sort(key=lambda p: not p['final'])
    return out[:6]


def eis_result(s, number):
    p = {'searchString': number, 'morphology': 'on', 'fz44': 'on', 'fz223': 'on', 'ppRf615': 'on', 'af': 'on', 'ca': 'on', 'pc': 'on',
         'pa': 'on', 'recordsPerPage': '_10', 'showLotsInfoHidden': 'false'}
    soup = BeautifulSoup(get(s, EIS + '/epz/order/extendedsearch/results.html?' + urlencode(p)).text, 'html.parser')
    b = soup.select_one('div.search-registry-entry-block')
    if not b:
        return {'stage': 'не найдена в ЕИС'}
    st = b.select_one('.registry-entry__header-mid__title')
    a = b.select_one('.registry-entry__header-mid__number a')
    card = urljoin(EIS, a['href']) if a else ''
    res = {'stage': ' '.join(st.get_text().split()) if st else '', 'card': card, 'protocols': []}
    if not card:
        return res
    pages = [card.replace('common-info.html', x) for x in ('supplier-results.html', 'protocols.html', 'documents.html')]
    for u in dict.fromkeys(pages):
        if u == card:
            continue
        try:
            h = get(s, u, tries=1).text
        except Exception:
            continue
        res['protocols'] += [p for p in _proto_links(h, u) if p['url'] not in {x['url'] for x in res['protocols']}]
        if 'supplier-results' in u and not res.get('winner'):
            soup2 = BeautifulSoup(h, 'html.parser')
            for tr in soup2.find_all('tr'):
                tx = ' '.join(tr.get_text(' ').split())
                if re.search(r'победител|1\s*место|заключ.{0,20}контракт', tx, re.I):
                    m = re.search(r'((?:ООО|АО|ПАО|ЗАО|ИП|ОАО)\s*[«"][^»"]+[»"]|(?:ООО|АО|ПАО|ЗАО|ИП)\s+[А-ЯЁ][^,;]{2,60})', tx)
                    if m:
                        res['winner'] = m[1]
                        pr = re.findall(r'(\d[\d\s]{2,}[,.]\d\d)', tx)
                        if pr:
                            res['winPrice'] = num(pr[-1])
                        break
        time.sleep(1)
    res['protocols'] = res['protocols'][:6]
    return res


def page_result(s, url):
    """Площадки: ищем ссылки на протоколы на странице процедуры (работает там, где страница отдаётся без JavaScript)."""
    h = get(s, url, tries=2).text
    return {'stage': '', 'protocols': _proto_links(h, url)}


def result_for(s, t):
    num_ = str(t.get('number') or '')
    if re.fullmatch(r'\d{11,19}', num_):
        r = eis_result(s, num_)
        if r.get('protocols') or not t.get('url'):
            return r
        try:
            r2 = page_result(s, t['url'])
            r['protocols'] = r2['protocols']
        except Exception:
            pass
        return r
    if t.get('url'):
        return page_result(s, t['url'])
    return {'stage': 'нет ссылки на процедуру'}
