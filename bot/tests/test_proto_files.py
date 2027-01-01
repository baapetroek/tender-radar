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
notify._TEST_PLAIN_GET = True  # поддельная сессия Sess качает через sess.get (настоящая requests.Session — с закреплением IP)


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

# 19) Б1: адрес, который urlsplit и requests/urllib3 читают по-разному («\», пробелы, управляющие символы) — blocked,
# и напрямую, и в Location; хост для DNS — тот, что увидит requests
import http.server, threading, requests as R
hits = []

class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        hits.append((self.path, self.headers.get('Host')))
        self.send_response(200)
        self.send_header('content-type', 'application/pdf')
        self.end_headers()
        self.wfile.write(PDF)

    def log_message(self, *a):
        pass

srv = http.server.HTTPServer(('127.0.0.1', 0), H)
PORT = srv.server_port
threading.Thread(target=srv.serve_forever, daemon=True).start()
asked = []

def dns19(host, port):
    asked.append(host)
    return {'evil.example': ['93.184.216.34'], 'xn--e1afmkfd.xn--p1ai': ['93.184.216.34']}.get(host) or \
        REAL_RESOLVE(host, port)
notify._resolve = dns19
try:
    rs = R.Session()
    rs.trust_env = False
    bad = f'http://127.0.0.1:{PORT}\\@evil.example/x.pdf'
    assert not notify._safe_url(bad) and notify.fetch(rs, bad) == {'err': 'blocked'} and hits == []
    for u in ('http://evil.example/\tx', 'http://evil.example/\x7f', 'http://evil.example\x00.ru/', 'http://evil.example/\x1f',
              'http://evil.example/a\\b', 'http://evil.example /x', 'http://evil .example/x'):
        assert not notify._safe_url(u), repr(u)
    s = Sess({'https://evil.example/a': Resp(code=302)})
    s.pages['https://evil.example/a'].headers['location'] = bad
    assert notify.fetch(s, 'https://evil.example/a') == {'err': 'blocked'} and s.calls == ['https://evil.example/a'] and hits == []
    # хост requests ≠ хост urlsplit — blocked
    from urllib3.util import parse_url as pu0
    with mock.patch('urllib3.util.parse_url', side_effect=lambda u: pu0(u.replace('evil.example', '127.0.0.1'))):
        assert not notify._safe_url('http://evil.example/x.pdf')
    # кириллический домен: requests переводит в IDNA — совпадает; DNS спрашивается по имени requests
    asked.clear()
    assert notify._safe_url('http://пример.рф/x.pdf') and asked == ['xn--e1afmkfd.xn--p1ai']
    assert notify._safe_url('http://EVIL.example/x.pdf') and notify._safe_url('https://evil.example:443/x.pdf')
finally:
    notify._resolve = lambda host, port: ['93.184.216.34']

# 20) Ж1: соединение — только с проверенным адресом, без повторного DNS (rebinding); Host — по имени; по очереди все адреса
hits.clear()
calls20 = []

def dns20(host, port):
    calls20.append(host)
    return ['127.0.0.2', '127.0.0.1']  # на 127.0.0.2 никто не слушает — следующий адрес
with mock.patch.object(notify, '_resolve', dns20), mock.patch.object(notify, '_bad_ip', lambda a: False):
    rs = R.Session()
    rs.trust_env = False
    rs.headers['X-T'] = '1'
    f = notify.fetch(rs, f'http://pin.invalid:{PORT}/x.pdf')  # .invalid системный DNS не знает: соединение — по проверенному
    assert f.get('data') == PDF and f['name'] == 'x.pdf', f
    assert hits == [('/x.pdf', f'pin.invalid:{PORT}')] and calls20 == ['pin.invalid'], (hits, calls20)
with mock.patch.object(notify, '_resolve', lambda h, p: ['127.0.0.2']), mock.patch.object(notify, '_bad_ip', lambda a: False):
    assert notify.fetch(rs, f'http://pin.invalid:{PORT}/x.pdf') == {'err': 'net'}  # проверенный адрес не отвечает — не идём на другой
