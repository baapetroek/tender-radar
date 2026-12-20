"""Файлы протоколов отслеживаемых закупок для сайта: скачивание, сохранение protocols/<hash>.enc.json (формат и соль),
докачка прежних без повторной отправки в Telegram, без повторного скачивания, лимиты, ошибки, отключённые площадки, чистка."""
import base64, json, os, shutil, sys, tempfile, time
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
os.environ['RADAR_BASE'] = tempfile.mkdtemp()
from radar import crypto, notify
import radar_bot as B

crypto.ITER = 1000  # быстрые тесты; формат тот же
PW = 'пароль-сайта-тест'
SALT = os.urandom(16)
PDF = b'%PDF-1.4 protocol ' + os.urandom(300)
REAL_RESOLVE = notify._resolve
notify._resolve = lambda host, port: ['93.184.216.34']  # без DNS: фиктивные адреса тестов — «внешние»


class Resp:
    def __init__(self, code=200, body=b'', ctype='application/pdf', cd='', clen=None):
        self.status_code, self.body = code, body
        self.headers = {'content-type': ctype, **({'content-disposition': cd} if cd else {}),
                        **({'content-length': str(clen)} if clen is not None else {})}

    def iter_content(self, n):
        for i in range(0, len(self.body), n):
            yield self.body[i:i + n]

    def close(self):
        pass


class Sess:
    """Поддельная сессия: адрес → ответ; считает запросы."""

    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, **kw):
        self.calls.append(url)
        r = self.pages.get(url)
        if r is None:
            raise ConnectionError('нет сети')
        return r


def new_repo():
    d = tempfile.mkdtemp()
    with open(os.path.join(d, 'data.enc.json'), 'w') as fh:
        json.dump(crypto.encrypt_obj({'tenders': []}, PW, SALT), fh)
    return d


def P(url, **kw):
    return {'name': 'Протокол', 'url': url, 'date': '', 'final': False, **kw}


U1, U2, U3 = 'https://zakupki.gov.ru/f?id=1', 'https://zakupki.gov.ru/f?id=2', 'https://zakupki.gov.ru/f?id=3'
CD = "attachment; filename*=UTF-8''%D0%9F%D1%80%D0%BE%D1%82%D0%BE%D0%BA%D0%BE%D0%BB%20%E2%84%961.pdf"

# 0) путь: protocols/<sha256(url)[:20]>.enc.json
import hashlib
assert B.proto_path(U1) == 'protocols/' + hashlib.sha256(U1.encode()).hexdigest()[:20] + '.enc.json'

# 1) fetch: имя из filename*, тип; html, 4xx, размер (по заголовку и по факту), страница входа под видом файла, сеть
s = Sess({U1: Resp(body=PDF, cd=CD), U2: Resp(body=b'<html>login</html>', ctype='text/html'), U3: Resp(code=404)})
f = notify.fetch(s, U1)
assert f['name'] == 'Протокол №1.pdf' and f['type'] == 'application/pdf' and f['data'] == PDF, f.get('name')
assert notify.fetch(s, U2) == {'err': 'html'}
assert notify.fetch(s, U3) == {'err': 'http'}
assert notify.fetch(Sess({U1: Resp(body=PDF)}), U1, max_bytes=100) == {'err': 'size'}
assert notify.fetch(Sess({U1: Resp(body=b'x', clen=10 ** 9)}), U1) == {'err': 'size'}
assert notify.fetch(Sess({U1: Resp(body=b'  <!DOCTYPE html><p>', ctype='application/octet-stream')}), U1) == {'err': 'html'}
assert notify.fetch(Sess({}), U1) == {'err': 'net'}
# имя UTF-8 без filename* (requests отдаёт его как latin-1) и путь в имени
cd2 = 'attachment; filename="' + 'итоги.docx'.encode('utf-8').decode('latin-1') + '"'
assert notify.fetch(Sess({U1: Resp(body=PDF, cd=cd2)}), U1)['name'] == 'итоги.docx'
assert notify.fetch(Sess({U1: Resp(body=PDF, cd='attachment; filename="..\\\\..\\\\x.pdf"')}), U1)['name'] == 'x.pdf'
assert notify._download(Sess({U1: Resp(body=PDF, cd=CD)}), U1) == ('Протокол №1.pdf', PDF)  # прежний интерфейс

