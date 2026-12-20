"""#13: ссылки ЕИС по реестровому номеру; закупки ТЭК-Торг из разделов bi_* ведут в ЕИС."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from radar import sources as S

N223 = '32616682980'
assert S.eis_link(N223) == 'https://zakupki.gov.ru/223/purchase/public/purchase/info/common-info.html?regNumber=32616682980'
assert S.eis_link('№ ' + N223) == S.eis_link(N223)
assert S.eis_link('0373200041524000123') == S.EIS_SEARCH + '0373200041524000123'
assert S.eis_link('ЗП123456') == S.eis_link('') == S.eis_link(None) == S.eis_link('1234567890') == ''
assert S.eis_number(N223) == N223 and S.eis_number('0373200041524000123') == '0373200041524000123'
assert S.eis_number('123456789012') == '' and S.eis_number('ЗП1') == ''

# ТЭК-Торг: bi_* с номером ЕИС -> карточка ЕИС; bi_* без номера и обычные разделы -> страница ТЭК-Торг
rows = [
    {'id': 1, 'sectionAlias': 'bi_223fz', 'registryNumber': N223, 'title': 'Поставка КРУ', 'organizerName': 'АО «Х»', 'inn': '7700000000', 'kpp': '770001001'},
    {'id': 2, 'sectionAlias': 'bi_44fz', 'registryNumber': '0373200041524000123', 'title': 'Поставка'},
    {'id': 3, 'sectionAlias': 'bi_223fz', 'registryNumber': 'ЗП-77', 'title': 'Поставка'},
    {'id': 4, 'sectionAlias': 'zakupki', 'registryNumber': N223, 'title': 'Поставка'},
]
S.post_json = lambda s, url, tries=4, **kw: {'data': rows, 'totalPages': 1}
S.time_up = lambda: False
S.time.sleep = lambda x: None
out = S.tektorg(None, ['кру'], [], [])
assert out[0]['u'] == 'https://zakupki.gov.ru/223/purchase/public/purchase/info/common-info.html?regNumber=32616682980', out[0]['u']
assert out[0]['agg'] and out[0]['kpp'] == '770001001'
assert out[1]['u'] == S.EIS_SEARCH + '0373200041524000123'
assert out[2]['u'] == 'https://www.tektorg.ru/bi_223fz/procedures/3'
assert out[3]['u'] == 'https://www.tektorg.ru/zakupki/procedures/4' and not out[3]['agg']
print('ok')
