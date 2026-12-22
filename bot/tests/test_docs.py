"""Кнопка «Документация»: сбор архива без сети (поддельная сессия), лимиты, ошибка площадки, кэш 24 ч, очистка, запрос с сайта,
разметка и JS сайта. Журнал — только числа и коды."""
import base64, io, json, re, logging, os, sys, tempfile, time, unittest, zipfile
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ['RADAR_BASE'] = tempfile.mkdtemp()
from radar import docs, notify, archive
from test_rekey import CHROME, chrome_eval

notify._resolve = lambda host, port: ['93.184.216.34']
notify._TEST_PLAIN_GET = True
docs.PAUSE = 0
PAGE = 'https://etp.example/tender/1'


class Resp:
    def __init__(self, code=200, body=b'', ctype='application/pdf', cd=''):
        self.status_code, self.body = code, body
        self.headers = {'content-type': ctype, **({'content-disposition': cd} if cd else {})}

    def iter_content(self, n):
        for i in range(0, len(self.body), n):
            yield self.body[i:i + n]

    def close(self):
        pass


class Sess:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, **kw):
        self.calls.append(url)
        r = self.pages.get(url)
        if r is None:
            raise ConnectionError('нет сети')
        return r


def html(*hrefs):
    return Resp(body=('<html><body>' + ''.join(f'<a href="{h}">{l}</a>' for h, l in hrefs) + '</body></html>').encode(), ctype='text/html')


def names(z):
    return sorted(zipfile.ZipFile(io.BytesIO(z)).namelist())


class T(unittest.TestCase):
    def test_build(self):
        inner = b'PK\x03\x04inner'
        s = Sess({PAGE: html(('/f/tz.pdf', 'ТЗ'), ('/f/a.zip', 'Архив'), ('/f/tz2.pdf', 'ТЗ'), ('/x.html', 'не файл')),
                  'https://etp.example/f/tz.pdf': Resp(body=b'%PDF-1', cd='attachment; filename="tz.pdf"'),
                  'https://etp.example/f/tz2.pdf': Resp(body=b'%PDF-2', cd='attachment; filename="tz.pdf"'),
                  'https://etp.example/f/a.zip': Resp(body=inner, ctype='application/zip')})
        r = docs.make(s, [PAGE])
        self.assertTrue(r['ok'], r)
        self.assertEqual((r['n'], r['miss']), (3, 0))
        self.assertEqual(names(r['zip']), ['a.zip', 'tz (2).pdf', 'tz.pdf'])  # одинаковые имена не затираются
        self.assertEqual(zipfile.ZipFile(io.BytesIO(r['zip'])).read('a.zip'), inner)  # вложенный архив — как есть

    def test_limits(self):
        links = [(f'f{i}', f'https://etp.example/f{i}.pdf') for i in range(40)]
        pages = {f'https://etp.example/f{i}.pdf': Resp(body=b'x' * 10) for i in range(40)}
        pg = html(*[(u, l) for l, u in links])
        s = Sess({PAGE: pg, **pages})
        r = docs.make(s, [PAGE])
        self.assertEqual((r['links'], r['n']), (30, 30))  # не больше 30 файлов
        with mock.patch.object(docs, 'MAX_FILE', 100), mock.patch.object(docs, 'MAX_TOTAL', 250):
            s = Sess({PAGE: html(('/a.pdf', 'a'), ('/b.pdf', 'b'), ('/c.pdf', 'c'), ('/d.pdf', 'd')),
                      'https://etp.example/a.pdf': Resp(body=b'a' * 101),   # больше предела на файл
                      'https://etp.example/b.pdf': Resp(body=b'b' * 100),
                      'https://etp.example/c.pdf': Resp(body=b'c' * 100),
                      'https://etp.example/d.pdf': Resp(body=b'd' * 100)})   # не помещается в 250 общих
            r = docs.make(s, [PAGE])
            self.assertTrue(r['ok'])
            self.assertEqual((r['n'], r['miss']), (2, 2))
            self.assertLessEqual(sum(i.file_size for i in zipfile.ZipFile(io.BytesIO(r['zip'])).infolist()), 250)

    def test_errors(self):
        # площадка отдаёт страницу входа вместо файла
        s = Sess({PAGE: html(('/a.pdf', 'a')), 'https://etp.example/a.pdf': Resp(body=b'<html>login</html>', ctype='text/html')})
        self.assertEqual(docs.make(s, [PAGE])['err'], 'login')
        # страница закупки сама требует вход (проверка браузера без решения)
        s = Sess({PAGE: Resp(body=b'<html><script id="anubis_challenge" type="application/json">{}</script></html>', ctype='text/html')})
        with mock.patch('radar.anubis.solve', return_value=(False, 'x')):
            self.assertEqual(docs.make(s, [PAGE])['err'], 'login')
        # страница не открылась / нет файлов
        self.assertEqual(docs.make(Sess({PAGE: Resp(code=403, ctype='text/html')}), [PAGE])['err'], 'page')
        self.assertEqual(docs.make(Sess({PAGE: html(('/x.html', 'x'))}), [PAGE])['err'], 'none')
        # адрес во внутренней сети не открывается
        with mock.patch.object(notify, '_resolve', lambda h, p: ['10.0.0.5']):
            self.assertEqual(docs.make(Sess({PAGE: html()}), [PAGE])['err'], 'page')

    def test_hash(self):
        h = docs.doc_hash('eis-1', 'c2FsdA==')
        self.assertRegex(h, r'^[0-9a-f]{20}$')
        self.assertNotEqual(h, docs.doc_hash('eis-2', 'c2FsdA=='))
        self.assertNotEqual(h, docs.doc_hash('eis-1', 'b3RoZXI='))
        self.assertNotIn('eis-1', h)