# 2) новая закупка с протоколом: файл сохранён, формат и соль; расшифровка → исходные байты; вложение для Telegram — те же байты
repo = new_repo()
store = B.ProtoStore(repo, PW, SALT)
s = Sess({U1: Resp(body=PDF, cd=CD)})
t = {'id': 'eis-1', 'title': 'Поставка', 'number': '0123', 'platform': 'ЕИС'}
sent_files = []
with mock.patch.object(notify, 'configured', return_value=True), \
        mock.patch.object(notify, 'send', side_effect=lambda t, r, sess, protos=None, head='', files=None: sent_files.append((protos, files)) or True):
    ok = B.apply_result(t, {}, {'stage': 'Завершена', 'protocols': [P(U1, final=True)]}, s, store, 'S1')
assert ok and s.calls == [U1], s.calls
rel = B.proto_path(U1)
p = t['result']['protocols'][0]
assert p['file'] == rel and p['size'] == len(PDF) and 'fileErr' not in p, p
E = json.load(open(os.path.join(repo, rel)))
assert base64.b64decode(E['salt']) == SALT and E['salt'] == json.load(open(os.path.join(repo, 'data.enc.json')))['salt']
o = crypto.decrypt_obj(E, PW)
assert set(o) == {'name', 'type', 'b64'} and o['name'] == 'Протокол №1.pdf' and o['type'] == 'application/pdf'
assert base64.b64decode(o['b64']) == PDF
assert store.files == [rel] and store.n == 1 and store.bytes == len(PDF)
assert sent_files == [([p], [('Протокол №1.pdf', PDF)])], 'в Telegram — уже скачанный файл'
assert t['result']['sentUrls'] == [U1]
assert not [x for x in os.listdir(os.path.join(repo, 'protocols')) if x.endswith('.tmp')]

# 3) notify.send с готовыми файлами не скачивает второй раз
with mock.patch.object(notify, 'tg_ready', return_value=True), mock.patch.dict(os.environ, {'TELEGRAM_CHAT_ID': '-1'}), \
        mock.patch.object(notify, 'tg_call') as call, mock.patch.object(notify, 'tg_document') as doc:
    s3 = Sess({})
    assert notify.send(t, t['result'], s3, protos=[p], files=[('a.pdf', PDF)])
    assert s3.calls == [] and doc.call_args[0][1:] == ('a.pdf', PDF)
    assert notify.send(t, t['result'], Sess({U1: Resp(body=PDF)}), protos=[p])  # без files — как раньше, качает сам

# 4) следующая проверка: появился второй протокол — в Telegram только он; первый не качается повторно (файл есть)
r_prev = t['result']
s = Sess({U1: Resp(body=PDF), U2: Resp(body=b'DOCX' * 50, ctype='application/octet-stream', cd='attachment; filename="r.docx"')})
sent_files.clear()
with mock.patch.object(notify, 'configured', return_value=True), \
        mock.patch.object(notify, 'send', side_effect=lambda t, r, sess, protos=None, head='', files=None: sent_files.append((protos, files)) or True):
    B.apply_result(t, r_prev, {'protocols': [P(U1, final=True), P(U2)]}, s, store, 'S2')  # свежий список — без file
assert s.calls == [U2], s.calls
assert [x['url'] for x in sent_files[0][0]] == [U2] and sent_files[0][1] == [('r.docx', b'DOCX' * 50)]
ps = {x['url']: x for x in t['result']['protocols']}
assert ps[U1]['file'] == rel and ps[U1]['size'] == len(PDF) and ps[U2]['file'] == B.proto_path(U2)
assert t['result']['sentUrls'] == [U1, U2]

# 5) протоколы, отправленные раньше (до файлов на сайте), — докачиваются без повторной отправки
repo2 = new_repo()
store2 = B.ProtoStore(repo2, PW, SALT)
old = {'sentAt': 'S0', 'sentUrls': [U1, U2], 'protocols': [P(U1), P(U2)]}
t2 = {'id': 'eis-2', 'result': old}
s = Sess({U1: Resp(body=PDF), U2: Resp(body=PDF + b'2')})
with mock.patch.object(notify, 'configured', return_value=True), mock.patch.object(notify, 'send') as snd:
    assert not B.apply_result(t2, old, {'protocols': [P(U1), P(U2)]}, s, store2, 'S3')
    snd.assert_not_called()
