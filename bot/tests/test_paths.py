"""Рабочие файлы робота (#28): пишем в RADAR_VAR (по умолчанию RADAR_BASE/var), читаем с запасом из прежнего места
(RADAR_BASE), пока apply.sh не перенёс файлы. Ключ сервера при этом остаётся прежним."""
import fcntl, json, os, stat, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
BASE = tempfile.mkdtemp()
os.environ['RADAR_BASE'] = BASE
os.environ.pop('RADAR_VAR', None)
from radar import paths, klod, geocode, serverkey, anubis, tgbot
import requests

VAR = os.path.join(BASE, 'var')
old = lambda n: os.path.join(BASE, n)
new = lambda n: os.path.join(VAR, n)

# папка var создаётся сама (права 700), путь записи — в ней
assert paths.var_dir() == VAR and os.path.isdir(VAR), paths.var_dir()
assert stat.S_IMODE(os.stat(VAR).st_mode) == 0o700, oct(os.stat(VAR).st_mode)
assert paths.path('x.json') == new('x.json')

# запасное чтение: нового нет, старый есть → старый; появился новый → новый; нет ни одного → новый
assert paths.read_path('x.json') == new('x.json')
open(old('x.json'), 'w').write('old')
assert paths.read_path('x.json') == old('x.json')
open(new('x.json'), 'w').write('new')
assert paths.read_path('x.json') == new('x.json')

# RADAR_VAR задаёт другое место
other = tempfile.mkdtemp()
os.environ['RADAR_VAR'] = other
assert paths.path('y') == os.path.join(other, 'y')
del os.environ['RADAR_VAR']

# кэш Клода: прежний файл прочитан, сохранение — в var, прежний не тронут
open(old('deep-cache.json'), 'w', encoding='utf-8').write(json.dumps({'eis:1': {'at': 4102444800, 'hit': True}}))
k = klod.Klod({'deep': {'enabled': True}}, None, None)
assert 'eis:1' in k.cache, k.cache
assert k.path == new('deep-cache.json')
k.save()
assert 'eis:1' in json.load(open(new('deep-cache.json'), encoding='utf-8'))
assert json.load(open(old('deep-cache.json'), encoding='utf-8')) == {'eis:1': {'at': 4102444800, 'hit': True}}
# с явной папкой (как в тестах Клода) — всё в ней
d = tempfile.mkdtemp()
assert klod.Klod({'deep': {}}, d, None).path == os.path.join(d, 'deep-cache.json')

# кэш геокодера
open(old('geocache.json'), 'w', encoding='utf-8').write(json.dumps({'адрес': {'lat': 55.0, 'lon': 37.0, 'ts': 1}}))
g = geocode.Geocoder()
assert 'адрес' in g.cache and g.path == new('geocache.json')
g.save()
assert 'адрес' in json.load(open(new('geocache.json'), encoding='utf-8'))
assert not os.path.exists(old('geocache.json.tmp')) and not os.path.exists(new('geocache.json.tmp'))

# ключ сервера: прежний ключ (600) — тот же ключ, нового не создаём
os.environ.pop('RADAR_VAR', None)
k1 = serverkey.private_key()  # нет ни одного → создаётся в var с правами 600
assert os.path.exists(new('server-key.pem')) and stat.S_IMODE(os.stat(new('server-key.pem')).st_mode) == 0o600
fp1 = serverkey.public_info()['fp']
os.replace(new('server-key.pem'), old('server-key.pem'))  # как до переноса: ключ лежит в RADAR_BASE
assert serverkey.public_info()['fp'] == fp1, 'ключ сервера сменился'
assert not os.path.exists(new('server-key.pem')), 'при запасном чтении новый ключ создаваться не должен'
os.replace(old('server-key.pem'), new('server-key.pem'))  # после переноса
assert serverkey.public_info()['fp'] == fp1
# отметка «открытый ключ выложен» читается из прежнего места
open(old('server-pub.published'), 'w').write(fp1)
serverkey.publish('x/y')  # отметка совпала — на GitHub не ходим (иначе тест упал бы без сети/токена)

# cookie проверки браузера: прежние читаются, сохраняются в var вместе с новыми
open(old('anubis-cookies.json'), 'w').write(json.dumps([{'name': 'a', 'value': '1', 'domain': 'old.ru', 'path': '/', 'expires': None}]))
s = requests.Session()
anubis.load(s)
assert s.cookies.get('a', domain='old.ru') == '1'
s.cookies.set('b', '2', domain='new.ru', path='/')
anubis.save(s, 'new.ru')
saved = {c['name'] for c in json.load(open(new('anubis-cookies.json')))}
assert saved == {'a', 'b'}, saved
assert stat.S_IMODE(os.stat(new('anubis-cookies.json')).st_mode) == 0o600

# блокировка: свободно → взята; занят прежний run.lock (прогон прежней версии кода) → занято
lk = paths.lock('run.lock')
assert lk is not None and os.path.exists(new('run.lock'))
assert paths.lock('run.lock') is None, 'вторая блокировка должна не получиться'
lk.close()
open(old('run.lock'), 'w').close()
held = open(old('run.lock'), 'w')
fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
assert paths.lock('run.lock') is None, 'прогон прежней версии держит старый run.lock'
held.close()
lk = paths.lock('run.lock')
assert lk is not None
lk.close()
os.remove(old('run.lock'))
os.symlink('/etc/passwd', old('run.lock'))  # ссылку вместо старого файла не открываем
lk = paths.lock('run.lock')
assert lk is not None and len(lk.files) == 1
lk.close()
os.remove(old('run.lock'))

# Telegram-бот: base=None — папка робота с запасным чтением; заданная папка — как раньше
open(old('tg-offset.json'), 'w').write('{"after": 7}')
assert tgbot._files(None, 'tg-offset.json') == (new('tg-offset.json'), old('tg-offset.json'))
assert tgbot._files(d, 'tg-offset.json') == (os.path.join(d, 'tg-offset.json'),) * 2
l1 = tgbot._lock(None, 'tg.lock')
assert l1 is not None and tgbot._lock(None, 'tg.lock') is None
l1.close()
l2 = tgbot._lock(d, 'site.lock')
assert l2 is not None and tgbot._lock(d, 'site.lock') is None
l2.close()

# в рабочем коде робота нет прямых путей в RADAR_BASE (кроме radar/paths.py и образцов examples/)
here = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
for f in ['radar_bot.py'] + ['radar/' + n for n in os.listdir(os.path.join(here, 'radar')) if n.endswith('.py')]:
    if f == 'radar/paths.py':
        continue
    src = open(os.path.join(here, f), encoding='utf-8').read()
    code = '\n'.join(l for l in src.split('\n') if not l.lstrip().startswith('#'))
    assert "environ.get('RADAR_BASE'" not in code, f
print('test_paths: OK')
