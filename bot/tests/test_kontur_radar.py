"""Сверка с Контур.Закупками, часть сервера (radar/kontur_sheet.py): закупки радара за 2 суток, без дублей,
файл sheet/kontur-radar.json в закрытом TG_REPO, пропуск без настроек, повтор чтения рабочей копии, журнал без
данных; юниты apply.sh и списки служб var.sh."""
import base64, datetime, io, json, logging, os, re, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from radar import kontur_sheet as K

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 20, 4, 50, tzinfo=UTC)  # 07:50 МСК

# нормализация номеров (те же примеры, что в блоке SPEC скрипта таблицы)
for raw, want in [('№ 0373200012326000123', '0373200012326000123'), (' 326 154 321 23 ', '32615432123'),
                  ("'32615432123", '32615432123'), (32615432123.0, '32615432123'), ('32615-432123', '32615432123'),
                  ('ab-123', 'AB-123'), ('№ ТЭК 12/3', 'ТЭК12/3'), ('12345', '12345'), ('', ''), (None, '')]:
    assert K.norm_num(raw) == want, (raw, K.norm_num(raw), want)

data = {'templates': [{'id': 't1', 'name': 'Дилерство'}, {'id': 't2', 'name': 'Рамки'}], 'tenders': [
    {'number': '32615432123', 'title': 'А', 'customer': 'З', 'platform': 'ЕИС', 'foundAt': '2026-12-19T10:00:00Z',
     'published': '2026-12-19T00:00:00+03:00', 'templateIds': ['t1', 't2'], 'url': 'u1'},
    {'number': '326 154 321 23', 'foundAt': '2026-12-20T01:00:00Z', 'templateIds': ['t1']},          # дубль по номеру
    {'number': 'TEK-1', 'eis': '32615432123', 'foundAt': '2026-12-20T01:00:00Z', 'templateIds': []},  # дубль по ЕИС
    {'number': 'TEK-2', 'eis': '32699999999', 'foundAt': '2026-12-18T05:00:00Z', 'kind': 'поставка', 'templateIds': []},
    {'number': 'OLD', 'foundAt': '2026-12-18T04:00:00Z'},                                              # старше 48 ч
    {'number': '', 'foundAt': '2026-12-20T01:00:00Z'},                                                 # без номера
    {'number': 'NOF'},                                                                                 # без foundAt
]}
items = K.radar_items(data, NOW)
assert [i['number'] for i in items] == ['32615432123', 'TEK-2'], items
assert items[0]['template'] == 'Рамки (также: Дилерство)' and items[0]['published'] == '19.12.2026' and items[0]['etp'] == 'ЕИС'
assert items[1]['template'] == 'вид: поставка' and items[1]['eis'] == '32699999999'

# запись в закрытый TG_REPO (как sheet.py): без TG_REPO — пропуск; в журнал только число
from radar import notify
for k in ('TG_REPO', 'GITHUB_TOKEN'):
    os.environ.pop(k, None)
assert K.export(data, NOW) is None
os.environ['TG_REPO'] = 'owner/tender-radar-tg'
os.environ['GITHUB_TOKEN'] = 'ghp_' + 'T' * 36
calls = []


class R:
    def __init__(self, code, j=None):
        self.status_code, self.j = code, j

    def json(self):
        return self.j


def gh(method, path, **kw):
    calls.append((method, path, kw))
    return R(200, {'sha': 'abc'}) if method == 'GET' else R(201)


notify._gh = gh
buf = io.StringIO()
h = logging.StreamHandler(buf)
logging.getLogger('radar').addHandler(h)
logging.getLogger('radar').setLevel(logging.INFO)
assert K.export(data, NOW) == 2
put = calls[-1]
assert put[0] == 'PUT' and put[1] == 'sheet/kontur-radar.json' and put[2]['json']['sha'] == 'abc'
body = json.loads(base64.b64decode(put[2]['json']['content']))
assert body['hours'] == 48 and [i['number'] for i in body['radar']] == ['32615432123', 'TEK-2']
assert body['updated'].startswith('2026-12-20T07:50')
text = buf.getvalue()
assert 'за 48 ч — 2' in text, text
for bad in ('32615432123', 'TEK-2', 'Дилерство', os.environ['GITHUB_TOKEN']):
    assert bad not in text and bad not in put[2]['json']['message'], bad