class FakeGH:
    """Минимальный GitHub API в памяти: ветка docs (contents + git data). Любой запрос не к ветке docs — ошибка теста."""

    def __init__(self, branch=True):
        self.f, self.puts, self.dels, self.commits, self.branch, self.sizes = {}, [], [], [], branch, {}

    def _m(self, code, js=None):
        m = mock.Mock(status_code=code)
        m.json = lambda: js
        m.raise_for_status = lambda: None
        return m

    def get(self, url, headers=None, params=None, timeout=0):
        tail = url.split('/repos/o/r/')[1]
        if tail == 'git/ref/heads/docs':
            return self._m(200 if self.branch else 404, {})
        p = tail.split('contents/')[1]
        assert (params or {}).get('ref') == 'docs', 'чтение не из ветки docs'
        if p == '':
            return self._m(200, [{'name': k, 'sha': 's' + k, 'type': 'file', 'size': self.sizes.get(k, len(v))} for k, v in self.f.items()])
        if p in self.f:
            return self._m(200, {'sha': 's' + p, 'content': base64.b64encode(self.f[p]).decode()})
        return self._m(404)

    def put(self, url, headers=None, json=None, timeout=0):
        assert json['branch'] == 'docs', 'запись не в ветку docs'
        assert self.branch, 'ветки нет'
        p = url.split('/contents/')[1]
        self.f[p] = base64.b64decode(json['content'])
        self.puts.append(p)
        return self._m(200)

    def post(self, url, headers=None, json=None, timeout=0):
        tail = url.split('/repos/o/r/')[1]
        if tail == 'git/blobs':
            return self._m(201, {'sha': 'blob-readme'})
        if tail == 'git/trees':
            self.tree = json['tree']
            return self._m(201, {'sha': 'tree1'})
        if tail == 'git/commits':
            assert json['parents'] == [] and json['tree'] == 'tree1', 'коммит не orphan'
            self.commits.append(json)
            return self._m(201, {'sha': 'commit1'})
        if tail == 'git/refs':
            assert json['ref'] == 'refs/heads/docs'
            self.branch = True
            return self._m(201, {})
        raise AssertionError(tail)

    def patch(self, url, headers=None, json=None, timeout=0):
        assert url.endswith('git/refs/heads/docs') and json['force'] is True
        if not self.branch:
            return self._m(404)
        keep = {t['path'] for t in self.tree}
        self.f = {k: v for k, v in self.f.items() if k in keep}
        return self._m(200, {})


class Src:
    def __init__(self, sess):
        self._s = sess

    def session(self):
        return self._s