assert sorted(s.calls) == [U1, U2] and all(x.get('file') for x in t2['result']['protocols'])
# проверка итогов не удалась (сеть) — прежний список, файлы не теряются и не качаются снова
s = Sess({})
B.apply_result(t2, t2['result'], {'stage': '', 'protocols': t2['result']['protocols']}, s, store2, 'S4')
assert s.calls == [] and all(x.get('file') for x in t2['result']['protocols'])
# протокол пропал со страницы площадки — со скачанным файлом остаётся в списке
B.apply_result(t2, t2['result'], {'protocols': [P(U1)]}, s, store2, 'S5')
assert [x['url'] for x in t2['result']['protocols']] == [U1, U2] and s.calls == []

# 6) ошибки: html — без файла, попытки считаются, после PROTO_TRIES не качаем; слишком большой — больше не пробуем;
#    403 (временная) — повтор при каждой проверке ещё PROTO_RETRY_DAYS с первой ошибки, потом стоп; отправка в Telegram проходит
repo3 = new_repo()
store3 = B.ProtoStore(repo3, PW, SALT)
U4 = 'https://zakupki.gov.ru/f?id=4'
t3 = {'id': 'eis-3'}
pages = {U1: Resp(body=b'<html>', ctype='text/html'), U3: Resp(code=403), U4: Resp(body=b'x' * 500)}
with mock.patch.object(B, 'PROTO_MAX', 100), mock.patch.object(notify, 'configured', return_value=True), \
        mock.patch.object(notify, 'send', return_value=True) as snd:
    s = Sess(pages)
    assert B.apply_result(t3, {}, {'protocols': [P(U1), P(U3), P(U4)]}, s, store3, '2026-12-01T00:00:00Z')
    ps = {x['url']: x for x in t3['result']['protocols']}
    assert (ps[U1]['fileErr'], ps[U3]['fileErr'], ps[U4]['fileErr']) == ('html', 'http', 'size'), ps
    assert all('file' not in x and x['fileTries'] == 1 for x in ps.values())
    assert ps[U3]['fileErrAt'] == '2026-12-01T00:00:00Z' and 'fileErrAt' not in ps[U1] and 'fileErrAt' not in ps[U4]
    assert snd.call_args.kwargs['files'] == [], 'html и 403 не уходят вложением'
    for i in range(B.PROTO_TRIES + 2):  # следующие проверки (в прогоне — не чаще RECHECK_HOURS), все в пределах 7 дней
        s = Sess(pages)
        B.apply_result(t3, t3['result'], {'protocols': [P(U1), P(U3), P(U4)]}, s, store3, '2026-12-0%dT00:00:00Z' % (i + 2))
        assert U4 not in s.calls, 'слишком большой — повторно не качаем'
        assert U3 in s.calls, '403 — временная ошибка: повтор, хотя попыток больше PROTO_TRIES'
    ps = {x['url']: x for x in t3['result']['protocols']}
    assert ps[U1]['fileTries'] == B.PROTO_TRIES and s.calls == [U3], (ps, s.calls)
    assert ps[U3]['fileErrAt'] == '2026-12-01T00:00:00Z', 'время первой ошибки не сдвигается'
    s = Sess(pages)  # 7 дней с первой ошибки прошли — стоп
    B.apply_result(t3, t3['result'], {'protocols': [P(U1), P(U3), P(U4)]}, s, store3, '2026-12-08T00:00:01Z')
    assert s.calls == [], s.calls
    # временная ошибка прошла — файл сохранён, отметки об ошибке сняты
    pages_ok = {**pages, U3: Resp(body=b'%PDF-1')}  # меньше PROTO_MAX (100) в этом блоке
    t3b = {'id': 'eis-3b'}
    st3b = B.ProtoStore(new_repo(), PW, SALT)
    B.apply_result(t3b, {}, {'protocols': [P(U3)]}, Sess(pages), st3b, '2026-12-01T00:00:00Z')
    B.apply_result(t3b, t3b['result'], {'protocols': [P(U3)]}, Sess(pages_ok), st3b, '2026-12-03T00:00:00Z')
    p3 = t3b['result']['protocols'][0]
    assert p3.get('file') and not {'fileErr', 'fileTries', 'fileErrAt'} & set(p3), p3
    assert not os.path.isdir(os.path.join(repo3, 'protocols')) or not os.listdir(os.path.join(repo3, 'protocols'))
    # файл 10–19 МБ: в Telegram уходит (как раньше), на сайт не сохраняется
    t4 = {'id': 'eis-4'}
    s = Sess({U4: Resp(body=b'x' * 500)})
    B.apply_result(t4, {}, {'protocols': [P(U4)]}, s, store3, 'S1')
    assert snd.call_args.kwargs['files'] == [('protocol.pdf', b'x' * 500)] and s.calls == [U4]
    assert t4['result']['protocols'][0]['fileErr'] == 'size' and 'file' not in t4['result']['protocols'][0]

