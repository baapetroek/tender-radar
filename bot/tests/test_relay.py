"""Ретранслятор записей сайта (#26).
Один тестовый вектор проверяется в трёх реализациях: Python (сервер), JS сайта (index.html, блок /*relay-core*/)
и JS скрипта Google (radar.gs, блок /*relay-verify*/ — чистые функции; сервисы Google подменены: HMAC-SHA256 на
чистом JS, байты со знаком, как в Utilities). JS прогоняется в Chrome без окна (/usr/bin/google-chrome);
нет Chrome — JS-часть пропускается с сообщением. Дальше: отказы, содержимое, конфликт, очередь site/."""
import base64, hashlib, http.server, json, math, os, queue, re, shutil, subprocess, sys, tempfile, threading, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import requests
from radar import tgbot, notify
from radar.crypto import encrypt_obj

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, '..', '..', 'index.html')
RADAR_GS = os.path.join(HERE, '..', 'apps-script', 'radar.gs')

# ---- тестовый вектор (зафиксирован; менять только вместе с алгоритмом на сайте, в скрипте Google и на сервере)
PW, SALT = 'Тест-пароль 1', bytes(range(16))
DATA = '{"a":"Пометки ✓"}'.encode()
REQ = {'v': 1, 'id': '0123456789abcdef0123456789abcdef', 'ts': 1766000000, 'path': 'state.enc.json',
       'content': base64.b64encode(DATA).decode(), 'baseSha': None, 'message': 'Пометки закупок «тест»'}
REQ2 = {**REQ, 'message': 'x\x7f\ud800y😀'}  # DEL, одиночный суррогат и символ вне BMP
KEY_B64 = 'HkCHS8+vzFMUsnXwJSayZ0l7fXUQ+jtGhKsx+mNA72M='
SIG = 'BijUfK+tnP9Pp9paNjR+BgJ2mgrJAV6SkT3+veqQceY='
SIG2 = 'ipn012MKtBBq1SVb27P/KytRNKWkCN6vnmdq/ETmbrk='
CANON = ('{"baseSha":null,"content":"eyJhIjoi0J/QvtC80LXRgtC60Lgg4pyTIn0=","id":"0123456789abcdef0123456789abcdef",'
         '"message":"\\u041f\\u043e\\u043c\\u0435\\u0442\\u043a\\u0438 \\u0437\\u0430\\u043a\\u0443\\u043f\\u043e\\u043a '
         '\\u00ab\\u0442\\u0435\\u0441\\u0442\\u00bb","path":"state.enc.json","ts":1766000000,"v":1}')
BLOB_SHA = 'b5609e3a878cf629449920a02ea020371044b9e0'  # git hash-object для DATA

key = tgbot.relay_key(PW, SALT)
assert base64.b64encode(key).decode() == KEY_B64
assert tgbot.relay_canon(REQ).decode() == CANON
assert tgbot.relay_sign(key, REQ) == SIG
assert tgbot.relay_sign(key, REQ2) == SIG2  # раньше: UnicodeEncodeError на \ud800
assert '\\u007f' in tgbot.relay_canon(REQ2).decode()  # DEL экранируется, как в JS
assert hashlib.sha1(b'blob %d\0' % len(DATA) + DATA).hexdigest() == BLOB_SHA
print('Python: ключ, канонический JSON и подписи совпадают с вектором (в том числе с одиночным суррогатом)')


# ---- JS: сайт и скрипт Google
def sha_consts():
    def icbrt(n):
        x = int(round(n ** (1 / 3)))
        while x ** 3 > n:
            x -= 1
        while (x + 1) ** 3 <= n:
            x += 1
        return x
    ps, n = [], 2
    while len(ps) < 64:
        if all(n % p for p in ps):
            ps.append(n)
        n += 1
    return [icbrt(p << 96) & 0xffffffff for p in ps], [math.isqrt(p << 64) & 0xffffffff for p in ps[:8]]


