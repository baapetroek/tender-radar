import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from radar.textmatch import phrase_in as P, near, stem
T = 'Выполнение работ по расчистке просек и вырубке деревьев'
YES = [('расчистка', T), ('расчистка', 'Расчистку просек ВЛ 110 кВ'), ('расчистка', 'расчитку просек'), ('расчистка просек', 'расчистку просек'),
       ('расчистка просек', 'Расчистка трасс и просек'), ('просеки', T), ('вырубка', 'вырубки деревьев'), ('сварочный', 'сварочные работы')]
NO = [('расчистка', 'Поставка трансформаторов'), ('просек', 'Поставка кабеля'), ('расчистка просек', 'Расчистка территории подстанции от снега'),
      ('кабель', 'Поставка кабельных муфт' if False else 'Поставка выключателей'), ('реле', 'Поставка трансформаторов')]
bad = 0
for w, t in YES:
    if not P(w, t): print('MISS', w, '|', t); bad += 1
for w, t in NO:
    if P(w, t): print('FALSE', w, '|', t); bad += 1
assert near('abc', 'abd') and near('abc', 'acb') and near('abc', 'ab') and near('abc', 'abxc') and not near('abc', 'xyz')
print('FAILED' if bad else 'OK', bad)