# 6б) proto_retry: виды ошибок; старые записи (fileTries 4 от 403 до исправления, без fileErrAt) снова качаются;
#     смена вида ошибки — попытки заново
R = B.proto_retry
assert R({}) and not R({'fileErr': 'size'}) and not R({'fileErr': 'blocked'})
assert R({'fileErr': 'html', 'fileTries': 3}) and not R({'fileErr': 'html', 'fileTries': 4}) and not R({'fileErr': 'markup', 'fileTries': 4})
assert R({'fileErr': 'http', 'fileTries': 4}) and R({'fileErr': 'net', 'fileTries': 99, 'fileErrAt': '2026-12-01T00:00:00Z'}, '2026-12-07T23:00:00Z')
assert not R({'fileErr': 'net', 'fileErrAt': '2026-12-01T00:00:00Z'}, '2026-12-08T00:00:00Z')
pp = {'url': U1, 'fileErr': 'http', 'fileTries': 9, 'fileErrAt': '2026-12-01T00:00:00Z'}
B.proto_files({'protocols': [pp]}, [], Sess({U1: Resp(body=b'<html>', ctype='text/html')}), B.ProtoStore(new_repo(), PW, SALT),
              now='2026-12-02T00:00:00Z')
assert pp['fileErr'] == 'html' and pp['fileTries'] == 1 and 'fileErrAt' not in pp, pp

# 6в) журнал: ни адресов протоколов, ни номеров закупок — только счётчики по видам ошибок (журнал публикуется открыто)
import logging
class Cap(logging.Handler):
    def __init__(self):
        super().__init__()
        self.msgs = []
    def emit(self, rec):
        self.msgs.append(rec.getMessage())
cap = Cap()
logging.getLogger('radar').addHandler(cap)
logging.getLogger('radar').setLevel(logging.DEBUG)
stats = {}
SECRET_ID, SECRET_U = 'eis-СЕКРЕТ-777', 'https://zakupki.gov.ru/secret-proto?id=777'
pg = {SECRET_U: Resp(code=403), U2: Resp(body=b'<svg onload=x>', ctype='image/svg+xml')}
with mock.patch.object(notify, 'configured', return_value=False):
    B.apply_result({'id': SECRET_ID}, {}, {'protocols': [P(SECRET_U), P(U2)]}, Sess(pg), B.ProtoStore(new_repo(), PW, SALT),
                   '2026-12-01T00:00:00Z', stats=stats)
    with mock.patch.object(B, 'proto_files', side_effect=RuntimeError(SECRET_U)):
        B.apply_result({'id': SECRET_ID}, {}, {'protocols': [P(SECRET_U)]}, Sess(pg), None, 'S1', stats=stats)
with mock.patch.object(notify, 'tg_ready', return_value=True), mock.patch.dict(os.environ, {'TELEGRAM_CHAT_ID': '-1'}), \
        mock.patch.object(notify, 'tg_call'), mock.patch.object(notify, 'tg_document', side_effect=OSError(SECRET_U)):
    notify.send({'id': SECRET_ID, 'title': 'x'}, {}, Sess({}), protos=[P(SECRET_U)], files=[('секрет-протокол.pdf', PDF)])
with mock.patch.object(notify, 'tg_ready', return_value=True), mock.patch.dict(os.environ, {'TELEGRAM_CHAT_ID': '-1'}), \
        mock.patch.object(notify, 'tg_call', side_effect=OSError(SECRET_U)):
    notify.send({'id': SECRET_ID, 'title': 'x'}, {}, Sess({}), protos=[P(SECRET_U)], files=[])
assert stats == {'http': 1, 'markup': 1, 'exc:RuntimeError': 1}, stats
assert B.proto_stats_text(stats) == 'exc:RuntimeError 1, http 1, markup 1'
logged = '\n'.join(cap.msgs)
assert cap.msgs and 'secret' not in logged and 'СЕКРЕТ' not in logged and 'секрет' not in logged and 'zakupki' not in logged, logged
logging.getLogger('radar').removeHandler(cap)
src = open(B.__file__, encoding='utf-8').read()  # прежние строки журнала с адресом и номером закупки не вернулись
for bad in ("url[:120]", "log.warning('Итоги %s", "'Файлы протоколов %s"):
    assert bad not in src, bad