GAS_SHIM = '''
const SK=%s,SH=%s,rr=(x,n)=>(x>>>n|x<<(32-n))>>>0;
function sha256b(m){const H=SH.slice(),w=[...m,0x80];while(w.length%%64!==56)w.push(0);const bl=m.length*8;for(let i=7;i>=0;i--)w.push(Math.floor(bl/2**(8*i))&255);
 for(let o=0;o<w.length;o+=64){const W=[];for(let i=0;i<16;i++)W[i]=(w[o+4*i]<<24|w[o+4*i+1]<<16|w[o+4*i+2]<<8|w[o+4*i+3])>>>0;
  for(let i=16;i<64;i++){const a=W[i-15],b=W[i-2];W[i]=(W[i-16]+((rr(a,7)^rr(a,18)^(a>>>3))>>>0)+W[i-7]+((rr(b,17)^rr(b,19)^(b>>>10))>>>0))>>>0}
  let[a,b,c,d,e,f,g,h]=H;
  for(let i=0;i<64;i++){const t1=(h+((rr(e,6)^rr(e,11)^rr(e,25))>>>0)+(((e&f)^(~e&g))>>>0)+SK[i]+W[i])>>>0,t2=(((rr(a,2)^rr(a,13)^rr(a,22))>>>0)+(((a&b)^(a&c)^(b&c))>>>0))>>>0;h=g;g=f;f=e;e=(d+t1)>>>0;d=c;c=b;b=a;a=(t1+t2)>>>0}
  [a,b,c,d,e,f,g,h].forEach((x,i)=>H[i]=(H[i]+x)>>>0)}
 return H.flatMap(x=>[x>>>24,x>>>16&255,x>>>8&255,x&255])}
const us=b=>b.map(x=>(x+256)%%256),sg=b=>b.map(x=>x>127?x-256:x); // Utilities работает с байтами со знаком
function hmacb(v,k){k=k.slice();while(k.length<64)k.push(0);return sha256b([...k.map(x=>x^0x5c),...sha256b([...k.map(x=>x^0x36),...v])])}
const U={bytes:s=>sg([...new TextEncoder().encode(s)]),hmac:(v,k)=>sg(hmacb(us(v),us(k))),b64:b=>btoa(String.fromCharCode(...us(b)))};
'''


