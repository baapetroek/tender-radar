"""Смена пароля сайта (#18): bot/rekey.py на поддельных файлах, поддельном env и поддельном GitHub; systemctl замокан."""
import base64, json, os, shutil, stat, sys, tempfile, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import rekey
from radar import crypto
rekey.RECHECK_DELAY = 0

OLD, NEW = 'старый-пароль-1', 'Novyi-parol-2026!'
OTHER_SALT = os.urandom(16)


class FakeGH:
    """GitHub в памяти: история коммитов, main двигается только вперёд (как PATCH force=false)."""

    def __init__(self, files):
        self.commits = {'c0': (None, dict(files))}
        self.main, self.n, self.fail_move, self.on_head = 'c0', 0, None, None

    def head(self):
        if self.on_head:
            f, self.on_head = self.on_head, None
            f(self)
        return self.main

    def read(self, path, ref):
        return self.commits[ref][1].get(path)

    def list(self, path, ref):
        ref = self.main if ref == 'main' else ref
        return {k[len(path) + 1:]: getattr(self, 'fake_size', None) or len(v) for k, v in self.commits[ref][1].items()
                if k.startswith(path + '/') and '/' not in k[len(path) + 1:]}

    def blob(self, data):
        self.blobs = getattr(self, 'blobs', {})
        sha = 'b%d' % len(self.blobs)
        self.blobs[sha] = data
        return sha

    def commit(self, base, files, msg, blobs=None):
        self.n += 1
        sha = f'c{self.n}' + '0' * 39
        self.commits[sha] = (base, {**self.commits[base][1], **files, **{p: self.blobs[b] for p, b in (blobs or {}).items()}})
        self.msg = msg
        return sha

    def move_main(self, sha):
        if self.fail_move:
            raise self.fail_move
        if self.commits[sha][0] != self.main:
            return False
        self.main = sha
        return True

    def tip(self):
        return self.commits[self.main][1]


def enc(obj, pw, salt):
    return json.dumps(crypto.encrypt_obj(obj, pw, salt)).encode()


PLAIN = {'data.enc.json': {'tenders': [{'id': 'eis-1'}], 'meta': {}}, 'archive.enc.json': {'tenders': [{'id': 'a'}]},
         'found.enc.json': {'tenders': []}, 'state.enc.json': {'v': 1, 'items': {'eis-1': {'status': 'x'}}},
         'templates.enc.json': {'templates': [{'name': 'Т'}]}}
OTHERS = {'vault.enc.json': b'{"vault":1}', 'dev.enc.json': b'{"dev":1}', 'vault-access.json': b'{"va":1}', 'index.html': b'<html>'}


PROTOS = {'protocols/aaaaaaaaaaaaaaaaaaaa.enc.json': {'name': 'Протокол.pdf', 'type': 'application/pdf', 'b64': base64.b64encode(b'%PDF-1').decode()},
          'protocols/bbbbbbbbbbbbbbbbbbbb.enc.json': {'name': 'итоги.docx', 'type': 'application/octet-stream', 'b64': 'AAEC'}}


def make_gh(protos=False):
    s = os.urandom(16)
    files = {k: enc(v, OLD, s) for k, v in PLAIN.items()}
    if protos:
        files.update({k: enc(v, OLD, s) for k, v in PROTOS.items()})
    files.update(OTHERS)
    return FakeGH(files)


