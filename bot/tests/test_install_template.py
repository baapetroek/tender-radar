"""--install-template и --replace: настоящее шифрование на временных файлах, без git и сети."""
import contextlib, io, json, os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import radar_bot
from radar.crypto import decrypt_file, encrypt_obj, file_salt

PW = 'test-only-password'
repo = tempfile.mkdtemp()
os.makedirs(os.path.join(repo, 'bot', 'radar', 'builtin'))
os.environ.update(RADAR_DIR=repo, RADAR_PASSWORD=PW)
pushed = []
radar_bot.sync_repo = lambda *a: None
radar_bot.push = lambda r, files, msg: pushed.append((files, msg))

SALT = b'0123456789abcdef'
NEW = {'id': 'b', 'name': 'Новый', 'requireAny': ['электр']}
OTHER = [{'id': 'a', 'name': 'А', 'note': 'правка'}, {'id': 'b', 'name': 'Старый'}, {'id': 'c', 'name': 'В'}]
path = os.path.join(repo, 'templates.enc.json')


def put(name, obj):
    with open(os.path.join(repo, name), 'w') as f:
        json.dump(obj, f)


put('bot/radar/builtin/b.json', NEW)
put('data.enc.json', encrypt_obj({}, PW, SALT))


def run(templates, **kw):
    put('templates.enc.json', encrypt_obj({'templates': templates, 'extra': 1}, PW, SALT))
    before = open(path).read()
    pushed.clear()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        radar_bot.install_template('b', 'x/y', **kw)
    return decrypt_file(path, PW), out.getvalue(), open(path).read() != before


# без --replace существующий не трогаем
doc, out, changed = run(OTHER)
assert doc['templates'] == OTHER and not changed and not pushed and 'уже есть, ничего не меняю' in out

# с --replace — замена на том же месте, остальное и соль не тронуты
doc, out, changed = run(OTHER, replace=True)
assert doc == {'templates': [OTHER[0], NEW, OTHER[2]], 'extra': 1} and changed
assert file_salt(path) == SALT
assert pushed == [(['templates.enc.json'], 'Обновлён шаблон Новый')] and 'Шаблон обновлён: Новый' in out

# шаблона ещё нет — добавляется в конец, и с --replace, и без
for kw in ({}, {'replace': True}):
    doc, out, changed = run([OTHER[0]], **kw)
    assert doc['templates'] == [OTHER[0], NEW]
    assert pushed == [(['templates.enc.json'], 'Добавлен шаблон Новый')] and 'Шаблон добавлен: Новый' in out

# командная строка: --replace доходит до install_template и без --install-template не принимается
calls = []
radar_bot.install_template = lambda *a: calls.append(a)
os.environ['RADAR_VAR'] = os.path.join(repo, 'var')
os.environ.pop('RADAR_REPO', None)
for argv, want in ((['--install-template', 'b'], False), (['--install-template', 'b', '--replace'], True)):
    calls.clear()
    sys.argv = ['radar_bot.py', *argv]
    radar_bot.main()
    assert calls == [('b', 'baapetroek/tender-radar', want)], calls
sys.argv = ['radar_bot.py', '--replace']
try:
    with contextlib.redirect_stderr(io.StringIO()):
        radar_bot.main()
    raise AssertionError('--replace без --install-template принят')
except SystemExit as e:
    assert e.code == 2

print('OK')