def chrome_eval(chrome, page):
    """Открыть страницу в Chrome без окна и вернуть JSON, который она отправит POST-ом на /r."""
    q = queue.Queue()

    class Hd(http.server.BaseHTTPRequestHandler):
        def do_GET(s):
            s.send_response(200); s.send_header('Content-Type', 'text/html; charset=utf-8'); s.end_headers(); s.wfile.write(page.encode())

        def do_POST(s):
            q.put(s.rfile.read(int(s.headers['Content-Length'])).decode()); s.send_response(204); s.end_headers()

        def log_message(*a):
            pass
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Hd)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    prof = tempfile.mkdtemp()
    p = subprocess.Popen([chrome, '--headless=new', '--disable-gpu', '--no-sandbox', '--no-first-run', '--user-data-dir=' + prof,
                          f'http://127.0.0.1:{srv.server_port}/'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        res = json.loads(q.get(timeout=90))
    finally:
        p.kill(); p.wait(); srv.shutdown(); shutil.rmtree(prof, ignore_errors=True)
    return res


def run_js():
    chrome = shutil.which('google-chrome') or ('/usr/bin/google-chrome' if os.path.exists('/usr/bin/google-chrome') else None)
    if not chrome:
        print('JS: Chrome не найден — проверка JS пропущена (вектор проверен только на Python)')
        return
    core = re.search(r'/\*relay-core\*/(.*?)/\*/relay-core\*/', open(INDEX, encoding='utf-8').read(), re.S)
    gas = re.search(r'/\*relay-verify\*/(.*?)/\*/relay-verify\*/', open(RADAR_GS, encoding='utf-8').read(), re.S)
    assert core and gas, 'нет блоков /*relay-core*/ или /*relay-verify*/'
    K, H = sha_consts()
    kb = list(key)
    r1, r2 = json.dumps(REQ), json.dumps(REQ2)  # \\ud800 попадает в JS как одиночный суррогат
    page = ('<!DOCTYPE html><meta charset="utf-8"><script>' + core[1] + '\n' + gas[1] + '\n' + GAS_SHIM % (json.dumps(K), json.dumps(H)) +
            ';(async()=>{const out={};try{'
            f'const k=await relayDerive({json.dumps(PW)},{json.dumps(base64.b64encode(SALT).decode())});'
            'out.raw=btoa(String.fromCharCode(...new Uint8Array(await crypto.subtle.exportKey("raw",k))));'
            f'const q1={r1},q2={r2};out.canon=relayCanon(q1);out.gcanon=relayCanon_(q1);out.gcanon2=relayCanon_(q2);out.canon2=relayCanon(q2);'
            'out.sig=await relaySign(k,q1);out.sig2=await relaySign(k,q2);out.sigx=await relaySign(k,{...q1,sig:"x"});'
            f'const kb=sg({json.dumps(kb)});'
            'out.gv1=relayVerify_({...q1,sig:out.sig},kb,U);out.gv2=relayVerify_({...q2,sig:out.sig2},kb,U);'
            'out.gbad=relayVerify_({...q1,sig:out.sig,message:"подмена"},kb,U);out.gsig=U.b64(U.hmac(U.bytes(out.gcanon),kb));'
            'out.gcheck=relayCheck_({...q1,sig:out.sig},q1.ts);out.gstale=relayCheck_({...q1,sig:out.sig},q1.ts+1801);'
            'out.gpaths=["vault.enc.json","vault-access.json","inbox/x","files.enc.json","index.html","requests/x.json"].map(p=>relayCheck_({...q1,path:p,sig:out.sig},q1.ts));'
            'out.gok=["templates.enc.json","requests/run.json","requests/find.json"].map(p=>relayCheck_({...q1,path:p,sig:out.sig},q1.ts));'
            f'out.sha=await blobSha(new TextEncoder().encode({json.dumps(DATA.decode())}))'
            '}catch(e){out.err=String(e.stack||e)}await fetch("/r",{method:"POST",body:JSON.stringify(out)})})();</script>')
    res = chrome_eval(chrome, page)
    assert 'err' not in res, res.get('err')
    assert res['canon'] == CANON and res['gcanon'] == CANON, res['canon']
    assert res['canon2'] == res['gcanon2'] == tgbot.relay_canon(REQ2).decode(), (res['canon2'], tgbot.relay_canon(REQ2))
    assert res['raw'] == KEY_B64, res
    assert res['sig'] == SIG and res['sigx'] == SIG and res['sig2'] == SIG2, res
    assert res['gsig'] == SIG and res['gv1'] is True and res['gv2'] is True and res['gbad'] is False, res
    assert res['gcheck'] == '' and res['gstale'] == 'bad', res
    assert res['gpaths'] == ['bad'] * 6 and res['gok'] == [''] * 3, res
    assert res['sha'] == BLOB_SHA, res
    print('JS: сайт (index.html) и скрипт Google (radar.gs) в Chrome — канонический JSON, ключ, подписи и sha совпадают с Python;'
          ' скрипт Google отклоняет подмену, устаревший ts и пути вне белого списка')
    run_loader_js(chrome)


LOADER_MOCK = '''
const STATUS=[],LOGS=[],CACHE={},PROPS={},NET={code:200,text:""};
const Utilities={DigestAlgorithm:{SHA_256:1},Charset:{UTF_8:1},computeDigest:(a,s)=>sg(sha256b([...new TextEncoder().encode(s)]))};
const CacheService={getScriptCache:()=>({get:k=>k in CACHE?CACHE[k]:null,put:(k,v)=>{CACHE[k]=v},remove:k=>{delete CACHE[k]}})};
const PropertiesService={getScriptProperties:()=>({getProperty:k=>PROPS[k]||null})};
const UrlFetchApp={fetch:()=>({getResponseCode:()=>NET.code,getContentText:()=>NET.text})};
const Logger={log:s=>LOGS.push(s)};
const ContentService={createTextOutput:s=>({setMimeType:()=>s})},LockService={},DriveApp={},SpreadsheetApp={},ScriptApp={};
'''


def run_loader_js(chrome):
    """Загрузчик Code.gs: проверка SHA-256 кода radar.gs против свойства RADAR_GS_SHA256 (сервисы Google подменены)."""
    code = open(os.path.join(HERE, '..', 'apps-script', 'Code.gs'), encoding='utf-8').read()
    mk = lambda v: 'var VERSION="%s";function setup(){}function poll(){}function sheetSync(){}function doPost(){return "%s"}function status_(f,e){STATUS.push([f,e===undefined?null:e])}' % (v, v)
    old, new = mk('old'), mk('new')
    h = lambda s: hashlib.sha256(s.encode()).hexdigest()
    K, H = sha_consts()
    page = ('<!DOCTYPE html><meta charset="utf-8"><script>' + GAS_SHIM % (json.dumps(K), json.dumps(H)) + LOADER_MOCK + code +
            ';(()=>{const out={};const reset=()=>{for(const k in CACHE)delete CACHE[k];STATUS.length=0};try{'
            f'const OLD={json.dumps(old)},NEW={json.dumps(new)};'
            'const W=()=>CACHE.gs_warn||"";'
            'reset();NET.text=OLD;let m=load_();load_();load_();out.t1=[m.VERSION,STATUS.slice(),W()];'  # переходный режим: статус раз в час
            f'PROPS.RADAR_GS_SHA256="{h(old).upper()} ";delete CACHE.radar_src;STATUS.length=0;m=load_();out.t2=[m.VERSION,STATUS.slice(),!!CACHE.radar_src_last,W()];'
            'delete CACHE.radar_src;STATUS.length=0;NET.text=NEW;m=load_();out.t3=[m.VERSION,STATUS.slice(),m.doPost(),W()];'
            f'PROPS.RADAR_GS_SHA256="{h(new)}";delete CACHE.radar_src;STATUS.length=0;m=load_();out.t4=[m.VERSION,STATUS.slice(),W()];'
            f'reset();PROPS.RADAR_GS_SHA256="{h(old)}";NET.text=NEW;try{{load_();out.t5="ran"}}catch(e){{out.t5=String(e.message)}}'
            'reset();NET.code=500;try{load_();out.t6="ran"}catch(e){out.t6=String(e.message)}'
            '}catch(e){out.err=String(e.stack||e)}fetch("/r",{method:"POST",body:JSON.stringify(out)})})();</script>')
    res = chrome_eval(chrome, page)
    assert 'err' not in res, res.get('err')
    # предупреждение — поле gsWarn (кэш gs_warn), status.json пишется принудительно не чаще раза в час, LAST_ERROR не трогается
    assert res['t1'][0] == 'old' and res['t1'][1] == [[True, None]] and 'RADAR_GS_SHA256 не задан' in res['t1'][2], res['t1']
    assert res['t2'] == ['old', [], True, ''], res['t2']  # хеш совпал (регистр и пробелы не важны), предупреждение снято
    assert res['t3'][:3] == ['old', [[True, None]], 'old'] and 'не совпадает с утверждённым' in res['t3'][3], res['t3']
    assert res['t4'] == ['new', [], ''], res['t4']
    assert 'не совпадает' in res['t5'] and 'остановлен' in res['t5'], res['t5']
    assert 'Не удалось загрузить' in res['t6'], res['t6']
    print('Загрузчик Code.gs: без RADAR_GS_SHA256 — предупреждение; хеш не совпал — прежняя версия и предупреждение;'
          ' прежней нет — не выполняет; совпал — новая версия')


run_js()

# ---- проверки запроса на сервере
NOW = 1766000100


def signed(k=key, **kw):
    r = {**REQ, **kw}
    r.pop('sig', None)
    r['sig'] = tgbot.relay_sign(k, r)
    return r


ok = signed()
assert tgbot.relay_check(ok, key, [], NOW) is None
assert tgbot.relay_check(signed(message='x\ud800y'), key, [], NOW) is None
assert tgbot.relay_check({**ok, 'sig': SIG[:-2] + 'A='}, key, [], NOW) == (None, 'подпись')
assert tgbot.relay_check({**ok, 'sig': 'ж\ud800'}, key, [], NOW) == (None, 'подпись')
assert tgbot.relay_check({**ok, 'message': 'подмена'}, key, [], NOW) == (None, 'подпись')
assert tgbot.relay_check(ok, tgbot.relay_key('другой пароль', SALT), [], NOW) == (None, 'подпись')
assert tgbot.relay_check(ok, key, [], REQ['ts'] + 1801) == ('stale', 'устарел')
assert tgbot.relay_check(ok, key, [], REQ['ts'] - 1801) == ('stale', 'устарел')
assert tgbot.relay_check(ok, key, [], REQ['ts'] + 1700) is None  # простой сервера до 30 минут — допустимо
assert tgbot.relay_check(ok, key, [REQ['id']], NOW) == (None, 'повтор')
for bad in ('index.html', 'bot/radar/tgbot.py', 'data.enc.json', 'vault.enc.json', 'vault-access.json', 'files.enc.json',
            'inbox/x', 'requests/x.json', 'requests/../index.html', 'state.enc.json\n', 'relay-status.json'):
    assert tgbot.relay_check(signed(path=bad), key, [], NOW) == ('path', 'путь не разрешён'), bad
for good in ('templates.enc.json', 'requests/find.json', 'requests/run.json'):
    assert tgbot.relay_check(signed(path=good), key, [], NOW) is None, good
assert tgbot.relay_check(signed(content='***'), key, [], NOW)[0] == 'content'
assert tgbot.relay_check(signed(ts=True), key, [], NOW) == (None, 'формат')
assert tgbot.relay_check(signed(baseSha='zz'), key, [], NOW) == (None, 'формат')
assert tgbot.relay_check({k: v for k, v in ok.items() if k != 'message'}, key, [], NOW) == (None, 'формат')
assert tgbot.relay_check({**ok, 'extra': 1}, key, [], NOW) == (None, 'формат')
assert tgbot.relay_check(None, key, [], NOW) == (None, 'формат')
print('Проверки: неверная подпись, старый ts (±30 мин), повтор id, путь вне белого списка (в т. ч. vault) — отказ')

# ---- содержимое *.enc.json и requests/*.json
IT = 600000
ST = json.dumps(encrypt_obj({'v': 1, 'items': {}}, PW, SALT)).encode()
TPL = json.dumps(encrypt_obj({'templates': [{'id': 't1'}]}, PW, SALT)).encode()


def content_err(path, data, pw=PW, salt=SALT, it=IT):
    try:
        tgbot.relay_content_ok(path, data, pw, salt, it)
        return None
    except tgbot.RelayReject as e:
        assert e.st == 'content'
        return e.why


assert content_err('state.enc.json', ST) is None and content_err('templates.enc.json', TPL) is None
assert content_err('requests/find.json', b'{"numbers":["1"]}') is None
assert content_err('state.enc.json', ST, salt=bytes(16)) == 'соль не та, что у data.enc.json'
assert content_err('state.enc.json', json.dumps(encrypt_obj({'v': 1}, 'чужой', SALT)).encode()) == 'не расшифровывается паролем сайта'
assert content_err('templates.enc.json', ST) == 'схема'  # нет списка templates
assert content_err('state.enc.json', json.dumps(encrypt_obj([1], PW, SALT)).encode()) == 'схема'
assert content_err('state.enc.json', json.dumps({**json.loads(ST), 'x': 1}).encode()) == 'поля шифрования'
assert content_err('state.enc.json', json.dumps({**json.loads(ST), 'iter': 1000}).encode()) == 'поля шифрования'
assert content_err('state.enc.json', b'x' * (256 * 1024 + 1)) == 'больше 256 КБ'
assert content_err('requests/run.json', b'{"a":"' + b'x' * 16384 + b'"}') == 'больше 16 КБ'
assert content_err('requests/run.json', b'[1]') == 'не объект'
assert content_err('requests/run.json', b'nope') == 'не JSON'
print('Содержимое: поля, соль, расшифровка паролем сайта, схема и размер проверяются')

# ---- запись: baseSha
repo, puts = {}, []


class Resp:
    def __init__(self, code, j=None, headers=None, content=None):
        self.status_code, self._j, self.headers = code, j, headers or {}
        self.text = json.dumps(j) if j is not None else ''
        self.content = content if content is not None else self.text.encode()

    def json(self):
        return self._j

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


def blob(d):
    return hashlib.sha1(b'blob %d\0' % len(d) + d).hexdigest()


def fake_get(path):
    return repo.get(path, (None, None))


def fake_put(path, data, sha, msg):
    if repo.get(path, (None, None))[1] != sha:
        return Resp(409, {})
    repo[path] = (data, blob(data))
    puts.append((path, msg))
    return Resp(201, {'content': {'sha': blob(data)}})


tgbot.gh_get, tgbot.gh_put = fake_get, fake_put
repo['state.enc.json'] = (b'{"old":1}', 'a' * 40)
repo['requests/run.json'] = (b'{"old":1}', 'b' * 40)
assert tgbot.relay_apply(signed(baseSha='c' * 40)) == {'ok': False, 'st': 'conflict', 'sha': 'a' * 40} and not puts
assert tgbot.relay_apply(signed(baseSha=None)) == {'ok': False, 'st': 'conflict', 'sha': 'a' * 40} and not puts  # null, а файл есть
r = tgbot.relay_apply(signed(baseSha='a' * 40))
assert r == {'ok': True, 'st': 'saved', 'sha': BLOB_SHA} and repo['state.enc.json'][0] == DATA, r
assert puts[-1][1].startswith('Сайт: Пометки закупок')
assert tgbot.relay_apply(signed(baseSha=None, path='templates.enc.json'))['st'] == 'saved'  # null, файла ещё нет
assert tgbot.relay_apply(signed(baseSha=None, path='requests/run.json', content=base64.b64encode(b'{"by":"site"}').decode()))['ok']
assert repo['requests/run.json'][0] == b'{"by":"site"}'  # requests/*.json — поверх любой версии
print('Запись: верный baseSha — сохранено; чужой или null при существующем файле — конфликт; null для requests и нового файла — запись')

# ---- очередь site/ целиком
os.environ['RADAR_PASSWORD'] = PW
os.environ['TG_REPO'] = 'x/tender-radar-tg'
tg, deleted, rate_left, fail = {}, [], [5000], set()


def reset(salt=SALT):
    repo.clear(); tg.clear(); deleted.clear(); fail.clear()
    repo['data.enc.json'] = (json.dumps({'salt': base64.b64encode(salt).decode(), 'iter': IT}).encode(), 'd' * 40)
    tgbot._RELAY.update(salt=None, iter=None, key=None, at=0.0, etag=None, pub=None, pause=0.0, tries={}, writes=[])
    tg['site/.keep'] = b'\n'


def fake_gh(method, path, raw=False, headers_extra=None, **kw):
    if path in fail and method == 'GET':
        raise requests.ConnectionError('нет связи')
    if method == 'GET' and path == 'site':
        return Resp(200, [{'name': p.split('/', 1)[1], 'sha': 's' + p[-8:], 'type': 'file'} for p in sorted(tg) if p.startswith('site/')],
                    headers={'X-RateLimit-Remaining': str(rate_left[0]), 'ETag': 'e%d' % len(tg)})
    if method == 'GET':
        if path not in tg:
            return Resp(404, {})
        return Resp(200, {'sha': 'k' * 40, 'content': base64.b64encode(tg[path]).decode()}, content=tg[path])
    if method == 'PUT':
        tg[path] = base64.b64decode(kw['json']['content'])
        return Resp(201, {})
    if method == 'DELETE':
        deleted.append(path); tg.pop(path, None)
        return Resp(200, {})
    raise AssertionError(method)


notify._gh = fake_gh
base = tempfile.mkdtemp()
seen_f = os.path.join(base, 'relay-seen.json')


def queue_put(req, ms=None, raw=None):
    ms = ms or int(time.time() * 1000) + len(tg)
    name = f'site/{ms}-{req["id"] if isinstance(req, dict) else "junk"}.json'
    tg[name] = raw if raw is not None else json.dumps(req).encode()
    return name


def status():
    return {x['id']: x for x in json.loads(repo[tgbot.RELAY_STATUS][0])['items']} if tgbot.RELAY_STATUS in repo else {}


reset()
now = int(time.time())
repo['state.enc.json'] = (b'{"old":1}', 'a' * 40)
St = base64.b64encode(ST).decode()
good = signed(ts=now, id='g' * 32, content=St, baseSha='a' * 40)
conflict = signed(ts=now, id='c' * 32, content=base64.b64encode(TPL).decode(), path='templates.enc.json', baseSha='e' * 40)
stale = signed(ts=now - 3600, id='s' * 32, content=St)
vault = signed(ts=now, id='v' * 32, path='vault.enc.json', content=St)
badc = signed(ts=now, id='b' * 32, content=base64.b64encode(b'{"v":1}').decode(), baseSha='a' * 40)
forged = {**signed(ts=now, id='f' * 32), 'sig': SIG}
find = signed(ts=now, id='n' * 32, path='requests/find.json', content=base64.b64encode(b'{"numbers":["1"]}').decode(), message='поиск \ud800')
for q_ in (good, conflict, stale, vault, badc, forged, find):
    queue_put(q_)
queue_put(None, raw=b'\xff not json')
queue_put(good)  # повтор id
tgbot.process_site(base)
assert len(deleted) == 5, deleted  # не больше 5 за круг
key_pub = json.loads(tg['relay/key.json'])
assert key_pub['key_b64'] == KEY_B64 and key_pub['salt_fp'] == tgbot.relay_salt_fp(SALT) and key_pub['v'] == 1
tgbot.process_site(base)
assert [p for p in tg if p.startswith('site/')] == ['site/.keep'], tg.keys()
st = status()
assert st[good['id']]['ok'] and st[good['id']]['st'] == 'saved' and st[good['id']]['sha'] == blob(ST)
assert st[conflict['id']]['st'] == 'conflict' and st[stale['id']]['st'] == 'stale' and st[vault['id']]['st'] == 'path'
assert st[badc['id']]['st'] == 'content' and st[find['id']]['st'] == 'saved'
assert forged['id'] not in st and len(st) == 6  # подделка, мусор и повтор — без статуса
assert set(next(iter(st.values()))) == {'id', 'ok', 'st', 'sha', 'at'}  # без секретов
assert 'vault.enc.json' not in repo and repo['state.enc.json'][0] == ST and repo['requests/find.json'][0] == b'{"numbers":["1"]}'
assert json.load(open(seen_f)) == [good['id'], conflict['id'], find['id']]
print('Очередь: по 5 за круг; записано/конфликт/устарел/путь/содержимое — статус; подделка, мусор, повтор — удалены без статуса;'
      ' ключ для скрипта Google выложен')

# сбой GitHub: запрос остаётся, но не больше 5 попыток; старше 15 минут — снимается сразу
reset()
q1 = signed(ts=int(time.time()), id='r' * 32, path='requests/run.json', content=base64.b64encode(b'{}').decode())
n1 = queue_put(q1)
fail.add(n1)
for i in range(4):
    tgbot.process_site(base)
    assert n1 in tg and tgbot._RELAY['tries'][n1.split('/', 1)[1]] == i + 1
tgbot.process_site(base)
fail.clear()
assert n1 in deleted and n1 not in tg, 'после 5 попыток запрос снимается'
reset()
q2 = signed(ts=int(time.time()), id='o' * 32, path='requests/run.json', content=base64.b64encode(b'{}').decode())
n2 = queue_put(q2, ms=int(time.time() * 1000) - 16 * 60 * 1000)
fail.add(n2)
tgbot.process_site(base)
fail.clear()
assert n2 in deleted, 'запрос старше 15 минут при сбое снимается сразу'
print('Сбой GitHub: повтор не больше 5 раз, старше 15 минут — снимается')

# мало запросов к API в запасе — пауза
reset()
queue_put(signed(ts=int(time.time()), id='p' * 32, path='requests/run.json', content=base64.b64encode(b'{}').decode()))
rate_left[0] = 500
tgbot.process_site(base)
assert not deleted and tgbot._RELAY['pause'] > time.time() + 50
rate_left[0] = 5000
tgbot._RELAY['pause'] = 0
tgbot.process_site(base)
assert len(deleted) == 1
print('X-RateLimit-Remaining < 1000 — ретранслятор пропускает минуту')

# больше 120 записей в час — отказ со статусом rate
reset()
tgbot._RELAY['writes'] = [time.time()] * 120
qr = signed(ts=int(time.time()), id='h' * 32, path='requests/run.json', content=base64.b64encode(b'{}').decode())
queue_put(qr)
tgbot.process_site(base)
assert status()[qr['id']]['st'] == 'rate' and 'requests/run.json' not in repo
print('Больше 120 записей в час — отказ (rate)')

# соль сменилась после последнего чтения: перечитать сразу и проверить снова; ключ для скрипта Google обновить
reset()
tgbot.process_site(base)  # прочитана старая соль, ключ выложен
NEW = bytes(range(16, 32))
repo['data.enc.json'] = (json.dumps({'salt': base64.b64encode(NEW).decode(), 'iter': IT}).encode(), 'f' * 40)
tgbot._RELAY['at'] = time.time() - 120
k_new = tgbot.relay_key(PW, NEW)
qn = signed(k=k_new, ts=int(time.time()), id='z' * 32, path='requests/run.json', content=base64.b64encode(b'{}').decode())
queue_put(qn)
tgbot.process_site(base)
assert status()[qn['id']]['st'] == 'saved'
assert json.loads(tg['relay/key.json'])['salt_fp'] == tgbot.relay_salt_fp(NEW)
print('Смена соли: перечитана сразу после отказа по подписи, ключ для скрипта Google обновлён')

# сбой чтения соли / публикации ключа — пауза 10 минут, очередь не читается
reset()
listed = []
_gh0 = notify._gh
notify._gh = lambda method, path, **kw: (listed.append(path), _gh0(method, path, **kw))[1]
_get0 = tgbot.gh_get
tgbot.gh_get = lambda path: (_ for _ in ()).throw(requests.ConnectionError('нет связи')) if path == 'data.enc.json' else _get0(path)
tgbot.process_site(base)
assert tgbot._RELAY['pause'] > time.time() + 590 and not listed, listed
tgbot.gh_get = _get0
tgbot.process_site(base)
assert not listed  # пауза проверяется до чтения соли
tgbot._RELAY['pause'] = 0
fail.add('relay/key.json')  # публикация ключа не удалась
tgbot.process_site(base)
assert tgbot._RELAY['pause'] > time.time() + 590 and 'site' not in listed, listed
fail.clear(); notify._gh = _gh0
print('Сбой чтения соли или публикации ключа — пауза 10 минут до чтения очереди')
shutil.rmtree(base)
print('OK')