# 7) лимиты: на закупку — PROTO_PER_TENDER за прогон; за прогон — PROTO_RUN_FILES и PROTO_RUN_BYTES; срок прогона
urls = ['https://zakupki.gov.ru/f?id=1%d' % i for i in range(7)]
pages = {u: Resp(body=PDF) for u in urls}
repo4 = new_repo()
store4 = B.ProtoStore(repo4, PW, SALT)
t5 = {'id': 'eis-5'}
old = {'sentAt': 'S0', 'sentUrls': urls, 'protocols': [P(u) for u in urls]}
s = Sess(pages)
B.apply_result(t5, old, {'protocols': [P(u) for u in urls]}, s, store4, 'S1')
assert len(s.calls) == B.PROTO_PER_TENDER == 4 and store4.n == 4
s = Sess(pages)
B.apply_result(t5, t5['result'], {'protocols': [P(u) for u in urls]}, s, store4, 'S2')  # следующий прогон — остальные
assert len(s.calls) == 3 and all(x.get('file') for x in t5['result']['protocols'])
with mock.patch.object(B, 'PROTO_RUN_FILES', 2):
    st = B.ProtoStore(new_repo(), PW, SALT)
    s = Sess(pages)
    B.apply_result({'id': 'x'}, old, {'protocols': [P(u) for u in urls]}, s, st, 'S1')
    assert st.n == 2 and len(s.calls) == 2
with mock.patch.object(B, 'PROTO_RUN_BYTES', len(PDF) * 2 + 10):
    st = B.ProtoStore(new_repo(), PW, SALT)
    s = Sess(pages)
    B.apply_result({'id': 'x'}, old, {'protocols': [P(u) for u in urls]}, s, st, 'S1')
    assert st.n == 2 and st.bytes == len(PDF) * 2, (st.n, st.bytes)
st = B.ProtoStore(new_repo(), PW, SALT)
s = Sess(pages)
with mock.patch.object(notify, 'configured', return_value=True), mock.patch.object(notify, 'send', return_value=True) as snd:
    B.apply_result({'id': 'y'}, {}, {'protocols': [P(u) for u in urls]}, s, st, 'S1', deadline=time.time() - 1)
    assert st.n == 0 and s.calls == urls[:2], 'после срока прогона — только два файла для Telegram, как раньше'
    assert len(snd.call_args.kwargs['files']) == 2

# 8) отключённая площадка: файлы с её адресов не качаются
assert B.proto_host_off('https://www.tender.pro/api/file/1') and B.proto_host_off('https://tender.pro/x')
assert not B.proto_host_off('https://zakupki.gov.ru/x') and not B.proto_host_off('https://nottender.pro/x')
st = B.ProtoStore(new_repo(), PW, SALT)
s = Sess({'https://www.tender.pro/f/1': Resp(body=PDF)})
old = {'sentAt': 'S0', 'sentUrls': ['https://www.tender.pro/f/1'], 'protocols': [P('https://www.tender.pro/f/1')]}
B.apply_result({'id': 'tp-1'}, old, {'protocols': [P('https://www.tender.pro/f/1')]}, s, st, 'S1')
assert s.calls == [] and st.n == 0

# 9) файл на другой соли (после смены пароля без перешифровки) — считается отсутствующим и качается заново
repo5 = new_repo()
os.makedirs(os.path.join(repo5, 'protocols'))
with open(os.path.join(repo5, B.proto_path(U1)), 'w') as fh:
    json.dump(crypto.encrypt_obj({'name': 'a', 'type': 'x', 'b64': ''}, PW, os.urandom(16)), fh)
st = B.ProtoStore(repo5, PW, SALT)
assert not st.exists(B.proto_path(U1))
s = Sess({U1: Resp(body=PDF)})
B.apply_result({'id': 'z'}, {'sentAt': 'S0', 'protocols': [P(U1, file=B.proto_path(U1))]}, {'protocols': [P(U1)]}, s, st, 'S1')
assert s.calls == [U1] and st.exists(B.proto_path(U1))
# повторная отправка (Telegram не прошёл в прошлый раз): файл берётся из сохранённого, без скачивания
s = Sess({})
with mock.patch.object(notify, 'configured', return_value=True), mock.patch.object(notify, 'send', return_value=True) as snd:
    B.apply_result({'id': 'z'}, {'protocols': [P(U1, file=B.proto_path(U1))]}, {'protocols': [P(U1)]}, s, st, 'S2')
    assert s.calls == [] and snd.call_args.kwargs['files'] == [('protocol.pdf', PDF)]

