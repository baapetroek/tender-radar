"""Регион закупки: запасные источники — КПП, ИНН заказчика, номер ЕИС с другой площадки; ИНН/КПП из выдачи ЕИС."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from radar import geo, sources as S

# 1) ИНН: первые 2 цифры — субъект; старые коды автономных округов; 99 и мусор — без региона
assert geo.tax_region('', '6450925977') == ('64', 'inn')
assert geo.tax_region(None, '8501234567') == ('38', 'inn')       # Усть-Ордынский АО -> Иркутская обл.
assert geo.tax_region('', '9909123456') is None                  # иностранная организация
assert geo.tax_region('', '9901001234') is None                  # Байконур
assert geo.tax_region('', '12345') is None
assert geo.tax_region('', '9102012345') == ('91', 'inn')         # Крым
assert geo.tax_region('', '9001012345') == ('90', 'inn')         # Запорожская обл.
assert geo.tax_region('', '500100732259') == ('50', 'inn')       # ИП, 12 цифр

# 2) КПП точнее ИНН; КПП крупнейшего налогоплательщика (…50…) и 99xx — не регион, тогда ИНН
assert geo.tax_region('772501001', '5036065113') == ('77', 'kpp')   # Россети Московский регион
assert geo.tax_region('997450001', '7736050003') == ('77', 'inn')   # крупнейший: КПП 99…50…
assert geo.tax_region('775050001', '6450925977') == ('64', 'inn')   # крупнейший: КПП 77…50…
assert geo.tax_region('860243001', '7202012345') == ('86', 'kpp')   # обособленное подразделение в Югре

# 3) locate: текст важнее налоговых кодов; КПП/ИНН — только запасной вариант
g = geo.locate({'title': 'Поставка выключателей', 'customer': 'ПАО «Россети Московский регион»', 'inn': '5036065113', 'kpp': '772501001'})
assert g['rg'] == '77' and g['by'] == 'customer', g   # «Московский регион» в названии заказчика — текст главнее
g = geo.locate({'title': 'Поставка выключателей', 'customer': 'АО «ЭнергоСервис»', 'inn': '5036065113', 'kpp': '772501001'})
assert g['rg'] == '77' and g['by'] == 'kpp', g
g = geo.locate({'title': 'Поставка выключателей', 'customer': 'АО «ЭнергоСервис»', 'inn': '6450925977'})
assert g['rg'] == '64' and g['by'] == 'inn', g
g = geo.locate({'title': 'Ремонт ПС в г. Саратов', 'customer': 'АО «ЭнергоСервис»', 'inn': '7700000000'})
assert g['rg'] == '64' and g['by'] == 'title', g
assert geo.locate({'title': 'Поставка', 'customer': 'АО «ЭнергоСервис»', 'inn': '9909123456'}) is None

# 4) by_number: регион берётся у той же закупки с другой площадки, определённый не перезаписывается
moscow = geo.locate({'region': 'Москва'})
kazan = geo.locate({'region': 'Казань'})
ts = [
    {'platform': 'ЕИС', 'number': '32616727702', 'geo': moscow},
    {'platform': 'Фабрикант', 'number': '5610608-1', 'eis': '32616727702'},          # получит Москву
    {'platform': 'ТЭК-Торг', 'number': '32616727702', 'geo': kazan},                 # свой регион остаётся
    {'platform': 'B2B-Center', 'number': '1234567'},                                 # короткий номер — не сравниваем
    {'platform': 'Bidzaar', 'number': '1234567', 'geo': moscow},
]
assert geo.by_number(ts) == 1
assert ts[1]['geo']['rg'] == '77' and ts[1]['geo']['by'] == 'number'
assert ts[2]['geo']['rg'] == '16'
assert 'geo' not in ts[3]
assert ts[0]['geo']['by'] == 'region'  # исходный словарь не испорчен

# 5) выдача ЕИС: ИНН и КПП из ссылки на заказчика (223-ФЗ); у 44-ФЗ ссылки без ИНН — пусто
html = '''<div class="search-registry-entry-block">
  <div class="registry-entry__header-top__title">223-ФЗ Запрос котировок</div>
  <div class="registry-entry__header-mid__number"><a href="https://zakupki.gov.ru/223/purchase/public/purchase/info/common-info.html?regNumber=32616710587">№ 32616710587</a></div>
  <div class="registry-entry__body-block"><div class="registry-entry__body-title">Объект закупки</div><div class="registry-entry__body-value">Поставка КРУ</div></div>
  <div class="registry-entry__body-block"><div class="registry-entry__body-title">Заказчик</div>
    <div class="registry-entry__body-href"><a href="/epz/organization/view223/info.html?&inn=7802312751&kpp=781001001&ogrn=1047855175785">ПАО "РОССЕТИ СЕВЕРО-ЗАПАД"</a></div></div>
</div><div class="search-registry-entry-block">
  <div class="registry-entry__header-top__title">44-ФЗ Электронный аукцион</div>
  <div class="registry-entry__header-mid__number"><a href="/epz/order/notice/ea20/view/common-info.html?regNumber=0373200041524000123">№ 0373200041524000123</a></div>
  <div class="registry-entry__body-block"><div class="registry-entry__body-title">Заказчик</div>
    <div class="registry-entry__body-href"><a href="/epz/organization/view/info.html?organizationCode=03732000415">ГБУ «Х»</a></div></div>
</div>'''


class R:
    text = html


S.get = lambda s, url, tries=4, **kw: R()
a, b = S._eis_page(None, 'кру', 1)
assert (a['inn'], a['kpp']) == ('7802312751', '781001001'), a
assert (b['inn'], b['kpp']) == ('', ''), b
assert geo.locate({'title': a['t'], 'customer': 'АО «ЭнергоСервис»', 'inn': a['inn'], 'kpp': a['kpp']})['rg'] == '78'
print('ok')