ENV_TEXT = ('RADAR_PASSWORD=' + OLD + '\nGITHUB_TOKEN=tok\nRADAR_REPO=x/y\n# комментарий\nRADAR_DIR=/opt/tender-radar/repo\n'
            'VAULT_PASSWORD=vault-secret\nTELEGRAM_CHAT_ID=-1\n')


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.envf = os.path.join(self.dir, 'tender-radar.env')
        with open(self.envf, 'w') as fh:
            fh.write(ENV_TEXT)
        os.chmod(self.envf, 0o600)
        self.lock = os.path.join(self.dir, 'update.lock')
        self.calls = []
        # ActiveState юнитов (как systemctl show -p ActiveState --value); у бота — включён ли он (is-enabled)
        self.states = {'tender-radar.timer': 'active', 'tender-radar-poll.timer': 'active', 'tender-radar-kontur.timer': 'active', 'tender-radar-daily.timer': 'active', 'tender-radar-tg.service': 'active'}
        self.enabled = {'tender-radar-tg.service'}
        self.lock_held_at_stop = []

        def sysctl(*a):
            self.calls.append(a)
            if a[0] == 'is-active':
                raise AssertionError('is-active --quiet не видит идущий oneshot-прогон (activating)')
            if a[0] == 'show':
                return mock.Mock(returncode=0, stdout=self.states.get(a[-1], 'inactive') + '\n')
            if a[0] == 'is-enabled':
                return mock.Mock(returncode=0 if a[-1] in self.enabled else 1)
            if a[0] == 'stop':
                self.lock_held_at_stop.append(self.lock_held())
                self.states[a[1]] = 'inactive'
            if a[0] == 'start':
                self.states[a[1]] = 'active'
            return mock.Mock(returncode=0)
        self.pw = iter([NEW, NEW])
        for p in (mock.patch.object(crypto, 'ITER', 1000),  # быстрые тесты; формат тот же
                  mock.patch.object(rekey, 'systemctl', sysctl), mock.patch.object(rekey.os, 'geteuid', return_value=0),
                  mock.patch.object(rekey.os, 'fchown', lambda *a: None),
                  mock.patch.object(rekey.getpass, 'getpass', lambda *a: next(self.pw)),
                  mock.patch.object(rekey.time, 'sleep', lambda *a: None)):
            p.start()
            self.addCleanup(p.stop)

    @property
    def active(self):
        return {u for u, st in self.states.items() if st == 'active'}

    def lock_held(self):
        import fcntl
        with open(self.lock, 'a') as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fh, fcntl.LOCK_UN)
            return False

    def env(self):
        with open(self.envf, encoding='utf-8') as fh:
            return fh.read()

    def run_rekey(self, gh, **kw):
        import io, contextlib
        self.out = io.StringIO()
        with contextlib.redirect_stdout(self.out):
            return rekey.run(envf=self.envf, lock=self.lock, gh=gh, **kw)

    def leftovers(self):
        return [f for f in os.listdir(self.dir) if f not in ('tender-radar.env', 'update.lock')]