# 10) без соли данных (нет data.enc.json) — файлы не сохраняются, отправка как раньше
s = Sess({U1: Resp(body=PDF)})
with mock.patch.object(notify, 'configured', return_value=True), mock.patch.object(notify, 'send', return_value=True) as snd:
    tt = {'id': 'n'}
    B.apply_result(tt, {}, {'protocols': [P(U1)]}, s, None, 'S1')
    assert s.calls == [U1] and snd.call_args.kwargs['files'] == [('protocol.pdf', PDF)] and 'file' not in tt['result']['protocols'][0]

# 11) сбой сохранения не ломает отправку
s = Sess({U2: Resp(body=PDF)})
with mock.patch.object(B, 'proto_files', side_effect=RuntimeError('x')), mock.patch.object(notify, 'configured', return_value=True), \
        mock.patch.object(notify, 'send', return_value=True) as snd:
    assert B.apply_result({'id': 'q'}, {}, {'protocols': [P(U2)]}, s, store, 'S1')
    assert snd.call_args.kwargs['files'] is None  # notify.send скачает сам, как раньше

# 12) чистка: удаляются только файлы, на которые не ссылаются ни данные, ни архив
repo6 = new_repo()
os.makedirs(os.path.join(repo6, 'protocols'))
for name in ('a' * 20, 'b' * 20, 'c' * 20):
    open(os.path.join(repo6, 'protocols', name + '.enc.json'), 'w').write('{}')
open(os.path.join(repo6, 'protocols', 'd' * 20 + '.enc.json.tmp'), 'w').write('{}')
tenders = [{'id': '1', 'result': {'protocols': [{'url': U1, 'file': 'protocols/' + 'a' * 20 + '.enc.json'}, {'url': U2}]}}, {'id': '2'}]
arc = [{'id': '3', 'result': {'protocols': [{'url': U3, 'file': 'protocols/' + 'b' * 20 + '.enc.json'}]}}]
refs = B.proto_refs(tenders, arc)
assert refs == {'protocols/' + 'a' * 20 + '.enc.json', 'protocols/' + 'b' * 20 + '.enc.json'}
gone = B.proto_cleanup(repo6, refs)
assert gone == ['protocols/' + 'c' * 20 + '.enc.json', 'protocols/' + 'd' * 20 + '.enc.json.tmp'], gone
assert sorted(os.listdir(os.path.join(repo6, 'protocols'))) == ['a' * 20 + '.enc.json', 'b' * 20 + '.enc.json']
assert B.proto_cleanup(new_repo(), set()) == []

# 13) push удаляет файл из репозитория (git rm) и добавляет новый
import subprocess
g = tempfile.mkdtemp()
subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', os.path.join(g, 'o.git')], check=True)
w = os.path.join(g, 'w')
subprocess.run(['git', 'clone', '-q', os.path.join(g, 'o.git'), w], check=True, capture_output=True)
os.makedirs(os.path.join(w, 'protocols'))
open(os.path.join(w, 'protocols', 'old.enc.json'), 'w').write('{}')
open(os.path.join(w, 'data.enc.json'), 'w').write('{}')
B.push(w, ['data.enc.json', 'protocols/old.enc.json'], 'init')
os.remove(os.path.join(w, 'protocols', 'old.enc.json'))
open(os.path.join(w, 'protocols', 'new.enc.json'), 'w').write('{"n":1}')
B.push(w, ['protocols/new.enc.json', 'protocols/old.enc.json'], 'upd')
tree = subprocess.run(['git', '-C', w, 'ls-tree', '-r', '--name-only', 'origin/main'], capture_output=True, text=True).stdout.split()
assert tree == ['data.enc.json', 'protocols/new.enc.json'], tree
# 14) SVG/XML (скрипт выполнился бы в браузере) — 'markup': по типу и по содержимому (после пробелов и BOM)
for ct in ('image/svg+xml', 'image/svg+xml; charset=utf-8'):
    assert notify.fetch(Sess({U1: Resp(body=b'<x/>', ctype=ct)}), U1) == {'err': 'markup'}, ct
assert notify.fetch(Sess({U1: Resp(body=b'<x/>', ctype='application/xhtml+xml')}), U1)['err'] == 'html'
for body in (b'  \n<?xml version="1.0"?><svg/>', b'<SVG onload="alert(1)">', b'\xef\xbb\xbf <svg>'):
    assert notify.fetch(Sess({U1: Resp(body=body, ctype='application/octet-stream')}), U1) == {'err': 'markup'}, body