srv.shutdown()

# 21) Ж3: срок until — перед каждым шагом переадресации и DNS; тайм-аут запроса — не больше остатка
clock = [1000.0]
class Clock:
    @staticmethod
    def time():
        return clock[0]
tmo, dn = [], []

class S3(Sess):
    def get(self, url, **kw):
        tmo.append(kw.get('timeout'))
        clock[0] += 30
        return super().get(url, **kw)
s = S3({'https://ok.ru/a': Resp(code=302), 'https://ok.ru/b.pdf': Resp(body=PDF)})
s.pages['https://ok.ru/a'].headers['location'] = '/b.pdf'
with mock.patch.object(notify, 'time', Clock), mock.patch.object(notify, '_resolve', lambda h, p: dn.append(h) or ['93.184.216.34']):
    assert notify.fetch(s, 'https://ok.ru/a', until=1020) == {'err': 'net'}
    assert s.calls == ['https://ok.ru/a'] and dn == ['ok.ru'] and tmo == [20], (s.calls, dn, tmo)
    clock[0], tmo[:], dn[:] = 1000.0, [], []
    assert notify.fetch(S3({}), 'https://ok.ru/a', until=999) == {'err': 'net'} and dn == [] and tmo == []
    s.calls.clear()
    assert notify.fetch(s, 'https://ok.ru/a', until=1070).get('data') == PDF and tmo == [60, 40], tmo
    clock[0], tmo[:] = 1000.0, []
    assert notify.fetch(s, 'https://ok.ru/a').get('data') == PDF and tmo == [60, 60]

# 22) Ж4: отключённая площадка — для сайта не сохраняется, но новый протокол приложен к сообщению в Telegram, как раньше
st = B.ProtoStore(new_repo(), PW, SALT)
TP = 'https://www.tender.pro/f/2'
s = Sess({TP: Resp(body=PDF)})
pt = P(TP)
att = B.proto_files({'protocols': [pt]}, [pt], s, st)
assert s.calls == [TP] and att and att[0][1] == PDF and st.n == 0 and 'file' not in pt and 'fileErr' not in pt
s = Sess({TP: Resp(code=500)})
assert B.proto_files({'protocols': [pt]}, [pt], s, st) == [] and 'fileErr' not in pt  # ошибка не пишется: для сайта не качаем
s = Sess({TP: Resp(body=PDF)})
assert B.proto_files({'protocols': [P(TP)]}, [], s, st) == [] and s.calls == []  # прежний — не качается вовсе

# 23) Ж5: файл есть, но не читается (store.load → None) — для Telegram скачивается заново и перезаписывается
repo9 = new_repo()
st = B.ProtoStore(repo9, PW, SALT)
rel = B.proto_path(U1)
os.makedirs(os.path.join(repo9, 'protocols'))
with open(os.path.join(repo9, rel), 'w') as fh:
    fh.write('{"salt": "' + base64.b64encode(SALT).decode() + '", "data": "испорчен"}')
assert st.exists(rel) and st.load(rel) is None
s = Sess({U1: Resp(body=PDF, cd=CD)})
p1 = P(U1)
att = B.proto_files({'protocols': [p1]}, [p1], s, st)
assert s.calls == [U1] and att == [('Протокол №1.pdf', PDF)] and p1['file'] == rel and st.load(rel) == ('Протокол №1.pdf', PDF)
s = Sess({})  # теперь читается — без скачивания
assert B.proto_files({'protocols': [p1]}, [p1], s, st) == [('Протокол №1.pdf', PDF)] and s.calls == []
# прежний протокол (не для Telegram) с таким файлом не перечитывается и не качается
with mock.patch.object(B.ProtoStore, 'load', side_effect=AssertionError('не нужен')):
    assert B.proto_files({'protocols': [p1]}, [], Sess({}), st) == [] and p1['file'] == rel