class TestRekey(Base):
    def test_success(self):
        gh = make_gh()
        before = dict(gh.tip())
        self.assertEqual(self.run_rekey(gh), 0)
        tip = gh.tip()
        self.assertEqual(gh.n, 1, 'один коммит')
        self.assertEqual(gh.msg, 'Смена пароля сайта (#18)')
        salts = set()
        for name, obj in PLAIN.items():
            E = json.loads(tip[name])
            self.assertEqual(crypto.decrypt_obj(E, NEW), obj)
            with self.assertRaises(Exception):
                crypto.decrypt_obj(E, OLD)  # старый пароль больше не подходит
            salts.add(E['salt'])
        self.assertEqual(len(salts), 1, 'у всех пяти файлов одна соль')
        self.assertNotEqual(salts.pop(), json.loads(before['data.enc.json'])['salt'], 'соль новая')
        for k, v in OTHERS.items():
            self.assertEqual(tip[k], v, k + ' не тронут')
        # env: заменена только строка RADAR_PASSWORD, права 600
        self.assertEqual(self.env(), ENV_TEXT.replace('RADAR_PASSWORD=' + OLD, 'RADAR_PASSWORD=' + NEW))
        self.assertEqual(stat.S_IMODE(os.stat(self.envf).st_mode), 0o600)
        self.assertEqual(self.leftovers(), [], 'временный файл не остался')
        # службы: остановлены и запущены обратно; бот стартует после замены env
        stops = [c[1] for c in self.calls if c[0] == 'stop']
        starts = [c[1] for c in self.calls if c[0] == 'start']
        self.assertEqual(set(stops), {'tender-radar.timer', 'tender-radar-poll.timer', 'tender-radar-kontur.timer', 'tender-radar-daily.timer', 'tender-radar-tg.service'})
        self.assertEqual(set(starts), set(stops))
        self.assertNotIn('tender-radar.service', starts, 'прогон сам по себе не запускается')
        self.assertTrue(self.lock_held_at_stop and all(self.lock_held_at_stop), 'блокировка автообновления взята до остановки служб')
        self.assertFalse(self.lock_held(), 'блокировка снята')
        self.assertIn('GitHub Pages', self.out.getvalue())
        import signal
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler, 'Ctrl+C снова работает')
        self.assertIsNot(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_push_fails_env_untouched(self):
        gh = make_gh()
        gh.fail_move = RuntimeError('GitHub: перенос main: HTTP 500')
        before = dict(gh.tip())
        with self.assertRaises(rekey.Abort):
            self.run_rekey(gh)
        self.assertEqual(gh.tip(), before, 'main на GitHub не сдвинут')
        self.assertEqual(self.env(), ENV_TEXT, 'env не тронут')
        self.assertEqual(self.leftovers(), [], 'временный файл удалён')
        self.assertEqual(self.active, {'tender-radar.timer', 'tender-radar-poll.timer', 'tender-radar-kontur.timer', 'tender-radar-daily.timer', 'tender-radar-tg.service'}, 'службы запущены обратно')

    def test_push_answer_lost_but_applied(self):
        """Ответ на перенос main потерялся, а main уже переставлен — считаем успехом, env меняем."""
        gh = make_gh()
        real = FakeGH.move_main

        def lost(self_, sha):
            real(self_, sha)
            raise RuntimeError('timeout')
        with mock.patch.object(FakeGH, 'move_main', lost):
            self.assertEqual(self.run_rekey(gh), 0)
        self.assertIn('RADAR_PASSWORD=' + NEW + '\n', self.env())

    def test_protocols_rekeyed(self):
        """Файлы протоколов (protocols/*.enc.json) перешифровываются тем же коммитом и той же новой солью."""
        gh = make_gh(protos=True)
        self.assertEqual(self.run_rekey(gh), 0)
        tip = gh.tip()
        self.assertEqual(gh.n, 1, 'один коммит')
        salt = json.loads(tip['data.enc.json'])['salt']
        for name, obj in PROTOS.items():
            E = json.loads(tip[name])
            self.assertEqual(crypto.decrypt_obj(E, NEW), obj)
            self.assertEqual(E['salt'], salt, name + ': соль как у data.enc.json')
        self.assertIn('7 файла(ов)', self.out.getvalue())  # 5 файлов сайта + 2 протокола

    def test_protocols_dry_run(self):
        gh = make_gh(protos=True)
        self.pw = iter([])
        self.assertEqual(self.run_rekey(gh, dry_run=True), 0)
        self.assertIn('файлы протоколов (2)', self.out.getvalue())
        self.assertEqual(gh.n, 0)

    def test_protocols_too_big_refused_first(self):
        """protocols/ больше PROTO_LIMIT — отказ до вопроса о пароле и остановки служб, ничего не изменено."""
        gh = make_gh(protos=True)
        gh.fake_size = rekey.PROTO_LIMIT // 2 + 1  # два файла — больше лимита
        self.pw = iter([])  # пароль не спрашивается
        for dry in (False, True):
            with self.assertRaisesRegex(rekey.Abort, 'МБ — больше 300 МБ'):
                self.run_rekey(gh, dry_run=dry)
        self.assertEqual(gh.n, 0)
        self.assertEqual(self.env(), ENV_TEXT)
        self.assertFalse([c for c in self.calls if c[0] == 'stop'], 'службы не останавливались')

    def test_protocols_one_at_a_time(self):
        """Протоколы не собираются в память все сразу: decrypt_all — только файлы сайта, протоколы — blob по одному,
        до коммита (в памяти — один расшифрованный файл)."""
        gh = make_gh(protos=True)
        objs = rekey.decrypt_all(gh, 'c0', OLD)
        self.assertEqual(sorted(objs), sorted(PLAIN))
        order, real_read, real_blob = [], FakeGH.read, FakeGH.blob

        def read(self_, path, ref):
            order.append(('read', path))
            return real_read(self_, path, ref)

        def blob(self_, data):
            order.append(('blob',))
            return real_blob(self_, data)
        with mock.patch.object(FakeGH, 'read', read), mock.patch.object(FakeGH, 'blob', blob):
            self.assertEqual(self.run_rekey(gh), 0)
        pr = [x for x in order if x[0] == 'blob' or x[1].startswith('protocols/')]
        self.assertEqual(pr, [('read', 'protocols/aaaaaaaaaaaaaaaaaaaa.enc.json'), ('blob',),
                              ('read', 'protocols/bbbbbbbbbbbbbbbbbbbb.enc.json'), ('blob',)])

    def test_bad_protocol_aborts(self):
        gh = make_gh(protos=True)
        gh.commits['c0'][1]['protocols/cccccccccccccccccccc.enc.json'] = enc({'b64': ''}, 'чужой-пароль', OTHER_SALT)
        before = dict(gh.tip())
        with self.assertRaisesRegex(rekey.Abort, 'protocols/cccc'):
            self.run_rekey(gh)
        self.assertEqual(gh.n, 0)
        self.assertEqual(gh.tip(), before)
        self.assertEqual(self.env(), ENV_TEXT)

    def test_bad_file_aborts(self):
        gh = make_gh()
        gh.commits['c0'][1]['state.enc.json'] = enc({'v': 1}, 'чужой-пароль', OTHER_SALT)
        before = dict(gh.tip())
        with self.assertRaises(rekey.Abort):
            self.run_rekey(gh)
        self.assertEqual(gh.n, 0)
        self.assertEqual(gh.tip(), before)
        self.assertEqual(self.env(), ENV_TEXT)

    def test_concurrent_write_retried(self):
        """Сайт записал пометки между чтением и переносом main — повтор со свежими пометками, они не теряются."""
        gh = make_gh()
        salt = json.loads(gh.tip()['data.enc.json'])['salt']
        newer = {'v': 1, 'items': {'eis-1': {'status': 'y'}, 'eis-2': {'status': 'z'}}}
        state = {'n': 0}
        real_commit = FakeGH.commit

        def commit(self_, base, files, msg, **kw):
            sha = real_commit(self_, base, files, msg, **kw)
            if state['n'] == 0:  # запись сайта сразу после нашего чтения
                state['n'] = 1
                self_.n += 1
                c = f'x{self_.n}'
                self_.commits[c] = (self_.main, {**self_.tip(), 'state.enc.json': enc(newer, OLD, base64.b64decode(salt))})
                self_.main = c
            return sha
        with mock.patch.object(FakeGH, 'commit', commit):
            self.assertEqual(self.run_rekey(gh), 0)
        self.assertEqual(crypto.decrypt_obj(json.loads(gh.tip()['state.enc.json']), NEW), newer)

    def test_running_robot_aborts(self):
        self.states['tender-radar.service'] = 'activating'  # oneshot-прогон идёт
        gh = make_gh()
        with self.assertRaises(rekey.Abort):
            self.run_rekey(gh)
        self.assertEqual(gh.n, 0)
        self.assertEqual(self.env(), ENV_TEXT)
        self.assertIn('tender-radar.timer', self.active, 'расписание возвращено')

    def test_running_poll_aborts(self):
        self.states['tender-radar-poll.service'] = 'activating'
        gh = make_gh()
        with self.assertRaisesRegex(rekey.Abort, 'идёт прогон'):
            self.run_rekey(gh)
        self.assertEqual(gh.n, 0)
        self.assertEqual(self.active, {'tender-radar.timer', 'tender-radar-poll.timer', 'tender-radar-kontur.timer', 'tender-radar-daily.timer', 'tender-radar-tg.service'})

    def test_tg_auto_restart_started_back(self):
        """Бот в auto-restart (activating) и выключен из автозапуска — всё равно запускается обратно."""
        self.states['tender-radar-tg.service'] = 'activating'
        self.enabled.clear()
        self.assertEqual(self.run_rekey(make_gh()), 0)
        self.assertIn(('start', 'tender-radar-tg.service'), self.calls)

    def test_tg_enabled_but_down_started(self):
        self.states['tender-radar-tg.service'] = 'failed'
        self.assertEqual(self.run_rekey(make_gh()), 0)
        self.assertIn(('start', 'tender-radar-tg.service'), self.calls)

    def test_tg_not_configured_not_started(self):
        self.states.pop('tender-radar-tg.service')
        self.enabled.clear()
        self.assertEqual(self.run_rekey(make_gh()), 0)
        self.assertNotIn(('start', 'tender-radar-tg.service'), self.calls)

    def test_answer_lost_and_check_failed(self):
        """Ответ на перенос main потерян и head() упал: env не трогаем, временный файл оставляем, даём команду mv."""
        gh = make_gh()
        gh.fail_move = RuntimeError('timeout')
        real_head = FakeGH.head
        calls = {'n': 0}

        def head(self_):
            calls['n'] += 1
            if calls['n'] > 1:
                raise RuntimeError('нет связи')
            return real_head(self_)
        with mock.patch.object(FakeGH, 'head', head):
            with self.assertRaises(rekey.Abort) as cm:
                self.run_rekey(gh)
        msg = str(cm.exception)
        self.assertIn('Неизвестно', msg)
        self.assertEqual(self.env(), ENV_TEXT, 'env не тронут')
        left = self.leftovers()
        self.assertEqual(len(left), 1, 'временный env оставлен')
        tmp = os.path.join(self.dir, left[0])
        self.assertIn(f'sudo mv {tmp} {self.envf}', msg)
        self.assertIn(tmp, self.out.getvalue(), 'имя временного файла выведено до отправки')
        with open(tmp, encoding='utf-8') as fh:
            self.assertEqual(fh.read(), ENV_TEXT.replace('RADAR_PASSWORD=' + OLD, 'RADAR_PASSWORD=' + NEW))
        self.assertEqual(stat.S_IMODE(os.stat(tmp).st_mode), 0o600)
        self.assertNotIn(NEW, msg)

    def test_sigint_blocked_only_at_move(self):
        """Ctrl+C отключён только на перенос main и запись env."""
        import signal
        gh = make_gh()
        seen = {}
        real_move, real_commit = FakeGH.move_main, FakeGH.commit

        def commit(self_, *a, **kw):
            seen['commit'] = signal.getsignal(signal.SIGINT)
            return real_commit(self_, *a, **kw)

        def move(self_, sha):
            seen['move'] = signal.getsignal(signal.SIGINT)
            return real_move(self_, sha)
        real_env = rekey.commit_env

        def cenv(*a):
            seen['env'] = signal.getsignal(signal.SIGINT)
            return real_env(*a)
        with mock.patch.object(FakeGH, 'move_main', move), mock.patch.object(FakeGH, 'commit', commit), \
                mock.patch.object(rekey, 'commit_env', cenv):
            self.assertEqual(self.run_rekey(gh), 0)
        self.assertIsNot(seen['commit'], signal.SIG_IGN)
        self.assertIs(seen['move'], signal.SIG_IGN)
        self.assertIs(seen['env'], signal.SIG_IGN)
        self.assertIn('не прерывайте', self.out.getvalue())

    def _lost(self, apply, extra=None, read_fail=False):
        """move_main: (apply) переставляет main на наш коммит, затем чужой коммит сверху (extra) и потерянный ответ."""
        real_move, real_read = FakeGH.move_main, FakeGH.read

        def move(self_, sha):
            if apply:
                real_move(self_, sha)
            if extra:
                self_.n += 1
                c = f'z{self_.n}'
                self_.commits[c] = (self_.main, {**self_.tip(), **extra(self_)})
                self_.main = c
            raise RuntimeError('timeout')

        def read(self_, path, ref):
            if read_fail and ref == self_.main and self_.main != 'c0':
                raise RuntimeError('нет связи')
            return real_read(self_, path, ref)
        return mock.patch.object(FakeGH, 'move_main', move), mock.patch.object(FakeGH, 'read', read)

    def test_lost_main_moved_further_accepted(self):
        """Ответ потерян, main уже ушёл дальше нашего коммита (вкладка записала requests/run.json) — соль новая: принято."""
        gh = make_gh()
        m, r = self._lost(True, lambda g: {'requests/run.json': b'{}'})
        with m, r:
            self.assertEqual(self.run_rekey(gh), 0)
        self.assertEqual(self.env(), ENV_TEXT.replace('RADAR_PASSWORD=' + OLD, 'RADAR_PASSWORD=' + NEW))
        self.assertEqual(crypto.decrypt_obj(json.loads(gh.tip()['data.enc.json']), NEW), PLAIN['data.enc.json'])
        self.assertEqual(self.leftovers(), [])

    def test_lost_not_applied_old_salt(self):
        """Ответ потерян, main ушёл дальше без нашего коммита — соль старая: не принято, env не тронут."""
        gh = make_gh()
        m, r = self._lost(False, lambda g: {'vault.enc.json': b'{"vault":2}'})
        with m, r:
            with self.assertRaisesRegex(rekey.Abort, 'не принял') as cm:
                self.run_rekey(gh)
        self.assertNotIsInstance(cm.exception, rekey.Unknown)
        self.assertEqual(self.env(), ENV_TEXT)
        self.assertEqual(self.leftovers(), [])

    def test_lost_applied_late_recheck(self):
        """Таймаут: первая проверка видит старую соль, GitHub применил позже — повторная проверка видит новую: принято."""
        gh = make_gh()
        m, r = self._lost(True, lambda g: {})
        real = rekey.salt_verdict
        calls = []
        def sv(*a):
            calls.append(1)
            return False if len(calls) == 1 else real(*a)
        with m, r, mock.patch.object(rekey, 'salt_verdict', sv):
            self.assertEqual(self.run_rekey(gh), 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.env(), ENV_TEXT.replace('RADAR_PASSWORD=' + OLD, 'RADAR_PASSWORD=' + NEW))

    def test_lost_read_fails_unknown(self):
        """Ответ потерян, соль на main прочитать не удалось — неизвестно: env не тронут, временный файл сохранён, есть проверка соли."""
        gh = make_gh()
        m, r = self._lost(True, None, read_fail=True)
        with m, r:
            with self.assertRaisesRegex(rekey.Abort, 'Неизвестно') as cm:
                self.run_rekey(gh)
        msg = str(cm.exception)
        self.assertEqual(self.env(), ENV_TEXT)
        self.assertEqual(len(self.leftovers()), 1)
        new_salt = json.loads(gh.tip()['data.enc.json'])['salt']
        self.assertIn('curl -fsSL', msg)
        self.assertIn('contents/data.enc.json?ref=main', msg)
        self.assertIn(new_salt[:8], msg)
        self.assertIn('sudo mv ', msg)
        self.assertNotIn(NEW, msg)
        self.assertNotIn('Bearer', msg, 'токен не выводится')
        self.assertEqual([c for c in self.calls if c[0] == 'start'], [], 'при неясном исходе робот и бот не запускаются')
        self.assertIn('systemctl start', msg)

    def test_lost_foreign_salt_unknown(self):
        """Соль на main ни новая, ни старая — неизвестно."""
        gh = make_gh()
        m, r = self._lost(False, lambda g: {'data.enc.json': enc({'x': 1}, 'другой-пароль-123', OTHER_SALT)})
        with m, r:
            with self.assertRaises(rekey.Abort) as cm:
                self.run_rekey(gh)
        self.assertIn('Неизвестно', str(cm.exception))
        self.assertEqual(self.env(), ENV_TEXT)
        self.assertEqual(len(self.leftovers()), 1)

    def test_systemctl_show_fails(self):
        """systemctl show не ответил — состояние неизвестно, смена отменяется, ничего не меняется."""
        gh = make_gh()
        real = rekey.systemctl

        def broken(*a):
            if a[0] == 'show' and a[-1] == 'tender-radar.service':
                return mock.Mock(returncode=1, stdout='')
            return real(*a)
        with mock.patch.object(rekey, 'systemctl', broken):
            with self.assertRaisesRegex(rekey.Abort, 'состояние'):
                self.run_rekey(gh)
        self.assertEqual(gh.n, 0)
        self.assertEqual(self.env(), ENV_TEXT)
        self.assertEqual(self.active, {'tender-radar.timer', 'tender-radar-poll.timer', 'tender-radar-kontur.timer', 'tender-radar-daily.timer', 'tender-radar-tg.service'}, 'всё запущено обратно')
        self.assertFalse(self.lock_held())

    def test_dry_run(self):
        gh = make_gh()
        before = dict(gh.tip())
        self.pw = iter([])  # пароль не спрашивается
        self.assertEqual(self.run_rekey(gh, dry_run=True), 0)
        self.assertEqual(gh.tip(), before)
        self.assertEqual(gh.n, 0)
        self.assertEqual(self.env(), ENV_TEXT)
        self.assertEqual(self.leftovers(), [])
        self.assertFalse([c for c in self.calls if c[0] in ('stop', 'start')], 'службы не трогаются')

    def test_dry_run_bad_password(self):
        gh = make_gh()
        with open(self.envf, 'w') as fh:
            fh.write(ENV_TEXT.replace(OLD, 'не-тот-пароль-1'))
        with self.assertRaises(rekey.Abort):
            self.run_rekey(gh, dry_run=True)

    def test_not_root(self):
        with mock.patch.object(rekey.os, 'geteuid', return_value=1000):
            with self.assertRaises(rekey.Abort):
                self.run_rekey(make_gh())

    def test_password_rules(self):
        c = rekey.check_new_pw
        self.assertIsNone(c(NEW, NEW, OLD))
        self.assertIsNone(c('Пароль-сайта-2026', 'Пароль-сайта-2026', OLD))
        self.assertTrue(c(NEW, NEW + 'x', OLD))        # не совпадают
        self.assertTrue(c('Short-1', 'Short-1', OLD))  # короткий
        self.assertTrue(c(OLD, OLD, OLD))              # как старый
        for bad in ('parol s probelom1', 'parol$HOME12345', "parol'kavychka1", 'parol;reboot123', 'parol`id`12345', '~parol1234567'):
            self.assertTrue(c(bad, bad, OLD), bad)

    def test_password_not_printed(self):
        gh = make_gh()
        self.run_rekey(gh)
        self.assertIn('Выйти', self.out.getvalue())
        self.assertNotIn(NEW, self.out.getvalue())
        self.assertNotIn(OLD, self.out.getvalue())

    def test_env_quoted_and_missing_newline(self):
        lines = ['A=1\n', 'RADAR_PASSWORD="старый"\n', 'B=2']
        self.assertEqual(rekey.replace_line(lines, 'RADAR_PASSWORD', 'n'), ['A=1\n', 'RADAR_PASSWORD=n\n', 'B=2'])
        with open(self.envf, 'w') as fh:
            fh.write('RADAR_PASSWORD="' + OLD + '"\nGITHUB_TOKEN=t\n')
        self.assertEqual(rekey.read_env(self.envf)[1]['RADAR_PASSWORD'], OLD)


class TestGitHubApi(unittest.TestCase):
    """Реальный класс GitHub на поддельном HTTP: один коммит поверх base, main переносится без force."""

    def test_calls(self):
        log = []

        class R:
            def __init__(s, code, j=None, content=b''):
                s.status_code, s._j, s.content = code, j, content
            def json(s):
                return s._j

        class Http:
            def get(s, u, **k):
                log.append(('GET', u, k.get('params')))
                if u.endswith('git/ref/heads/main'):
                    return R(200, {'object': {'sha': 'B'}})
                if u.endswith('git/commits/B'):
                    return R(200, {'tree': {'sha': 'T0'}})
                if u.endswith('contents/found.enc.json') or u.endswith('contents/nodir'):
                    return R(404)
                if u.endswith('contents/protocols'):
                    return R(200, [{'name': 'a.enc.json', 'type': 'file', 'size': 1234}, {'name': 'sub', 'type': 'dir'}])
                return R(200, content=b'raw')
            def post(s, u, json=None, **k):
                log.append(('POST', u, json))
                return R(201, {'sha': 'S%d' % len(log)})
            def patch(s, u, json=None, **k):
                log.append(('PATCH', u, json))
                return R(422) if json['sha'] == 'bad' else R(200, {})
        g = rekey.GitHub('o/r', 'tok', Http())
        self.assertEqual(g.head(), 'B')
        self.assertIsNone(g.read('found.enc.json', 'B'))
        self.assertEqual(g.read('data.enc.json', 'B'), b'raw')
        self.assertEqual(g.list('protocols', 'B'), {'a.enc.json': 1234})
        self.assertEqual(g.list('nodir', 'B'), {}, 'папки нет (протоколов ещё не было) — пустой словарь, не список')
        old_dir, rekey.PROTO_DIR = rekey.PROTO_DIR, 'nodir'
        try:
            self.assertEqual(rekey.proto_list(g, 'B'), [], 'нет папки протоколов — перешифровывать нечего (было: AttributeError)')
        finally:
            rekey.PROTO_DIR = old_dir
        self.assertEqual(log[-1][2], {'ref': 'B'})
        sha = g.commit('B', {'data.enc.json': b'{"x":1}'}, 'm')
        blob = [x for x in log if x[1].endswith('git/blobs')][0][2]
        self.assertEqual(base64.b64decode(blob['content']), b'{"x":1}')
        tree = [x for x in log if x[1].endswith('git/trees')][0][2]
        self.assertEqual(tree['base_tree'], 'T0')
        com = [x for x in log if x[1].endswith('git/commits')][0][2]
        self.assertEqual(com['parents'], ['B'])
        # blob заранее (файлы протоколов по одному) и коммит со ссылкой на него
        n0 = len(log)
        bsha = g.blob(b'P')
        self.assertEqual(base64.b64decode(log[n0][2]['content']), b'P')
        g.commit('B', {}, 'm', blobs={'protocols/a.enc.json': bsha})
        tree2 = [x for x in log[n0:] if x[1].endswith('git/trees')][0][2]
        self.assertEqual(tree2['tree'], [{'path': 'protocols/a.enc.json', 'mode': '100644', 'type': 'blob', 'sha': bsha}])
        self.assertEqual(len([x for x in log[n0:] if x[1].endswith('git/blobs')]), 1, 'blob не пишется второй раз')
        self.assertTrue(g.move_main(sha))
        self.assertFalse(g.move_main('bad'))
        self.assertTrue(all(x[2]['force'] is False for x in log if x[0] == 'PATCH'))


class TestRelayAfterRestart(unittest.TestCase):
    """После перезапуска tender-radar-tg ключ ретранслятора выводится из нового пароля и новой соли и выкладывается."""

    def test_new_salt_republished(self):
        from radar import tgbot
        salt = os.urandom(16)
        raw = json.dumps(crypto.encrypt_obj({'tenders': []}, NEW, salt)).encode()
        fresh = {'salt': None, 'iter': None, 'key': None, 'at': 0.0, 'etag': None, 'pub': None, 'pause': 0.0, 'tries': {}, 'writes': []}
        pub = []
        with mock.patch.object(crypto, 'ITER', 1000), mock.patch.dict(tgbot._RELAY, fresh), \
                mock.patch.object(tgbot, 'gh_get', return_value=(raw, 'sha')), \
                mock.patch.object(tgbot, '_relay_publish', lambda: pub.append(tgbot.relay_salt_fp(tgbot._RELAY['salt']))):
            key = tgbot._relay_salt_(NEW, False)
        self.assertEqual(key, tgbot.relay_key(NEW, salt))
        self.assertEqual(pub, [tgbot.relay_salt_fp(salt)])


INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'index.html')
CHROME = shutil.which('google-chrome') or ('/usr/bin/google-chrome' if os.path.exists('/usr/bin/google-chrome') else None)