notify._gh = lambda m, p, **kw: R(200, {'sha': 'x'}) if m == 'GET' else R(409)
try:
    K.export(data, NOW); raise AssertionError('нет исключения')
except notify.TgError as e:
    assert 'HTTP 409' in str(e)

# рабочая копия: ошибка JSON (файл как раз пишут) — повтор, потом успех
from radar import crypto
seq = [ValueError('half'), {'tenders': [1]}]
def fake_decrypt(path, pw):
    x = seq.pop(0)
    if isinstance(x, Exception):
        raise x
    return x
crypto.decrypt_file = fake_decrypt
pauses = []
assert K.read_local('/x', 'pw', sleep=pauses.append) == {'tenders': [1]} and pauses == [5]
seq = [ValueError('a'), ValueError('b'), ValueError('c')]
try:
    K.read_local('/x', 'pw', sleep=pauses.append); raise AssertionError
except ValueError:
    pass

# на сервере не осталось прямой записи в Google и её секретов
src = open(os.path.join(os.path.dirname(__file__), '..', 'radar', 'kontur_sheet.py'), encoding='utf-8').read()
assert 'script.google.com' not in src and 'KONTUR_SHEET_SECRET' not in src and 'KONTUR_SHEET_URL' not in src

# apply.sh: служба от radar, таймер 07:50 МСК включается; Playwright на сервере не нужен
ap = open(os.path.join(os.path.dirname(__file__), '..', 'system', 'apply.sh'), encoding='utf-8').read()
unit = ap.split('unit tender-radar-kontur.service <<UNIT', 1)[1].split('UNIT', 1)[0]
assert 'User=radar' in unit and 'EnvironmentFile=$ENVF' in unit and '--kontur-sheet' in unit
assert 'OnCalendar=*-*-* 07:50:00 Europe/Moscow' in ap and re.search(r'enable --now [^\n]*tender-radar-kontur\.timer', ap)
assert 'playwright' not in ap.lower()
vs = open(os.path.join(os.path.dirname(__file__), '..', 'system', 'var.sh'), encoding='utf-8').read()
assert re.search(r'RUN_UNITS="[^"]*tender-radar-kontur\.service', vs) and re.search(r'RADAR_TIMERS="[^"]*tender-radar-kontur\.timer', vs)
assert 'playwright' not in open(os.path.join(os.path.dirname(__file__), '..', 'requirements.txt')).read().lower()
# юнита таймера сверки может ещё не быть, когда apply.sh включает таймеры при переносе — запасной список без него
assert ap.count('systemctl enable --now $RADAR_TIMERS || systemctl enable --now $RADAR_TIMERS_CORE') == 4
assert 'RADAR_TIMERS_CORE="tender-radar.timer tender-radar-poll.timer"' in vs
# Ж7: подменный systemctl отказывает на enable со списком, где есть kontur.timer → включается запасной список
import subprocess, tempfile
SYS = os.path.join(os.path.dirname(__file__), '..', 'system')
lines = [l.strip() for l in ap.splitlines() if 'systemctl enable --now $RADAR_TIMERS || systemctl enable --now $RADAR_TIMERS_CORE' in l]
assert len(lines) == 4, lines
plain = next(l for l in lines if l.startswith('{ systemctl enable'))   # строка без trap
logf = tempfile.mktemp()
script = f"""set -euo pipefail
. "{SYS}/var.sh"
systemctl() {{ echo "$*" >> "{logf}"; case "$*" in "enable --now"*tender-radar-kontur.timer*) return 1 ;; esac; return 0; }}
{plain}
RESUME=1
eval "$(printf '%s' '{[l for l in lines if l.startswith('trap')][0].split("'", 1)[1].rsplit("'", 1)[0]}')"
"""
r = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
assert r.returncode == 0, r.stderr
got = open(logf).read().splitlines()
assert got[:2] == ['enable --now tender-radar.timer tender-radar-poll.timer tender-radar-kontur.timer tender-radar-daily.timer',
                   'enable --now tender-radar.timer tender-radar-poll.timer'], got