# 24) Ж6: SVG и после комментария, DOCTYPE, <?xml — в первых 2048 байтах; XML без SVG и не-разметка проходят
for body in (b'<!-- comment --><svg/>', b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN"><svg>',
             b'<!--' + b'x' * 1500 + b'--><svg onload=1>', b'\n\n<?xml version="1.0"?>\n<!-- c -->\n<SVG>'):
    assert notify.fetch(Sess({U1: Resp(body=body, ctype='application/octet-stream')}), U1) == {'err': 'markup'}, body[:30]
assert 'data' in notify.fetch(Sess({U1: Resp(body=b'<?xml version="1.0"?><!-- c --><protocol/>', ctype='application/xml')}), U1)
assert 'data' in notify.fetch(Sess({U1: Resp(body=b'%PDF-1.4 <svg', ctype='application/octet-stream')}), U1)

# 25) Ж2: архив не расшифровался — файл не перезаписывается (и в run не коммитится); прочитался — обновляется
repo10 = new_repo()
arcp = os.path.join(repo10, 'archive.enc.json')
json.dump(crypto.encrypt_obj({'tenders': [{'id': 'a'}]}, 'чужой', SALT), open(arcp, 'w'))
before = open(arcp, 'rb').read()
olds = [{'id': 'z', 'title': 'закрылась', 'deadline': '2099-01-01T00:00:00Z'}]
arc, ok = B.write_archive(repo10, PW, olds, [], 'S1', SALT)
assert not ok and open(arcp, 'rb').read() == before and [t['id'] for t in arc] == ['z']
json.dump(crypto.encrypt_obj({'tenders': [{'id': 'a', 'deadline': '2099-01-02T00:00:00Z'}]}, PW, SALT), open(arcp, 'w'))
arc, ok = B.write_archive(repo10, PW, olds, [], 'S1', SALT)
assert ok and sorted(t['id'] for t in crypto.decrypt_obj(json.load(open(arcp)), PW)['tenders']) == ['a', 'z']
os.remove(arcp)
arc, ok = B.write_archive(repo10, PW, olds, [], 'S1', SALT)  # архива ещё нет — создаётся
assert ok and os.path.exists(arcp)
src = open(B.__file__, encoding='utf-8').read()
assert "files = ['data.enc.json'] + (['archive.enc.json'] if arc_ok else []) + [REQ]" in src

# 26) Ж7: журнал — urllib3 только ошибки (его предупреждения содержат адреса)
logging.getLogger('urllib3').setLevel(logging.NOTSET)
with mock.patch.object(sys, 'argv', ['radar_bot', '--alert', 'x']), mock.patch.object(B.tgbot, 'say', return_value=True), \
        mock.patch('builtins.print'):
    B.main()
assert logging.getLogger('urllib3').level == logging.ERROR

for d in (repo9, repo10):
    shutil.rmtree(d, True)
for d in (repo, repo2, repo3, repo4, repo5, repo6, repo7, repo8, g):
    shutil.rmtree(d, True)
# 27) закрепление IP на настоящей requests.Session: проверка видит внешний адрес, «имя» в адресе ведёт на другой
# (подменённый DNS / rebinding), соединение — только с закреплённым 127.0.0.1. Хост адреса — 127.0.0.2: без закрепления
# requests пошёл бы туда (на приманку) — так тест ловит адаптер, который перестал закреплять IP.
import socket as SK
seen27 = {'pin': [], 'decoy': []}

def H27(tag):
    class _H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen27[tag].append((self.path, self.headers.get('Host')))
            self.send_response(200)
            self.send_header('content-type', 'application/pdf')
            self.send_header('content-length', str(len(PDF)))
            self.end_headers()
            self.wfile.write(PDF)

        def log_message(self, *a):
            pass
    return _H