# XML-протокол ЕИС (не SVG) сохраняется: на сайте файл только скачивается (octet-stream)
for ct in ('text/xml', 'application/xml'):
    assert 'err' not in notify.fetch(Sess({U1: Resp(body=b'<?xml version="1.0"?><protocol/>', ctype=ct)}), U1), ct
assert notify.fetch(Sess({U1: Resp(body=b'\xef\xbb\xbf<html>', ctype='application/pdf')}), U1) == {'err': 'html'}
assert 'data' in notify.fetch(Sess({U1: Resp(body=b'PK\x03\x04<svg', ctype='application/octet-stream')}), U1)

# 15) внутренние адреса: только http/https; все адреса хоста — внешние; каждый шаг переадресации проверяется; без DNS — 'net'
DNS = {'ok.ru': ['93.184.216.34'], 'local.ru': ['127.0.0.1'], 'lan.ru': ['10.1.2.3'], 'meta.ru': ['169.254.169.254'],
       'mix.ru': ['93.184.216.34', '192.168.0.1'], 'v6.ru': ['::1'], 'map.ru': ['::ffff:127.0.0.1'], 'mc.ru': ['224.0.0.1'],
       'zero.ru': ['0.0.0.0'], 'res.ru': ['240.0.0.1'], 'cg.ru': ['100.64.0.1'], 'v6ok.ru': ['2a00:1450:4010:c05::64'],
       'ula.ru': ['fd00::1'], 'll6.ru': ['fe80::1%eth0']}

def fake_dns(host, port):
    try:
        return [str(__import__('ipaddress').ip_address(host))]  # адрес-литерал — как getaddrinfo
    except ValueError:
        pass
    if host not in DNS:
        raise OSError('нет DNS')
    return DNS[host]
notify._resolve = fake_dns
try:
    assert notify._safe_url('https://ok.ru/f') and notify._safe_url('http://v6ok.ru:8080/f')
    for h in ('local.ru', 'lan.ru', 'meta.ru', 'mix.ru', 'v6.ru', 'map.ru', 'mc.ru', 'zero.ru', 'res.ru', 'cg.ru', 'ula.ru', 'll6.ru'):
        assert not notify._safe_url('https://' + h + '/f'), h
        assert notify.fetch(Sess({'https://' + h + '/f': Resp(body=PDF)}), 'https://' + h + '/f') == {'err': 'blocked'}, h
    for u in ('ftp://ok.ru/f', 'file:///etc/passwd', 'gopher://ok.ru/', 'https:///f', 'https://[::1/f'):
        assert not notify._safe_url(u), u
    s = Sess({'http://ok.ru/f': Resp(body=PDF)})
    assert notify.fetch(Sess({}), 'https://nodns.ru/f') == {'err': 'net'}, 'сбой DNS — временная ошибка'
    # переадресация: на внутренний адрес — blocked (второй запрос не делается); на внешний — файл; петля — http
    s = Sess({'https://ok.ru/a': Resp(code=302, ctype='', cd='') , 'http://127.0.0.1/x': Resp(body=PDF)})
    s.pages['https://ok.ru/a'].headers['location'] = 'http://127.0.0.1/x'
    assert notify.fetch(s, 'https://ok.ru/a') == {'err': 'blocked'} and s.calls == ['https://ok.ru/a']
    s.pages['https://ok.ru/a'].headers['location'] = 'https://local.ru/x'
    assert notify.fetch(s, 'https://ok.ru/a') == {'err': 'blocked'}
    s = Sess({'https://ok.ru/a': Resp(code=301), 'https://ok.ru/b.pdf': Resp(body=PDF)})
    s.pages['https://ok.ru/a'].headers['location'] = '/b.pdf'
    f = notify.fetch(s, 'https://ok.ru/a')
    assert f.get('data') == PDF and f['name'] == 'b.pdf' and s.calls == ['https://ok.ru/a', 'https://ok.ru/b.pdf'], (f, s.calls)
    s = Sess({'https://ok.ru/a': Resp(code=302)})
    s.pages['https://ok.ru/a'].headers['location'] = 'https://ok.ru/a'
    assert notify.fetch(s, 'https://ok.ru/a') == {'err': 'http'} and len(s.calls) == notify.REDIRECTS + 1
    # requests сам не переходит: allow_redirects=False передаётся в каждый запрос
    kws = []
    class S2(Sess):
        def get(self, url, **kw):
            kws.append(kw.get('allow_redirects'))
            return super().get(url, **kw)
    notify.fetch(S2({'https://ok.ru/b.pdf': Resp(body=PDF)}), 'https://ok.ru/b.pdf')
    assert kws == [False]
    # в роботе: 'blocked' — сразу стоп, без повторов
    pb = {'url': 'https://local.ru/f'}
    st = B.ProtoStore(new_repo(), PW, SALT)
    B.proto_files({'protocols': [pb]}, [], Sess({}), st, now='2026-12-01T00:00:00Z')
    assert pb['fileErr'] == 'blocked' and not B.proto_retry(pb)
    # не http(s) — не качается вовсе
    s = Sess({})
    pj = {'url': 'javascript:alert(1)'}
    B.proto_files({'protocols': [pj, {'url': 'httpx://ok.ru/f'}]}, [pj], s, st)
    assert s.calls == [] and 'fileErr' not in pj
    # настоящий резолвер: localhost — blocked
    notify._resolve = REAL_RESOLVE
    assert not notify._safe_url('http://localhost:8080/x') and not notify._safe_url('http://127.0.0.1/x')