assert got[2:5] == ['enable --now tender-radar.timer tender-radar-poll.timer tender-radar-kontur.timer tender-radar-daily.timer',
                    'enable --now tender-radar.timer tender-radar-poll.timer', 'start tender-radar-tg.service'], got
os.unlink(logf)

# rekey.py останавливает и таймер, и службу сверки
import importlib.util
spec = importlib.util.spec_from_file_location('rekey', os.path.join(os.path.dirname(__file__), '..', 'rekey.py'))
rk = importlib.util.module_from_spec(spec); spec.loader.exec_module(rk)
assert 'tender-radar-kontur.timer' in rk.TIMERS and 'tender-radar-kontur.service' in rk.RUNS

# radar.gs (проект бота): konturRadarSync_ — закупки радара во «Журнал выгрузки», ошибки — строкой в «Журнал запусков»
import gas_harness as G
AS = os.path.join(os.path.dirname(__file__), '..', 'apps-script')
radar_gs = open(os.path.join(AS, 'radar.gs'), encoding='utf-8').read()
code_gs = open(os.path.join(AS, 'Code.gs'), encoding='utf-8').read()
assert "atHour(8).nearMinute(20)" in radar_gs and 'if (opts && opts.kontur)' in radar_gs
JH = ['Дата выгрузки', 'Номер', 'Наименование', 'Заказчик', 'ЭТП', 'Дата публикации', 'Шаблон радара', 'Ссылка', 'Номер ЕИС']
RH = ['Дата запуска', 'Шаблон', 'Окно с', 'Окно по', 'В Контуре за окно', 'Добавлено', 'Уже были', 'Только в Контуре',
      'Только в радаре', 'Статус', 'Комментарий']
good = {'v': 1, 'updated': '2026-12-20T07:50:00+03:00', 'hours': 48, 'radar': [
    {'number': '32615432123', 'title': 'было', 'template': 'Рамки'},
    {'number': 'TEK-2', 'eis': '0373200012326000123', 'title': '=HYPERLINK("x")', 'customer': '+ООО', 'etp': 'ТЭК-Торг',
     'published': '19.12.2026', 'template': 'Дилерство', 'url': 'u'},
    {'number': '№ 0373200012326000123', 'title': 'дубль по ЕИС'}]}
js = r"""
const NOW=new Date('2026-12-20T05:20:00Z');PROPS.GH_TOKEN='github_pat_'+'A'.repeat(40);
const res={};
const fresh=(old)=>{SSI.sheets.length=0;SSI.formulas.length=0;
  mkSheet('Журнал выгрузки',2,9,old?[__RH__,['x','Рамки']]:[__JH__,['D','32615432123']]);};
fresh(true);NET.code=200;NET.text=__GOOD__;res.notMigrated=konturRadarSync_(SSI,NOW);
fresh(false);NET.code=404;res.nofile=konturRadarSync_(SSI,NOW);
NET.code=200;NET.text='{"v":2,"radar":[]}';res.badv=konturRadarSync_(SSI,NOW);
NET.text='не json';res.notjson=konturRadarSync_(SSI,NOW);
NET.text=JSON.stringify({v:1,updated:'2026-12-18T10:00:00+03:00',radar:[]});res.stale=konturRadarSync_(SSI,NOW);
NET.text='{"v":1,"updated":"2026-12-20T07:50:00+03:00","radar":{}}';res.notarray=konturRadarSync_(SSI,NOW);
NET.text=__GOOD__;res.ok=konturRadarSync_(SSI,NOW);res.again=konturRadarSync_(SSI,NOW);
res.journal=dump('Журнал выгрузки');res.runs=dump('Журнал запусков');res.formulas=SSI.formulas.slice();res.fetched=FETCHED.slice();
LOCK.free=false;res.busy=konturRadarRun_();res.trig1=TRIGGERS.map(t=>[t.fn,t.after]);res.retryId=PROPS.KONTUR_RETRY_ID;
res.busy2=konturRadarRun_();res.trig2=TRIGGERS.map(t=>[t.fn,t.after]);res.runsBusy=dump('Журнал запусков').vals.slice(-2);
// konturRadarRun_ берёт настоящее время (new Date()): файл радара для этого шага — «свежий» относительно него,
// иначе тест падает, когда с фиксированного updated проходит больше 36 ч
NET.text=JSON.stringify(Object.assign(JSON.parse(__GOOD__),{updated:new Date().toISOString()}));
LOCK.free=true;res.free=konturRadarRun_();res.trig3=TRIGGERS.length;res.retryAfter=PROPS.KONTUR_RETRY_ID||'';
Object.assign(out,res);
""".replace('__RH__', json.dumps(RH, ensure_ascii=False)).replace('__JH__', json.dumps(JH, ensure_ascii=False)).replace('__GOOD__', json.dumps(json.dumps(good, ensure_ascii=False), ensure_ascii=False))
res = G.run(radar_gs, js)
if res is None:
    print('SKIP-JS: Chrome не найден — проверка radar.gs и Code.gs пропущена')