pin27 = http.server.HTTPServer(('127.0.0.1', 0), H27('pin'))
P27 = pin27.server_port
decoy27 = http.server.HTTPServer(('127.0.0.2', P27), H27('decoy'))
for sv in (pin27, decoy27):
    threading.Thread(target=sv.serve_forever, daemon=True).start()
real_vet = notify._vet

def vet27(url):  # DNS при проверке — внешний адрес (настоящий _bad_ip пропускает); закрепляем 127.0.0.1
    v = real_vet(url)
    if not v:
        return None
    assert v[2] == ['93.184.216.34'], v
    return v[0], v[1], ['127.0.0.1'], v[3]
U27 = f'http://127.0.0.2:{P27}/Протокол итогов.pdf'
rs = R.Session()
rs.trust_env = False
with mock.patch.object(notify, '_TEST_PLAIN_GET', False), mock.patch.object(notify, '_vet', vet27):
    f = notify.fetch(rs, U27)
    assert f.get('data') == PDF and f['name'] == 'Протокол итогов.pdf', f
    assert seen27['decoy'] == [] and seen27['pin'] == [('/%D0%9F%D1%80%D0%BE%D1%82%D0%BE%D0%BA%D0%BE%D0%BB%20%D0%B8%D1%82%D0%BE%D0%B3%D0%BE%D0%B2.pdf',
                                                         f'127.0.0.2:{P27}')], seen27
    # контроль стенда: адаптер без закрепления пошёл бы на приманку — значит, тест выше упал бы
    from requests.adapters import HTTPAdapter
    with mock.patch.object(notify, '_pinned_adapter', lambda ips, deadline=None: HTTPAdapter(max_retries=0)):
        assert notify.fetch(rs, U27).get('data') == PDF and len(seen27['decoy']) == 1 and len(seen27['pin']) == 1, seen27
    # «\» — blocked, запросов нет
    assert notify.fetch(rs, f'http://127.0.0.2:{P27}/a\\b.pdf') == {'err': 'blocked'} and len(seen27['pin']) == 1

# 28) пробел и кириллица в адресе (и в Location): кодируются в %XX, как раньше делал requests; файл скачивается
s = Sess({'https://ok.ru/files/%D0%9F%D1%80%D0%BE%D1%82%D0%BE%D0%BA%D0%BE%D0%BB%20%D0%B8%D1%82%D0%BE%D0%B3%D0%BE%D0%B2.pdf': Resp(body=PDF)})
f = notify.fetch(s, 'https://ok.ru/files/Протокол итогов.pdf')
assert f.get('data') == PDF and f['name'] == 'Протокол итогов.pdf', f
s.pages['https://ok.ru/a'] = Resp(code=302)
s.pages['https://ok.ru/a'].headers['location'] = '/files/Протокол итогов.pdf'.encode().decode('latin-1')  # как читает requests
assert notify.fetch(s, 'https://ok.ru/a').get('data') == PDF
assert notify.fetch(Sess({}), 'https://ok.ru/files/a\\b.pdf') == {'err': 'blocked'}
assert notify._safe_url('https://ok.ru/files/Протокол итогов.pdf') and notify._safe_url('http://пример.рф/a b')

# 29) тайм-аут соединения на каждый адрес — по остатку до until; срок вышел — 'net'
clock = [1000.0]
tmo29 = []
import urllib3.util.connection as UC
real_cc = UC.create_connection

def cc29(addr, timeout=None, *a, **kw):
    tmo29.append((addr[0], timeout))
    if addr[0] != '127.0.0.1':
        clock[0] += step29[0]
        raise OSError('нет ответа')
    return real_cc(addr, timeout, *a, **kw)