class TServer(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGH()
        docs._last_fail.clear()
        docs._branch_ok[0] = False
        p = mock.patch.multiple(docs.requests, get=self.gh.get, put=self.gh.put, post=self.gh.post, patch=self.gh.patch)
        p.start()
        self.addCleanup(p.stop)
        self.sess = Sess({PAGE: html(('/a.pdf', 'a')), 'https://etp.example/a.pdf': Resp(body=b'%PDF')})
        self.urls = lambda pw, tid: ([PAGE] if tid == 'eis-1' else [], 'c2FsdA==')

    def run_one(self, tid='eis-1', req='R1'):
        return docs.process('o/r', 'pw', tid, Src(self.sess), urls_of=self.urls, req=req)

    def test_publish_and_cache(self):
        h = docs.doc_hash('eis-1', 'c2FsdA==')
        self.assertEqual(self.run_one(), 'ok')
        self.assertEqual(self.gh.puts, [f'{h}.zip', f'{h}.json'])  # zip раньше статуса, имена без номера, без шифрования
        self.assertEqual(names(self.gh.f[f'{h}.zip']), ['a.pdf'])
        st = json.loads(self.gh.f[f'{h}.json'])
        self.assertTrue(st['ok'] and st['n'] == 1 and set(st) == {'v', 'ok', 'at', 'n', 'size', 'req'})
        self.assertEqual(st['req'], 'R1')
        calls = len(self.sess.calls)
        self.assertEqual(self.run_one(req='R2'), 'cache')
        self.assertEqual(json.loads(self.gh.f[f'{h}.json'])['req'], 'R2')  # повтор в течение 24 ч — готовый архив, площадка не опрашивается
        self.assertEqual(len(self.sess.calls), calls)
        st['at'] = time.time() - 25 * 3600       # старше суток — собирается заново
        self.gh.f[f'{h}.json'] = json.dumps(st).encode()
        self.assertEqual(self.run_one(), 'ok')
        self.assertGreater(len(self.sess.calls), calls)

    def test_failure_status(self):
        h = docs.doc_hash('eis-2', 'c2FsdA==')
        self.assertEqual(self.run_one('eis-2'), 'unknown')
        st = json.loads(self.gh.f[f'{h}.json'])
        self.assertEqual((st['ok'], st['err']), (False, 'unknown'))
        self.assertNotIn(f'{h}.zip', self.gh.f)
        self.assertEqual(self.run_one('eis-2', 'R2'), 'wait')  # частые повторы после ошибки не нагружают площадку
        st = json.loads(self.gh.f[f'{h}.json'])             # старый статус заменён: сайт видит ответ на свой запрос
        self.assertEqual((st['err'], st['req']), ('wait', 'R2'))

    def test_cleanup_recreates_branch(self):
        now = time.time()
        mk = lambda ago: json.dumps({'ok': True, 'at': now - ago}).encode()
        self.gh.f.update({'old.zip': b'z', 'old.json': mk(8 * 86400), 'new.zip': b'z', 'new.json': mk(6 * 86400), 'lone.zip': b'z',
                          'README.md': b'r'})
        self.assertEqual(docs.cleanup('o/r', now), 2)
        self.assertEqual(sorted(t['path'] for t in self.gh.tree), ['README.md', 'new.json', 'new.zip'])
        self.assertEqual(len(self.gh.commits), 1)          # один orphan-коммит, без родителей
        self.assertEqual(sorted(self.gh.f), ['README.md', 'new.json', 'new.zip'])
        self.assertEqual(docs.cleanup('o/r', now), 0)      # всё живое — ветку не трогаем
        self.assertEqual(len(self.gh.commits), 1)

    def test_cleanup_by_size(self):
        now = time.time()
        self.gh.f.update({'a.zip': b'z', 'a.json': json.dumps({'ok': True, 'at': now}).encode()})
        self.gh.sizes['a.zip'] = 301 * 1024 * 1024
        docs.cleanup('o/r', now)
        self.assertEqual(sorted(t['path'] for t in self.gh.tree), ['README.md'])  # живые тоже не помещаются — ветка сброшена

    def test_branch_created_orphan(self):
        self.gh.branch = False
        h = docs.doc_hash('eis-1', 'c2FsdA==')
        self.assertEqual(self.run_one(), 'ok')
        self.assertEqual(len(self.gh.commits), 1)           # ветка создана orphan-коммитом до первой записи
        self.assertIn(f'{h}.zip', self.gh.f)

    def test_log_has_no_ids_or_urls(self):
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        logging.getLogger('radar').addHandler(h)
        logging.getLogger('radar').setLevel(logging.INFO)
        try:
            self.run_one()
        finally:
            logging.getLogger('radar').removeHandler(h)
        out = buf.getvalue()
        self.assertIn('Документация:', out)
        for bad in ('eis-1', 'etp.example', 'a.pdf', 'http'):
            self.assertNotIn(bad, out)


class TRequest(unittest.TestCase):
    def test_pending_docs(self):
        body = json.dumps({'numbers': [], 'queries': [], 'docs': ['eis-1', 'bad id', 5, 'x/y']}).encode()
        r = mock.Mock(status_code=200, headers={})
        r.json = lambda: {'content': base64.b64encode(body).decode(), 'sha': 'abc'}
        with mock.patch.object(archive.requests, 'get', return_value=r):
            self.assertEqual(archive.pending('o/r'), ([], [], 'abc', ['eis-1'], ''))

    def test_serve_site_hands_off(self):
        os.environ['RADAR_PASSWORD'] = 'pw'
        with mock.patch.object(archive, 'pending', return_value=([], [], 'sha', ['eis-1'], '2026-12-22T10:00:00Z')), \
                mock.patch.object(archive, 'done') as done, mock.patch.object(archive, 'lookup') as lk, \
                mock.patch.object(docs, 'submit') as sub:
            archive.serve_site('o/r', object(), None)
        lk.assert_not_called()
        done.assert_called_once_with('o/r', 'sha')       # запрос удалён сразу: сбор идёт в фоне
        sub.assert_called_once()
        self.assertEqual(sub.call_args[0][2], ['eis-1'])
        self.assertEqual(sub.call_args[1]['req'], '2026-12-22T10:00:00Z')


class TQueue(unittest.TestCase):
    def setUp(self):
        docs._busy.clear()
        while not docs._jobs.empty():
            docs._jobs.get_nowait()
        p = mock.patch.object(docs.threading, 'Thread')
        self.th = p.start()
        self.th.return_value.is_alive.return_value = True
        self.addCleanup(p.stop)
        docs._worker[0] = None

    def test_unknown_and_full(self):
        known = lambda pw, ids: [i for i in ids if i != 'zzz']
        docs.submit('o/r', 'pw', ['a', 'zzz', 'b'], None, req='R', known_of=known)
        self.assertEqual([docs._jobs.get_nowait() for _ in range(2)], [('a', 'R'), ('b', 'R')])  # чужой id не поставлен
        docs._busy.clear()
        with mock.patch.object(docs, 'QUEUE_MAX', 20), mock.patch.object(docs, '_jobs', docs.queue.Queue(maxsize=2)):
            buf = io.StringIO()
            h = logging.StreamHandler(buf)
            logging.getLogger('radar').addHandler(h)
            logging.getLogger('radar').setLevel(logging.INFO)
            try:
                docs.submit('o/r', 'pw', ['a', 'b', 'c'], None, known_of=lambda pw, ids: ids)
            finally:
                logging.getLogger('radar').removeHandler(h)
            self.assertEqual(docs._jobs.qsize(), 2)
            self.assertIn('пропущено запросов 1', buf.getvalue())
            self.assertNotIn('c', docs._busy)

    def test_worker_exit_vs_submit(self):
        """Поток видит пустую очередь под замком; постановка под тем же замком — нового работника не теряем."""
        docs._jobs.put(('x', ''))
        docs._worker[0] = object()
        calls = []

        def get(timeout=0):
            calls.append(1)
            if len(calls) == 1:
                raise docs.queue.Empty   # таймаут при непустой очереди: поток не выходит
            raise SystemExit
        fake = mock.Mock(get=get, empty=docs._jobs.empty)
        with mock.patch.object(docs, '_jobs', fake), self.assertRaises(SystemExit):
            docs._run('o/r', 'pw', None)
        self.assertEqual(len(calls), 2)
        self.assertIsNotNone(docs._worker[0])  # не обнулён при непустой очереди
        docs._jobs.get_nowait()
        fake2 = mock.Mock(get=mock.Mock(side_effect=docs.queue.Empty), empty=docs._jobs.empty)
        with mock.patch.object(docs, '_jobs', fake2):
            docs._run('o/r', 'pw', None)           # очередь пуста — поток выходит и сбрасывает себя
        self.assertIsNone(docs._worker[0])


class TSite(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(os.path.dirname(__file__), '..', '..', 'index.html'), encoding='utf-8') as fh:
            self.html = fh.read()

    def test_markup(self):
        h = self.html
        for needle in ('data-doc=', 'Готовлю архив…', 'Скачать архив (', 'Площадка не отдаёт документы без входа — откройте закупку на площадке',
                       'raw.githubusercontent.com', '"Документация "', '|docs|'):
            self.assertIn(needle, h, needle)
        self.assertIn('${docBtn(t,kont)}', h)
        # поиск по номеру не стирает запросы документации в requests/find.json
        self.assertIn('docs:dc', h)
        self.assertIn('Number(s.n)', h)
        self.assertIn('st.req>=myAt', h)
        self.assertIn('/docs/"', h)  # архивы читаются из ветки docs, не из main
        self.assertNotIn('/main/docs/', h)

    def test_csp_allows_raw(self):
        """CSP connect-src разрешает origin, с которого сайт качает архивы (DOCRAW)."""
        origin = re.search(r'DOCRAW="(https://[^/"]+)', self.html)[1]
        csp = re.search(r'Content-Security-Policy" content="([^"]+)"', self.html)[1]
        conn = re.search(r'connect-src ([^;]+)', csp)[1].split()
        self.assertIn(origin, conn)

    @unittest.skipUnless(CHROME, 'нет Chrome — JS не проверяется')
    def test_hash_matches_server(self):
        """docHash сайта даёт то же имя файла, что docs.doc_hash робота."""
        src = self.html[self.html.index('async function docHash'):self.html.index('function docBtn')]
        page = ('<script>const enc={salt:"c2FsdA=="};' + src + '(async()=>{const out={};try{out.h=await docHash("eis-1")}catch(e){out.err=String(e)}'
                'await fetch("/r",{method:"POST",body:JSON.stringify(out)})})();</script>')
        r = chrome_eval(page)
        self.assertEqual(r.get('h'), docs.doc_hash('eis-1', 'c2FsdA=='), r)


if __name__ == '__main__':
    unittest.main()