else:
    assert 'err' not in res, res['err']
    assert 'не переведена' in res['notMigrated'] and 'нет файла' in res['nofile'], res
    assert 'неверный формат' in res['badv'] and 'неверный формат' in res['notjson'] and 'неверный формат' in res['notarray']
    assert 'старше 36' in res['stale'], res['stale']
    assert res['ok'] == 'добавлено 1 из 3' and res['again'] == 'добавлено 0 из 3', (res['ok'], res['again'])
    jv = res['journal']['vals']
    assert len(jv) == 3 and jv[2][1] == 'TEK-2' and jv[2][8] == '0373200012326000123' and jv[2][0].startswith('D:2026-12-20')
    assert jv[2][2] == '=HYPERLINK("x")' and jv[2][3] == '+ООО' and res['formulas'] == []   # с апострофом — текст, не формула
    assert res['journal']['fmt'][2][1] == '@' and res['journal']['fmt'][2][8] == '@' and res['journal']['maxR'] >= 3
    rv = res['runs']['vals']
    assert rv[0] == RH and [r[9] for r in rv[1:]] == ['ошибка'] * 5 + ['ok', 'ok'], rv  # (первая ошибка — в стёртой таблице)
    assert rv[6][1] == 'Тендерный радар' and rv[6][2:4] == ['18.12.2026', '20.12.2026'] and rv[6][5:7] == [1, 2], rv[6]
    assert all('api.github.com/repos/baapetroek/tender-radar-tg/contents/sheet/kontur-radar.json' in u for u in res['fetched'])
    # «занято» не теряется: строка в «Журнал запусков» и один разовый повтор через 20 минут (прежний удаляется)
    assert res['busy'] == res['busy2'] == 'занято' and res['trig1'] == [['konturRadarSync', 1200000]] == res['trig2'], res
    assert res['retryId'] and all(r[1] == 'Тендерный радар' and r[9] == 'занято' and 'повтор' in r[10] for r in res['runsBusy'])
    assert res['free'].startswith('добавлено') and res['trig3'] == 0 and res['retryAfter'] == '', res
    # загрузчик Code.gs: отдаёт konturRadarSync и говорит setup ставить её триггер; со старым radar.gs — нет
    mini = 'var VERSION="x";function setup(o){SETUP.push(o)}function poll(){}function sheetSync(){}function konturRadarRun_(){return "k"}'
    old = 'var VERSION="o";function setup(o){SETUP.push(o)}function poll(){}function sheetSync(){}'
    js2 = ('NET.text=%s;setup();out.k=konturRadarSync();delete CACHE.radar_src;delete CACHE.radar_src_last;'
           'NET.text=%s;LOGS.length=0;setup();out.logs=LOGS.slice();try{konturRadarSync();out.old="ran"}catch(e){out.old=String(e.message)}out.setup=SETUP;'
           % (json.dumps(mini), json.dumps(old)))
    res2 = G.run(code_gs + '\nvar SETUP = [];', js2)
    assert 'err' not in res2, res2['err']
    assert res2['k'] == 'k' and res2['setup'] == [{'kontur': True}, {'kontur': False}] and 'ещё без сверки' in res2['old'], res2
    assert any('radar.gs без сверки — обновите RADAR_GS_SHA256 и повторите setup' in x for x in res2['logs']), res2['logs']
    assert 'вставляется в редактор при первой установке и при изменении Code.gs' in code_gs
    print('radar.gs в Chrome: konturRadarSync_ — запись без дублей, экранирование, формат @, расширение листа; ошибки — в «Журнал запусков»')
print('ok')