with mock.patch.object(notify, 'time', Clock), mock.patch.object(UC, 'create_connection', cc29), \
        mock.patch.object(notify, '_TEST_PLAIN_GET', False), \
        mock.patch.object(notify, '_resolve', lambda h, p: ['192.0.2.1', '192.0.2.2', '127.0.0.1']), \
        mock.patch.object(notify, '_bad_ip', lambda a: False):
    step29 = [4]
    assert notify.fetch(rs, f'http://pin.invalid:{P27}/x.pdf', until=1010).get('data') == PDF
    assert tmo29 == [('192.0.2.1', 10), ('192.0.2.2', 6), ('127.0.0.1', 2)], tmo29
    clock[0], tmo29[:], step29[0] = 1000.0, [], 6
    assert notify.fetch(rs, f'http://pin.invalid:{P27}/x.pdf', until=1010) == {'err': 'net'}
    assert tmo29 == [('192.0.2.1', 10), ('192.0.2.2', 4)], tmo29  # на 127.0.0.1 срока не осталось — не соединяемся
pin27.shutdown()
decoy27.shutdown()

# 30) urljoin бросил исключение — ответ переадресации закрыт, ошибка 'net'
closed30 = []

class Resp30(Resp):
    def close(self):
        closed30.append(1)
r30 = Resp30(code=302)
r30.headers['location'] = 'http://[bad/'
assert notify.fetch(Sess({'https://ok.ru/a': r30}), 'https://ok.ru/a') == {'err': 'net'} and closed30 == [1]

# 31) без флага _TEST_PLAIN_GET не requests.Session не качает в обход закрепления — 'net', запросов нет
s = Sess({U1: Resp(body=PDF)})
with mock.patch.object(notify, '_TEST_PLAIN_GET', False):
    assert notify.fetch(s, U1) == {'err': 'net'} and s.calls == []

# 32) архив не расшифровался — в журнале число закупок, не попавших в архив (без id)
cap = Cap()
B.log.addHandler(cap)
try:
    repo11 = new_repo()
    json.dump(crypto.encrypt_obj({'tenders': []}, 'чужой', SALT), open(os.path.join(repo11, 'archive.enc.json'), 'w'))
    olds2 = olds + [{'id': 'секрет-id-2', 'deadline': '2099-01-01T00:00:00Z'}]
    B.write_archive(repo11, PW, olds2, [], 'S1', SALT)
finally:
    B.log.removeHandler(cap)
    shutil.rmtree(repo11, True)
msg = [m for m in cap.msgs if 'не расшифровался' in m]
assert msg and msg[0].endswith('не попали в архив закупок: 2') and 'секрет-id-2' not in msg[0] and "'z'" not in msg[0], cap.msgs

# 33) давно закрытая закупка (старше TRACK_DAYS) с протоколом без файла: раньше пропускалась навсегда — теперь докачка по прежним ссылкам
import datetime
NOW = datetime.datetime(2026, 12, 22, 12, 0, tzinfo=datetime.timezone.utc)
old_t = {'id': 'x', 'platform': 'ЕИС', 'deadline': '2026-08-01T10:00:00Z'}
r_nofile = {'checkedAt': '2026-08-05T00:00:00Z', 'sentAt': 'S0', 'sentUrls': [U1], 'protocols': [P(U1)]}
assert B.result_plan(old_t, r_nofile, NOW) == 'files'
assert B.result_plan(old_t, {**r_nofile, 'protocols': [P(U1, file='protocols/' + 'a' * 20 + '.enc.json')]}, NOW) == 'old'
assert B.result_plan(old_t, {**r_nofile, 'protocols': [P(U1, fileErr='size')]}, NOW) == 'old'
assert B.result_plan(old_t, {**r_nofile, 'protocols': [P(U1, fileErr='html', fileTries=4)]}, NOW) == 'old'
assert B.result_plan(old_t, {}, NOW) == 'old'
assert B.result_plan({**old_t, 'deadline': '2026-12-01T00:00:00Z'}, r_nofile, NOW) == 'full'
future = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30)).strftime('%Y-%m-%dT%H:%M:%SZ')  # «открыта» считается по настоящему времени
assert B.result_plan({**old_t, 'deadline': future}, r_nofile, NOW) == 'open'
assert B.result_plan({**old_t, 'deadline': None}, r_nofile, NOW) == 'open'
assert B.result_plan({**old_t, 'deadline': '2026-12-01T00:00:00Z'}, {**r_nofile, 'checkedAt': '2026-12-22T10:00:00Z'}, NOW) == 'recent'
with mock.patch.object(B.S, 'DISABLED', {'ЕИС'}):
    assert B.result_plan(old_t, r_nofile, NOW) == 'off'
