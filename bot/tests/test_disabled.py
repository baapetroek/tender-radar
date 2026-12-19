"""Отключённая площадка (Tender.Pro): сборщик не вызывается, прежние закупки без пометок не переносятся,
с пометкой — до срока подачи, отслеживаемые — всегда; закупки других не ответивших площадок сохраняются как раньше."""
import datetime, os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
os.environ['RADAR_BASE'] = tempfile.mkdtemp()
from radar import sources as S
import radar_bot as B

assert S.DISABLED.get('Tender.Pro') == 'отключено: закупки через ЕИС'

# 1) collect не вызывает отключённый сборщик, даже если его передали явно
called = []


def fake(name):
    def f(s, kw, cu, inn):
        called.append(name)
        return [{'n': name}]
    return f


src = {'ЕИС': fake('ЕИС'), 'Tender.Pro': fake('Tender.Pro')}
got = S.collect(['ЕИС', 'Tender.Pro'], ['a'], [], [], soft=5, workers=2, sources=src)
assert called == ['ЕИС'] and list(got) == ['ЕИС'], (called, got)
assert S.collect(['Tender.Pro'], ['a'], [], [], sources=src) == {} and called == ['ЕИС']

# 2) перенос прежних закупок
fut = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=5)).strftime('%Y-%m-%dT%H:%M:%SZ')
past = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=10)).strftime('%Y-%m-%dT%H:%M:%SZ')


def T(i, platform, deadline=fut):
    return {'id': i, 'platform': platform, 'number': i, 'title': 'Поставка выключателей', 'customer': 'ПАО Россети', 'deadline': deadline}


old = [T('tp-1', 'Tender.Pro'),                 # без пометок — убрать
       T('tp-2', 'Tender.Pro'),                 # с пометкой, срок впереди — оставить
       T('tp-3', 'Tender.Pro', past),           # с пометкой, срок давно прошёл — убрать (не «бесконечно»)
       T('tp-4', 'Tender.Pro', past),           # отслеживается — оставить
       T('tp-5', 'Tender.Pro', ''),             # без срока и без пометок — убрать
       T('fb-1', 'Фабрикант'),                  # не ответила — сохранить, как раньше
       T('eis-1', 'ЕИС')]                       # ответила — не переносим (если нет в свежих, значит закупки уже нет)
fresh = {}
kept, foreign, off = B.carry_over(old, fresh, ok=['ЕИС'], partial=[], tracked={'tp-4'}, marked={'tp-2', 'tp-3'})
assert sorted(fresh) == ['fb-1', 'tp-2', 'tp-4'], sorted(fresh)
assert (kept, foreign, off) == (3, 0, 2), (kept, foreign, off)

# 2а) архив завершённых: убранные с отключённой площадки до срока — не «завершённые»; с прошедшим сроком — завершённые
from radar import archive
arc_in = B.archive_input(old, fresh)
assert sorted(t['id'] for t in arc_in) == ['eis-1', 'fb-1', 'tp-2', 'tp-3', 'tp-4'], [t['id'] for t in arc_in]
arc, added = archive.update([], arc_in, list(fresh.values()), 'now')
assert sorted(t['id'] for t in arc) == ['eis-1', 'tp-3'] and added == 2, arc

# 3) run(): Tender.Pro убирается из списка опроса и попадает в meta.disabled (проверка по исходнику — run() требует сеть и ключи)
src_txt = open(B.__file__, encoding='utf-8').read()
assert "want = [x for x in want if x not in S.DISABLED]" in src_txt
assert "'disabled': disabled" in src_txt
assert "if t.get('platform') in S.DISABLED:" in src_txt  # итоги по отключённой площадке не запрашиваются
from radar import tgbot
txt = tgbot.status_text({'meta': {'lastRun': '', 'disabled': {'Tender.Pro': 'отключено: закупки через ЕИС'}}, 'tenders': []}, False)
assert 'Отключены: Tender.Pro (отключено: закупки через ЕИС).' in txt, txt
print('test_disabled: OK')