def chrome_eval(page):
    """Страница в Chrome без окна; возвращает JSON, отправленный ею POST-ом на /r (как в test_relay.py)."""
    import http.server, queue, subprocess, threading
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
    p = subprocess.Popen([CHROME, '--headless=new', '--disable-gpu', '--no-sandbox', '--no-first-run', '--user-data-dir=' + prof,
                          f'http://127.0.0.1:{srv.server_port}/'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        return json.loads(q.get(timeout=90))
    finally:
        p.kill(); p.wait(); srv.shutdown(); srv.server_close(); shutil.rmtree(prof, ignore_errors=True)


class TestSiteSaltGuard(unittest.TestCase):
    """index.html: прямым токеном не пишем state/templates старым ключом, если соль на GitHub сменилась (#18)."""

    def setUp(self):
        with open(INDEX, encoding='utf-8') as fh:
            self.html = fh.read()

    def test_guard_in_writers(self):
        import re
        push = self.html[self.html.index('async function ghPush'):]
        push = push[:push.index('repoPut(')]
        self.assertIn('await ghPull(true);if(saltChanged({salt:ghSalt}))return;', push)
        tpl = self.html[self.html.index('async function pushTpls'):]
        tpl = tpl[:tpl.index('repoPut(')]
        self.assertIn('if(saltChanged(e))return;', tpl, 'проверка соли до записи шаблонов')
        self.assertIn('ghSha=g.sha;ghSalt=e.salt', self.html)
        v = self.html[self.html.index('async function vFetch'):self.html.index('"vault-access.json"')]
        self.assertNotIn('saltChanged', v, 'vault.enc.json на своём пароле — соль сайта к нему не относится')

    @unittest.skipUnless(CHROME, 'нет Chrome — JS не проверяется')
    def test_js(self):
        import re
        scripts = re.findall(r'<script(?:\s[^>]*)?>(.*?)</script>', self.html, re.S)
        fn = re.search(r'function saltChanged\(e\)\{.*?\n', self.html)[0]
        page = ('<!DOCTYPE html><meta charset="utf-8"><script>(async()=>{const out={};try{'
                f'out.parse={json.dumps(scripts)}.map(s=>{{try{{new Function(s);return "ok"}}catch(e){{return String(e)}}}});'
                'let ghTok="t",RELAY_URL="u",enc={salt:"NEW"},KK="radar-key-v1",toasts=[];const toast=t=>toasts.push(t);'
                'const useRelay=()=>!ghTok&&!!RELAY_URL;' + fn +
                'localStorage.setItem(KK,"x");window.setTimeout=()=>0;'
                'out.same=saltChanged({salt:"NEW"});out.none=saltChanged(null);out.kept=localStorage.getItem(KK);'
                'ghTok="";out.relay=saltChanged({salt:"OLD"});ghTok="t";'
                'out.changed=saltChanged({salt:"OLD"});out.gone=localStorage.getItem(KK);out.toasts=toasts;'
                '}catch(e){out.err=String(e.stack||e)}await fetch("/r",{method:"POST",body:JSON.stringify(out)})})();</script>')
        r = chrome_eval(page)
        self.assertNotIn('err', r, r.get('err'))
        self.assertEqual(set(r['parse']), {'ok'}, r['parse'])
        self.assertFalse(r['same']); self.assertFalse(r['none']); self.assertEqual(r['kept'], 'x')
        self.assertFalse(r['relay'], 'через ретранслятор не проверяем (сервер отклонит сам)')
        self.assertTrue(r['changed']); self.assertIsNone(r['gone'])
        self.assertEqual(r['toasts'], ['Пароль сайта сменён — войдите заново'])


if __name__ == '__main__':
    unittest.main()