# докачка действительно сохраняет файл и не шлёт в Telegram повторно
repo33 = new_repo()
try:
    st33 = B.proto_store(repo33, PW)
    s33 = Sess({U1: Resp(body=PDF, cd=CD)})
    t33 = dict(old_t)
    with mock.patch.object(notify, 'configured', return_value=True), mock.patch.object(notify, 'send') as snd:
        assert not B.apply_result(t33, r_nofile, {'stage': '', 'protocols': r_nofile['protocols']}, s33, st33, 'S9')
    assert not snd.called and s33.calls == [U1]
    p33 = t33['result']['protocols'][0]
    assert p33['file'] == B.proto_path(U1) and p33['size'] == len(PDF) and os.path.exists(os.path.join(repo33, p33['file']))
finally:
    shutil.rmtree(repo33, True)

# 34) ссылка протокола ведёт на страницу ЕИС: вложения (223-ФЗ и 44-ФЗ) находятся, скачиваются, сохраняются; не ЕИС — не разбирается
from radar import sources as SRC
B.PROTO_PAGE_PAUSE = 0
E = 'https://zakupki.gov.ru'
H223 = ('<a href="/223/purchase/public/download/download.html?id=777">Протокол итогов.pdf</a>'
        '<a href="/epz/order/notice/notice223/common-info.html?id=1">карточка</a>')
H44 = ('<a href="https://zakupki.gov.ru/44fz/filestore/public/1.0/download/priz/file.html?uid=ABC">Протокол №1.docx</a>'
       '<a href="//evil.example/44fz/filestore/public/1.0/download/priz/file.html?uid=X">чужой</a>')
HTAB = '<a href="/epz/order/notice/ea20/view/protocol-info.html?regNumber=5">Протокол подведения итогов</a>'
assert [f['url'] for f in SRC.eis_files(H223, E + '/p')] == [E + '/223/purchase/public/download/download.html?id=777']
assert [f['url'] for f in SRC.eis_files(H44, E + '/p')] == [E + '/44fz/filestore/public/1.0/download/priz/file.html?uid=ABC']
assert SRC.eis_files(H223, 'https://other.ru/p') == []  # страница не ЕИС
assert SRC.eis_protocol_pages(HTAB, E + '/tab') == [E + '/epz/order/notice/ea20/view/protocol-info.html?regNumber=5']
assert SRC.eis_protocol_pages(HTAB, 'https://other.ru/tab') == []


def run34(pages_html, url, files, n_pages_max=None):
    repo = new_repo()
    try:
        st = B.proto_store(repo, PW)
        pg = {u: Resp(body=PDF, cd=CD) for u in files}
        pg.update({u: Resp(body=h.encode(), ctype='text/html; charset=utf-8') for u, h in pages_html.items()})
        s34 = Sess(pg)
        t34 = {'id': 'y'}
        before = dict(B.EIS_STATS)
        with mock.patch.object(notify, 'configured', return_value=False):
            B.apply_result(t34, {'sentAt': 'S0', 'sentUrls': [url], 'protocols': [P(url)]}, {'protocols': [P(url)]}, s34, st, 'S1')
        return t34['result'], s34.calls, before, repo
    finally:
        shutil.rmtree(repo, True)