finally:
    notify._resolve = lambda host, port: ['93.184.216.34']

# 16) имя файла: символы смены направления текста и прочие Cf/Cc удаляются
for bad in ('\u202e', '\u200e', '\u200f', '\u202a', '\u202b', '\u202c', '\u202d', '\u2066', '\u2067', '\u2068', '\u2069',
            '\u200b', '\ufeff', '\u00ad', '\x7f', '\x00', '\x1b'):
    cdb = "attachment; filename*=UTF-8''" + __import__('urllib.parse').parse.quote('протокол' + bad + 'fdp.exe')
    nm = notify.fetch(Sess({U1: Resp(body=PDF, cd=cdb)}), U1)['name']
    assert nm == 'протоколfdp.exe', (bad, nm)

# 17) --dry-run: хранилища нет, файлы не качаются (и notify.send не качает сам: files=[]), в рабочую копию ничего не пишется
repo7 = new_repo()
assert B.proto_store(repo7, PW, dry_run=True) is None and isinstance(B.proto_store(repo7, PW), B.ProtoStore)
assert B.proto_store(tempfile.mkdtemp(), PW) is None  # нет data.enc.json — нет соли
s = Sess({U1: Resp(body=PDF)})
with mock.patch.object(notify, 'configured', return_value=True), mock.patch.object(notify, 'send', return_value=True) as snd:
    t7 = {'id': 'd'}
    B.apply_result(t7, {}, {'protocols': [P(U1)]}, s, B.proto_store(repo7, PW, dry_run=True), 'S1', fetch=False)
    assert s.calls == [] and snd.call_args.kwargs['files'] == [] and 'fileErr' not in t7['result']['protocols'][0]
assert sorted(os.listdir(repo7)) == ['data.enc.json']

# 18) архив не расшифровался — чистка protocols/ не запускается (файлы закупок архива не удаляются)
repo8 = new_repo()
subprocess.run(['git', 'init', '-q', repo8], check=True)
os.makedirs(os.path.join(repo8, 'protocols'))
keep = 'protocols/' + 'e' * 20 + '.enc.json'
open(os.path.join(repo8, keep), 'w').write('{}')
arcp = os.path.join(repo8, 'archive.enc.json')
json.dump(crypto.encrypt_obj({'tenders': [{'id': 'a'}]}, 'чужой', SALT), open(arcp, 'w'))
assert B.read_archive(arcp, PW) == ([], False)
assert B.read_archive(os.path.join(repo8, 'нет.enc.json'), PW) == ([], True)
json.dump(crypto.encrypt_obj({'tenders': [{'id': 'a'}]}, PW, SALT), open(os.path.join(repo8, 'ok.enc.json'), 'w'))
assert B.read_archive(os.path.join(repo8, 'ok.enc.json'), PW) == ([{'id': 'a'}], True)
assert B.proto_commit_files(repo8, None, [], [], False) == [] and os.path.exists(os.path.join(repo8, keep))
assert B.proto_commit_files(repo8, None, [], [], True) == [keep] and not os.path.exists(os.path.join(repo8, keep))

for d in (repo, repo2, repo3, repo4, repo5, repo6, repo7, repo8, g):
    shutil.rmtree(d, True)
print('test_proto_files: OK')
