"""Ссылка на площадку вместо ЕИС: у записи ЕИС с номером, который есть у площадки (даже если запись площадки не прошла отбор)."""
import os, sys, tempfile
os.environ.setdefault('RADAR_BASE', tempfile.mkdtemp())
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import radar_bot as B
from radar import sources as S

N = '32616711677'
rad = {'n': N, 't': 'Что-то иное', 'u': f'https://tender.lot-online.ru/procedure?procedureNumber={N}&lotNumber=1', 'law': '223-ФЗ'}
other = [
    {'n': '0373200041524000123', 'u': 'https://www.tektorg.ru/zakupki/procedures/4'},
    {'n': 'ЗП-1', 'eis': '32600000001', 'u': 'https://www.fabrikant.ru/x'},          # Фабрикант: номер в eis
    {'n': '32600000002', 'agg': True, 'u': S.eis_link('32600000002')},                # агрегатор ТЭК-Торг: ссылка в ЕИС — не берём
    {'n': '123456', 'u': 'https://www.roseltorg.ru/x'},                               # номера ЕИС нет
    {'n': '32616599733', 'u': 'https://www.roseltorg.ru/r1'},                         # Росэлторг/ГПБ: n — номер ЕИС 223-ФЗ
    {'n': '№ 32616599734', 'u': 'https://etpgpb.ru/bad1'},                            # не по формату
    {'n': '3261659973', 'u': 'https://etpgpb.ru/bad2'},
    {'n': '326165997355', 'u': 'https://etpgpb.ru/bad3'},
    {'eisNumber': '32616599735', 'n': 'X-1', 'u': 'https://etpgpb.ru/ok2'},
]
links = B.etp_links([('РАД', [rad]), ('Прочие', other), ('ЕИС', [{'n': '32699999999', 'u': S.eis_link('32699999999')}])])
assert links[N] == ('РАД', rad['u']), links
assert links['32600000001'] == ('Прочие', 'https://www.fabrikant.ru/x')
assert links['0373200041524000123'][1].endswith('/4')
assert '32600000002' not in links and '32699999999' not in links and len(links) == 5, links
assert links['32616599733'] == ('Прочие', 'https://www.roseltorg.ru/r1') and links['32616599735'][1].endswith('ok2')
assert not any('bad' in v[1] for v in links.values())

eis_u = S.eis_link(N)
fresh = {'eis-' + N: {'id': 'eis-' + N, 'platform': 'ЕИС', 'number': N, 'url': eis_u},
         'eis-1': {'id': 'eis-1', 'platform': 'ЕИС', 'number': '11111111111', 'url': S.eis_link('11111111111')},
         'rad-x': {'id': 'rad-x', 'platform': 'РАД', 'number': '5', 'url': 'u'}}
assert B.relink_eis(fresh, links) == 1
t = fresh['eis-' + N]
assert t['url'] == rad['u'] and t['etp'] == 'РАД' and t['eisUrl'] == eis_u and t['platform'] == 'ЕИС' and t['id'] == 'eis-' + N
assert 'etp' not in fresh['eis-1'] and fresh['eis-1']['url'].startswith('https://zakupki.gov.ru')
assert 'etp' not in fresh['rad-x']

# площадка в этот раз не вернула закупку: берём ссылку из прошлого прогона
fresh2 = {'eis-' + N: {'id': 'eis-' + N, 'platform': 'ЕИС', 'number': N, 'url': eis_u}}
assert B.relink_eis(fresh2, {}, {'eis-' + N: t}) == 1
assert fresh2['eis-' + N]['url'] == rad['u'] and fresh2['eis-' + N]['eisUrl'] == eis_u
# повторный проход идемпотентен
assert B.relink_eis(fresh, links) == 1 and fresh['eis-' + N]['eisUrl'] == eis_u
assert B.dedupe(fresh) == 0
print('ok')