PG = E + '/epz/order/notice/notice223/protocols.html?id=1'
res, got, before, _ = run34({PG: H223}, PG, [E + '/223/purchase/public/download/download.html?id=777'])
ps = res['protocols']
assert got == [PG, E + '/223/purchase/public/download/download.html?id=777'] and ps[0]['expanded'] and not ps[0].get('fileErr') and ps[0]['url'] == PG
assert len(ps) == 2 and ps[1]['parent'] == PG and ps[1]['file'] == B.proto_path(ps[1]['url']) and ps[1]['name'] == 'Протокол итогов.pdf'
assert res['sentUrls'] == sorted([PG, ps[1]['url']])  # вложение отдельно в Telegram не уйдёт
assert B.EIS_STATS['pages'] == before['pages'] + 1 and B.EIS_STATS['files'] == before['files'] + 1
# 44-ФЗ
F44 = E + '/44fz/filestore/public/1.0/download/priz/file.html?uid=ABC'
res, got, _, _ = run34({PG: H44}, PG, [F44])
assert [p.get('file') and 1 for p in res['protocols']] == [None, 1]
# вкладка «Протоколы»: на 1 уровень вглубь (всего не больше 3 страниц)
SUB = E + '/epz/order/notice/ea20/view/protocol-info.html?regNumber=5'
res, got, _, _ = run34({PG: HTAB, SUB: H44}, PG, [F44])
assert got == [PG, SUB, F44] and res['protocols'][1]['url'] == F44 and res['protocols'][1].get('file')
res, got, _, _ = run34({PG: HTAB, SUB: HTAB.replace('5', '6')}, PG, [])
assert len(got) <= 3 + 1 and len(res['protocols']) == 1 and res['protocols'][0]['fileErr'] == 'html'
# не ЕИС: страница не разбирается, ошибка html как раньше
OTH = 'https://other.example.ru/proto'
res, got, _, _ = run34({OTH: H223}, OTH, [])
assert got == [OTH] and res['protocols'][0]['fileErr'] == 'html' and len(res['protocols']) == 1

# 35) страница через notify.fetch: редирект на чужой хост не загружается, лимит размера, срок
R302 = Resp(code=302); R302.headers['location'] = 'https://evil.example.ru/p'
s35 = Sess({PG: R302, 'https://evil.example.ru/p': Resp(body=b'<html>' + H223.encode(), ctype='text/html')})
assert notify.fetch(s35, PG, want_html=True, host_ok=SRC.is_eis_url) == {'err': 'blocked'} and s35.calls == [PG]
assert 'html' in notify.fetch(Sess({PG: Resp(body=H223.encode(), ctype='text/html')}), PG, want_html=True, host_ok=SRC.is_eis_url)
big = Resp(body=b'<html>' + b'x' * (notify.HTML_MAX + 10), ctype='text/html')
assert notify.fetch(Sess({PG: big}), PG, want_html=True) == {'err': 'size'}
assert notify.fetch(Sess({PG: Resp(body=H223.encode(), ctype='text/html')}), PG) == {'err': 'html'}  # без want_html — как раньше
assert notify.fetch(Sess({PG: Resp(body=H223.encode(), ctype='text/html')}), PG, want_html=True, html_ok=lambda u: False) == {'err': 'blocked'}
# eis_expand: срок вышел — страницы не запрашиваются; страница-ответ редиректом на чужой хост не разбирается
s35b = Sess({PG: Resp(body=H223.encode(), ctype='text/html')})
assert B.eis_expand(s35b, PG, [3], deadline=time.time() - 1) == [] and s35b.calls == []
s35c = Sess({PG: R302})
assert B.eis_expand(s35c, PG, [3]) == [] and s35c.calls == [PG]
# вложения с parent не считаются новыми для Telegram
tt = {'id': 'z'}
with mock.patch.object(notify, 'configured', return_value=True), mock.patch.object(notify, 'send') as snd:
    B.apply_result(tt, {'sentAt': 'S0', 'sentUrls': [PG], 'protocols': [P(PG, expanded=True), P(U1, parent=PG)]},
                   {'protocols': [P(PG)]}, Sess({}), None, 'S2')
assert not snd.called

print('test_proto_files: OK')
