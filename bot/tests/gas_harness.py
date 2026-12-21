"""Запуск кода Google Apps Script (.gs) в Chrome без окна с подменёнными сервисами Google (таблица в памяти).

Подмена таблицы строгая: getRange за пределами сетки — исключение (как в Google), setValues/setBackgrounds
проверяют размер, формат @ и апостроф ведут себя как в Таблицах (апостроф не хранится, строка — текст).
Используется тестами сверки с Контуром (test_kontur_radar.py; копия — scripts/kontur/tests в штабе).
"""
import http.server, json, math, os, queue, shutil, subprocess, tempfile, threading


def chrome():
    if os.environ.get('GAS_NO_CHROME'):  # проверить ветку SKIP-JS
        return None
    return shutil.which('google-chrome') or ('/usr/bin/google-chrome' if os.path.exists('/usr/bin/google-chrome') else None)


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


MOCK = r'''
const SK=__K__,SH=__H__,rr=(x,n)=>(x>>>n|x<<(32-n))>>>0;
function sha256b(m){const H=SH.slice(),w=[...m,0x80];while(w.length%64!==56)w.push(0);const bl=m.length*8;for(let i=7;i>=0;i--)w.push(Math.floor(bl/2**(8*i))&255);
 for(let o=0;o<w.length;o+=64){const W=[];for(let i=0;i<16;i++)W[i]=(w[o+4*i]<<24|w[o+4*i+1]<<16|w[o+4*i+2]<<8|w[o+4*i+3])>>>0;
  for(let i=16;i<64;i++){const a=W[i-15],b=W[i-2];W[i]=(W[i-16]+((rr(a,7)^rr(a,18)^(a>>>3))>>>0)+W[i-7]+((rr(b,17)^rr(b,19)^(b>>>10))>>>0))>>>0}
  let[a,b,c,d,e,f,g,h]=H;
  for(let i=0;i<64;i++){const t1=(h+((rr(e,6)^rr(e,11)^rr(e,25))>>>0)+(((e&f)^(~e&g))>>>0)+SK[i]+W[i])>>>0,t2=(((rr(a,2)^rr(a,13)^rr(a,22))>>>0)+(((a&b)^(a&c)^(b&c))>>>0))>>>0;h=g;g=f;f=e;e=(d+t1)>>>0;d=c;c=b;b=a;a=(t1+t2)>>>0}
  [a,b,c,d,e,f,g,h].forEach((x,i)=>H[i]=(H[i]+x)>>>0)}
 return H.flatMap(x=>[x>>>24,x>>>16&255,x>>>8&255,x&255])}
function hmacb(v,k){if(k.length>64)k=sha256b(k);k=k.slice();while(k.length<64)k.push(0);return sha256b([...k.map(x=>x^0x5c),...sha256b([...k.map(x=>x^0x36),...v])])}
const enc=s=>[...new TextEncoder().encode(s)],sg=b=>b.map(x=>x>127?x-256:x);
const LOGS=[],PROPS={},CACHE={},TRIGGERS=[],LOCK={free:true},NET={code:200,text:''},FETCHED=[];
const Logger={log:s=>LOGS.push(String(s))};
const PropertiesService={getScriptProperties:()=>({getProperty:k=>k in PROPS?PROPS[k]:null,setProperty:(k,v)=>{PROPS[k]=String(v)},deleteProperty:k=>{delete PROPS[k]}})};
const CacheService={getScriptCache:()=>({get:k=>k in CACHE?CACHE[k]:null,put:(k,v)=>{CACHE[k]=v},remove:k=>{delete CACHE[k]}})};
const LockService={getScriptLock:()=>({tryLock:()=>LOCK.free,waitLock:()=>{if(!LOCK.free)throw new Error('lock')},releaseLock:()=>{}})};
const ContentService={MimeType:{JSON:'json'},createTextOutput:s=>({setMimeType:()=>s})};
const UrlFetchApp={fetch:(u,o)=>{FETCHED.push(u);const r=NET.route?NET.route(u):NET;return {getResponseCode:()=>r.code,getContentText:()=>r.text}}};
const pad=n=>String(n).padStart(2,'0');
const Utilities={Charset:{UTF_8:1},DigestAlgorithm:{SHA_256:1},
  computeHmacSha256Signature:(v,k)=>sg(hmacb(enc(v),enc(k))),
  computeDigest:(a,s)=>sg(sha256b(enc(s))),
  base64Encode:s=>btoa(String.fromCharCode(...enc(s))),
  formatDate:(d,tz,f)=>{const m=new Date(d.getTime()+3*3600000);return f.replace('dd',pad(m.getUTCDate())).replace('MM',pad(m.getUTCMonth()+1))
    .replace('yyyy',m.getUTCFullYear()).replace('HH',pad(m.getUTCHours())).replace('mm',pad(m.getUTCMinutes()))}};
let TRIG_N=0;
function Builder(name){const t={fn:name,id:'t'+(++TRIG_N)};const b={timeBased:()=>b,after:ms=>(t.after=ms,b),everyDays:n=>(t.days=n,b),everyMinutes:n=>(t.min=n,b),atHour:h=>(t.hour=h,b),
  nearMinute:m=>(t.minute=m,b),inTimezone:z=>(t.tz=z,b),create:()=>{TRIGGERS.push(t);return {getUniqueId:()=>t.id,getHandlerFunction:()=>t.fn}}};return b}
const ScriptApp={getProjectTriggers:()=>TRIGGERS.map(t=>({getHandlerFunction:()=>t.fn,getUniqueId:()=>t.id,_t:t})),
  deleteTrigger:x=>{TRIGGERS.splice(TRIGGERS.indexOf(x._t),1)},newTrigger:n=>Builder(n)};
class Rng{
  constructor(s,r,c,nr,nc){this.s=s;this.r=r;this.c=c;this.nr=nr;this.nc=nc}
  each(f){for(let i=0;i<this.nr;i++)for(let j=0;j<this.nc;j++)f(this.r+i,this.c+j,i,j)}
  getValues(){const o=[];for(let i=0;i<this.nr;i++){const row=[];for(let j=0;j<this.nc;j++){const v=this.s.cells[(this.r+i)+','+(this.c+j)];row.push(v===undefined?'':v)}o.push(row)}return o}
  getDisplayValues(){return this.getValues().map(r=>r.map(String))}
  getValue(){return this.getValues()[0][0]}
  dims(v){if(v.length!==this.nr||v.some(r=>r.length!==this.nc))throw new Error('размер не совпадает '+this.s.name)}
  setValues(v){this.dims(v);this.each((r,c,i,j)=>this.s.put(r,c,v[i][j]));return this}
  setValue(v){this.each((r,c)=>this.s.put(r,c,v));return this}
  setNumberFormat(f){this.each((r,c)=>{this.s.fmt[r+','+c]=f});return this}
  setBackgrounds(b){this.dims(b);this.each((r,c,i,j)=>{this.s.bg[r+','+c]=b[i][j]});return this}
  setFontWeight(){return this} breakApart(){return this}
}
class Sheet{
  constructor(ss,name,rows,cols){this.ss=ss;this.name=name;this.maxR=rows||1000;this.maxC=cols||26;this.cells={};this.fmt={};this.bg={};this.frozen=0}
  put(r,c,v){const k=r+','+c;
    if(typeof v==='string'&&v[0]==="'"){v=v.slice(1)}            // апостроф: текст, сам знак не хранится
    else if(typeof v==='string'&&this.fmt[k]!=='@'&&/^[=+\-@]/.test(v)){this.ss.formulas.push(this.name+'!'+k+' '+v)}  // стала бы формулой
    this.cells[k]=v}
  getName(){return this.name} setName(n){this.name=n} getSheetId(){return 0}
  getMaxRows(){return this.maxR} getMaxColumns(){return this.maxC}
  insertRowsAfter(a,n){this.maxR+=n} insertColumnsAfter(a,n){this.maxC+=n}
  last(ix){let m=0;for(const k in this.cells){const v=this.cells[k];if(v!==''&&v!==null&&v!==undefined){const x=+k.split(',')[ix];if(x>m)m=x}}return m}
  getLastRow(){return this.last(0)} getLastColumn(){return this.last(1)}
  getRange(r,c,nr,nc){nr=nr||1;nc=nc||1;if(r<1||c<1||nr<1||nc<1||r+nr-1>this.maxR||c+nc-1>this.maxC)throw new Error('вне сетки: '+this.name+' '+[r,c,nr,nc]+' / '+[this.maxR,this.maxC]);return new Rng(this,r,c,nr,nc)}
  getDataRange(){return this.getRange(1,1,Math.max(1,this.getLastRow()),Math.max(1,this.getLastColumn()))}
  clear(){this.cells={};this.fmt={};this.bg={}} setFrozenRows(n){this.frozen=n} setColumnWidth(){}
  appendRow(v){const r=this.getLastRow()+1;if(r>this.maxR)this.maxR=r;v.forEach((x,j)=>this.put(r,j+1,x))}
  copyTo(ss){const s=new Sheet(ss,'Копия '+this.name,this.maxR,this.maxC);s.cells={...this.cells};s.fmt={...this.fmt};ss.sheets.push(s);return s}
}
class SS{constructor(){this.sheets=[];this.formulas=[]}
  getSheetByName(n){return this.sheets.find(s=>s.name===n)||null}
  insertSheet(n){if(this.getSheetByName(n))throw new Error('уже есть '+n);const s=new Sheet(this,n,1000,26);this.sheets.push(s);return s}
  getSheets(){return this.sheets.slice()} getName(){return 'таблица'}}
const SSI=new SS();
const SpreadsheetApp={getActive:()=>SSI,getActiveSpreadsheet:()=>SSI,openById:()=>SSI};
const DriveApp={};
function mkSheet(name,rows,cols,cells){const s=new Sheet(SSI,name,rows,cols);SSI.sheets.push(s);
  (cells||[]).forEach((row,i)=>row.forEach((v,j)=>{if(v!==''&&v!==null&&v!==undefined)s.cells[(i+1)+','+(j+1)]=v}));return s}
function dump(name){const s=SSI.getSheetByName(name);if(!s)return null;const n=s.getLastRow(),m=s.getLastColumn();
  const vals=n&&m?s.getRange(1,1,n,m).getValues().map(r=>r.map(v=>v instanceof Date?'D:'+v.toISOString():v)):[];
  const bg=[],fmt=[];for(let i=1;i<=n;i++){bg.push(s.bg[i+',1']||null);const f=[];for(let j=1;j<=m;j++)f.push(s.fmt[i+','+j]||'');fmt.push(f)}
  return {vals,bg,fmt,maxR:s.maxR}}
'''


