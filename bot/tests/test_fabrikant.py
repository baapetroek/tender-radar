"""Фабрикант: «№» и номер в разных текстовых узлах, новые ссылки, заголовки со значением в следующем узле."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from radar import sources as S

HTML = '''<html><body>
<div class="rounded-lg border">
  <div><span>№</span><span>1275571</span><span>-1</span><span>0132200001426000084</span><span>Аукцион</span></div>
  <a href="https://www.fabrikant.ru/v2/trades/procedure/lot/view/1275571">Поставка трансформатора ТМГ-1000</a>
  <div><span>Организатор</span><span>ООО «Ромашка»</span></div>
  <div><span>Дата окончания приёма заявок</span><span>25.12.2030 10:00</span></div>
  <div><span>Дата публикации</span><span>18.12.2026</span></div>
  <div><span>48 758</span><span>,</span><span>40</span><span>RUB</span></div>
  <div>223-ФЗ</div>
</div>
<div class="rounded-lg border">
  <div><span>№</span><span>Запрос предложений</span></div>
  <a href="https://44.fabrikant.ru/44/procedure/ea21/987654">Реклоузеры 10 кВ</a>
  <div><span>Организатор</span><span>:</span><span>АО «Сетевая»</span></div>
  <div><span>Дата окончания:</span><span>01.02.2031</span></div>
</div>
<div class="rounded-lg border">
  <div>№ 555-7</div>
  <a href="/procedure/view/555">Старый формат</a>
  <div>Организатор</div><div>ПАО Старое</div>
  <div>1 234,56 RUB</div>
</div>
<div class="rounded-lg border">
  <a href="/procedure/search/purchases?query=x">Только ссылка на поиск</a>
</div>
<div class="rounded-lg border">
  <div><span>№</span><span>77777</span></div>
  <a href="/procedure/view/77777"></a><a href="/procedure/view/77777">Без реестрового номера</a>
</div>
</body></html>'''

items = S._fabrikant_parse(HTML)
assert len(items) == 4, items
a, b, c, d = items
assert a['n'] == '1275571-1' and a['eis'] == '0132200001426000084', a
assert a['t'] == 'Поставка трансформатора ТМГ-1000', a
assert a['u'] == 'https://www.fabrikant.ru/v2/trades/procedure/lot/view/1275571', a
assert a['c'] == 'ООО «Ромашка»', a
assert a['d'] == '2030-12-25T10:00:00+03:00', a
assert a['pub'] == '2026-12-18T00:00:00+03:00', a
assert a['pr'] == 48758.40, a
assert a['law'] == '223-ФЗ', a
# номер не найден после «№» — берётся из ссылки ea21/<id>
assert b['n'] == '987654' and b['eis'] == '', b
assert b['u'] == 'https://44.fabrikant.ru/44/procedure/ea21/987654', b
assert b['c'] == 'АО «Сетевая»', b
assert b['d'] == '2031-02-01T23:59:00+03:00', b
# прежняя вёрстка разбирается как раньше
assert c['n'] == '555-7' and c['c'] == 'ПАО Старое' and c['pr'] == 1234.56, c
assert c['u'] == 'https://www.fabrikant.ru/procedure/view/555', c
# пустая ссылка пропускается, номер из узла после «№»
assert d['n'] == '77777' and d['t'] == 'Без реестрового номера', d
# запасной путь: номер из ссылки
assert S._fb_number([], 'https://www.fabrikant.ru/v2/trades/procedure/lot/view/4242') == ('4242', '')
assert S._fb_number(['№', '1275571', '-1', 'Аукцион'], '') == ('1275571-1', '')
assert S._fb_number(['№:', '123456'], '') == ('123456', '')          # «№:» — номер в следующем узле
assert S._fb_number(['№ :', '123456', 'Аукцион'], '') == ('123456', '')
assert S._fb_number(['№ 32616727702'], '') == ('32616727702', '32616727702')
# два лота одной процедуры — разные номера (и id), общий реестровый номер
LOTS = '''<div class="rounded-lg border"><span>№</span><span>5610608</span><span>-1</span><span>32616727702</span>
<a href="https://fabrikant.ru/v2/trades/procedure/lot/view/AAA/L1">Лот 1</a></div>
<div class="rounded-lg border"><span>№</span><span>5610608</span><span>-2</span><span>32616727702</span>
<a href="https://fabrikant.ru/v2/trades/procedure/lot/view/AAA/L2">Лот 2</a></div>'''
l1, l2 = S._fabrikant_parse(LOTS)
assert (l1['n'], l2['n']) == ('5610608-1', '5610608-2') and l1['eis'] == l2['eis'] == '32616727702', (l1, l2)
# точная ссылка (lot/view) важнее широкой /procedure/
PRI = '''<div class="rounded-lg border"><span>№</span><span>42</span>
<a href="https://www.fabrikant.ru/procedure/organizer/77">Организатор</a>
<a href="https://fabrikant.ru/v2/trades/procedure/lot/view/X/Y">Нужный лот</a></div>'''
assert S._fabrikant_parse(PRI)[0]['t'] == 'Нужный лот'
assert 'Фабрикант' in S.PROBE
print('test_fabrikant: OK')
