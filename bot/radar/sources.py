"""Сборщики закупок с площадок. Каждый возвращает список словарей:
n — номер, t — название, c — заказчик, inn, pr — цена, cur, d — окончание подачи (ISO, МСК), reg — регион,
u — ссылка, law — тип торгов, m — способ/площадка."""
import re, time, html, datetime, logging
from urllib.parse import urlencode, urljoin
import requests
from bs4 import BeautifulSoup

log = logging.getLogger('radar')
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
      'Chrome/131.0.0.0 Safari/537.36')
MSK = datetime.timezone(datetime.timedelta(hours=3))


def session():
    s = requests.Session()
    s.headers.update({'User-Agent': UA, 'Accept-Language': 'ru-RU,ru;q=0.9,en;q=0.5'})
    return s


def get(s, url, tries=3, **kw):
    kw.setdefault('timeout', 40)
    for i in range(tries):
        try:
            r = s.get(url, **kw)
            if r.status_code in (429, 502, 503, 504):
                raise requests.HTTPError(f'HTTP {r.status_code}')
            r.raise_for_status()
            return r
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))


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
    m = re.search(r'(\d\d)\.(\d\d)\.(\d{4})(?:\s*(\d\d:\d\d))?', s or '')
    if not m:
        return ''
    return f'{m[3]}-{m[2]}-{m[1]}T{m[4] or default_time}:00+03:00'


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


def _eis_page(s, q, page):
    p = {'searchString': q, 'morphology': 'on', 'search-filter': 'Дате размещения', 'pageNumber': page,
         'sortDirection': 'false', 'recordsPerPage': '_50', 'showLotsInfoHidden': 'false', 'sortBy': 'UPDATE_DATE',
         'fz44': 'on', 'fz223': 'on', 'ppRf615': 'on', 'af': 'on', 'currencyIdGeneral': '-1'}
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
        dl = ''
        for db in b.select('.data-block__title'):
            if 'Окончание' in db.get_text():
                v = db.find_next(class_='data-block__value')
                dl = ru_date(v.get_text() if v else '')
        lawtype = '44-ФЗ' if '44' in law else ('223-ФЗ' if '223' in law else ('615 ПП РФ' if '615' in law else law[:20]))
        out.append(dict(n=number, t=title, c=cust, pr=num(price.get_text()) if price else None, cur='RUB', d=dl,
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
def tektorg(s, kw, cu, inn):
    res = []
    for q in kw + cu + inn:
        for page in (1, 2, 3):
            r = post(s, 'https://www.tektorg.ru/api/getProcedures', json={'params': {'name': q, 'page': page, 'sort': 'actual', 'limit': 50}})
            j = r.json()
            for x in j.get('data') or []:
                sec = x.get('sectionAlias') or ''
                res.append(dict(n=x.get('registryNumber'), t=x.get('title'), c=re.sub(r'^.*?«(.*)»$', r'\1', x.get('organizerName') or ''),
                                inn=x.get('inn') or '', pr=num(x.get('sumPrice')), cur='RUB', d=(x.get('dates') or {}).get('dateEndRegistration') or '',
                                u=f'https://www.tektorg.ru/{sec}/procedures/{x.get("id")}', law='44-ФЗ' if '44' in sec else '223-ФЗ / коммерческие',
                                m='ТЭК-Торг · ' + (x.get('typeName') or '')))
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
            txt = lambda h: html.unescape(re.sub('<[^>]+>', '', h or '')).strip()
            res.append(dict(n=str(x.get('trade_id')), t=txt(x.get('description')), c=txt(x.get('org_name_short')), pr=num(x.get('price')),
                            cur='RUB', d=ru_date(x.get('date_actual')), reg=x.get('region') or '',
                            u='https://www.b2b-center.ru' + str(x.get('url') or '').split('#')[0], law='Коммерческие', m='B2B-Center'))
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
                dd = x.get('demandEndDate') or {}
                num_ = x.get('eisNumber') or x.get('etpNumber')
                res.append(dict(n=num_, t=x.get('title'), c=x.get('organizationTitle') or '', inn=x.get('organizationInn') or x.get('customerInn') or '',
                                pr=num(x.get('price')), cur=x.get('currencyCode') or 'RUB', d=f"{dd['date']}T{dd['time']}+03:00" if dd.get('date') else '',
                                reg=x.get('customerOkato') or '', u=f'https://tender.lot-online.ru/procedure?procedureNumber={num_}&lotNumber={x.get("lotNumber") or 1}',
                                law='223-ФЗ' if x.get('eisNumber') else 'Коммерческие', m='РАД · ' + (x.get('purchaseMethod') or '')))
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
            res.append(dict(n=str(x.get('number')), t=x.get('name'), c=x.get('companyName') or '', d=x.get('acceptanceEndDate') or '',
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
            res.append(dict(n=c[0], t=re.sub(r'ID:\d+Создан:.*$', '', c[1]).strip(), c=c[6], d=ru_date(c[3]),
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
                            law=next((l for l in lines if 'ФЗ' in l or 'Коммерч' in l), ''), m='Фабрикант'))
        time.sleep(0.6)
    return res


SOURCES = {
    'ЕИС': eis,
    'ТЭК-Торг': tektorg,
    'РАД': rad,
    'B2B-Center': b2b,
    'Bidzaar': bidzaar,
    'Tender.Pro': tenderpro,
    'Фабрикант': fabrikant,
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