def page(code, script):
    """HTML: подмена сервисов, код .gs, затем script (тело функции, результат — в out; исключение — out.err)."""
    k, h = sha_consts()
    return ('<!DOCTYPE html><meta charset="utf-8"><script>' + MOCK.replace('__K__', json.dumps(k)).replace('__H__', json.dumps(h)) +
            '\n' + code + '\n;(()=>{const out={};try{' + script + '}catch(e){out.err=String(e.stack||e)}'
            'fetch("/r",{method:"POST",body:JSON.stringify(out)})})();</script>')


def run(code, script, timeout=90):
    """Выполнить в Chrome без окна. -> словарь out (или None, если Chrome нет)."""
    ch = chrome()
    if not ch:
        return None
    html = page(code, script)
    q = queue.Queue()

    class Hd(http.server.BaseHTTPRequestHandler):
        def do_GET(s):
            s.send_response(200); s.send_header('Content-Type', 'text/html; charset=utf-8'); s.end_headers(); s.wfile.write(html.encode())

        def do_POST(s):
            q.put(s.rfile.read(int(s.headers['Content-Length'])).decode()); s.send_response(204); s.end_headers()

        def log_message(*a):
            pass
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Hd)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    prof = tempfile.mkdtemp()
    p = subprocess.Popen([ch, '--headless=new', '--disable-gpu', '--no-sandbox', '--no-first-run', '--user-data-dir=' + prof,
                          f'http://127.0.0.1:{srv.server_port}/'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        return json.loads(q.get(timeout=timeout))
    finally:
        p.kill(); p.wait(); srv.shutdown(); shutil.rmtree(prof, ignore_errors=True)
