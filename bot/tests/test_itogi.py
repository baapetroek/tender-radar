"""Кнопка «Итоги»: сбор итогов без сети (подмена result_for и сессии), шифрование архива, статусы, лимиты, очередь, запрос с сайта,
разметка и JS сайта. Журнал — только числа и коды."""
import base64, io, json, logging, os, sys, tempfile, time, unittest, zipfile
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ['RADAR_BASE'] = tempfile.mkdtemp()
from radar import docs, itogi, notify, archive, sources as S
from radar.crypto import decrypt_obj
from test_rekey import CHROME, chrome_eval
from test_docs import Resp, Sess, FakeGH, Src, html, names

notify._resolve = lambda host, port: ['93.184.216.34']
notify._TEST_PLAIN_GET = True
docs.PAUSE = itogi.PAUSE = 0
PAST = '2020-01-01T10:00:00+03:00'
EISP = 'https://zakupki.gov.ru/epz/order/notice/ea44/view/supplier-results.html?regNumber=1'
EISF = 'https://zakupki.gov.ru/44fz/filestore/public/1.0/download/priz/file.html?uid=AB'
SALT = b'0123456789abcdef'
SALT_B64 = base64.b64encode(SALT).decode()


def tender(**kw):
    return {'id': 'eis-1', 'number': '123', 'url': 'https://etp.example/t/1', 'deadline': PAST, **kw}


def prots(*urls):
    return {'stage': 'Определение поставщика завершено', 'protocols': [{'name': f'Протокол {i}', 'url': u, 'final': False} for i, u in enumerate(urls)]}


def run_make(res, pages, t=None, expand=None):
    with mock.patch.object(S, 'result_for', return_value=res):
        return itogi.make(Sess(pages), t or tender(), expand=expand)


class TMake(unittest.TestCase):
    def test_files_and_names(self):
        u1, u2 = 'https://etp.example/p/1.pdf', 'https://etp.example/p/2.pdf'
        r = run_make(prots(u1, u2), {u1: Resp(body=b'%PDF-1', cd='attachment; filename="prot.pdf"'),
                                     u2: Resp(body=b'%PDF-2', cd='attachment; filename="prot.pdf"')})
        self.assertTrue(r['ok'], r)
        self.assertEqual((r['n'], names(r['zip'])), (2, ['prot (2).pdf', 'prot.pdf']))

    def test_eis_page_expanded_with_shared_function(self):
        calls = []

        def expand(sess, url, pages, deadline=None, first_html=None):
            calls.append((url, pages[0], bool(first_html)))
            return [{'name': 'Итоговый протокол.pdf', 'url': EISF}]
        r = run_make(prots(EISP), {EISP: html(('/x', 'x')), EISF: Resp(body=b'%PDF-9')}, expand=expand)
        self.assertTrue(r['ok'], r)
        self.assertEqual(names(r['zip']), ['Итоговый протокол.pdf'])
        self.assertEqual(calls, [(EISP, itogi.PAGES, True)])  # страница передана готовой, второй раз не запрашивается

    def test_eis_page_without_files(self):
        r = run_make(prots(EISP), {EISP: html(('/x', 'x'))}, expand=lambda *a, **k: [])
        self.assertEqual((r['ok'], r['err']), (False, 'none'))

    def test_open_by_deadline_no_network(self):
        with mock.patch.object(S, 'result_for', side_effect=AssertionError('сеть')):
            r = itogi.make(Sess({}), tender(deadline='2999-01-01T10:00:00+03:00'))
        self.assertEqual((r['ok'], r['err']), (False, 'open'))

    def test_open_by_stage_and_none(self):
        r = run_make({'stage': 'Подача заявок', 'protocols': []}, {}, tender(deadline=''))
        self.assertEqual(r['err'], 'open')
        r = run_make({'stage': 'Определение поставщика завершено', 'protocols': []}, {})
        self.assertEqual(r['err'], 'none')

    def test_result_for_fails(self):
        with mock.patch.object(S, 'result_for', side_effect=ConnectionError('x')):
            self.assertEqual(itogi.make(Sess({}), tender())['err'], 'net')

    def test_errors_map(self):
        u = 'https://etp.example/p/1.pdf'
        self.assertEqual(run_make(prots(u), {u: Resp(code=403)})['err'], 'login')
        self.assertEqual(run_make(prots(u), {u: html(('/a', 'b'))})['err'], 'login')   # страница входа вместо файла
        self.assertEqual(run_make(prots(u), {})['err'], 'net')
        with mock.patch.object(itogi, 'MAX_FILE', 3):
            self.assertEqual(run_make(prots(u), {u: Resp(body=b'%PDF-123456')})['err'], 'size')

    def test_limits(self):
        urls = [f'https://etp.example/p/{i}.pdf' for i in range(10)]
        pages = {u: Resp(body=b'%PDF-' + b'x' * 20) for u in urls}
        with mock.patch.object(itogi, 'MAX_FILES', 3):
            self.assertEqual(run_make(prots(*urls), pages)['n'], 3)
        with mock.patch.object(itogi, 'MAX_TOTAL', 60):      # третий файл не помещается — пропущен, остальное собрано
            r = run_make(prots(*urls), pages)
            self.assertTrue(r['ok'] and r['n'] == 2 and r['errs'].get('size') == 8, r)
        with mock.patch.object(itogi, 'MAX_LINKS', 2):
            self.assertEqual(run_make(prots(*urls), pages)['links'], 2)

    def test_time_limit(self):
        u = 'https://etp.example/p/1.pdf'
        with mock.patch.object(S, 'result_for', return_value=prots(u)):
            r = itogi.make(Sess({u: Resp(body=b'%PDF')}), tender(), until=time.time() - 1)
        self.assertFalse(r['ok'])

    def test_non_http_and_blocked_urls_skipped(self):
        r = run_make(prots('file:///etc/passwd', 'ftp://x/y', 'http://127.0.0.1/x.pdf'), {})
        self.assertEqual((r['ok'], r['links']), (False, 1))  # file/ftp отброшены до скачивания; http-адрес идёт через notify.fetch


class TServer(unittest.TestCase):
    PW = 'pw-test'

    def setUp(self):
        self.gh = FakeGH()
        itogi._last_fail.clear()
        docs._branch_ok[0] = False
        p = mock.patch.multiple(docs.requests, get=self.gh.get, put=self.gh.put, post=self.gh.post, patch=self.gh.patch)
        p.start()
        self.addCleanup(p.stop)
        self.u = 'https://etp.example/p/1.pdf'
        self.sess = Sess({self.u: Resp(body=b'%PDF-secret-protocol')})
        self.tof = lambda pw, tid: (tender(id=tid) if tid == 'eis-1' else None, SALT)
        p2 = mock.patch.object(S, 'result_for', return_value=prots(self.u))
        p2.start()
        self.addCleanup(p2.stop)

    def run_one(self, tid='eis-1', req='R1'):
        return itogi.process('o/r', self.PW, tid, Src(self.sess), tender_of=self.tof, req=req)

    def test_hash_prefix_and_salt(self):
        h = itogi.itogi_hash('eis-1', SALT_B64)
        self.assertRegex(h, r'^i[0-9a-f]{20}$')
        self.assertNotEqual(h[1:], docs.doc_hash('eis-1', SALT_B64))
        self.assertNotEqual(h, itogi.itogi_hash('eis-1', 'other'))

    def test_encrypted_publish(self):
        h = itogi.itogi_hash('eis-1', SALT_B64)
        self.assertEqual(self.run_one(), 'ok')
        self.assertEqual(self.gh.puts, [f'{h}.enc.json', f'{h}.json'])   # архив раньше статуса
        raw = self.gh.f[f'{h}.enc.json']
        self.assertNotIn(b'secret-protocol', raw)
        self.assertNotIn(b'PK\x03\x04', raw)
        E = json.loads(raw)
        self.assertEqual(base64.b64decode(E['salt']), SALT)                # соль данных, как у protocols/*.enc.json
        o = decrypt_obj(E, self.PW)
        self.assertEqual(set(o), {'name', 'type', 'b64'})
        self.assertEqual(names(base64.b64decode(o['b64'])), ['Протокол 0.pdf'])  # имя без заголовка — подпись ссылки + расширение по типу
        with self.assertRaises(Exception):
            decrypt_obj(E, 'wrong')
        self.assertFalse([k for k in self.gh.f if k.endswith('.zip')])   # открытого zip нет
        st = json.loads(self.gh.f[f'{h}.json'])
        self.assertEqual(set(st), {'v', 'ok', 'at', 'n', 'size', 'req'})
        self.assertTrue(all(isinstance(v, (int, float, bool)) or k == 'req' for k, v in st.items()))
        self.assertNotIn(b'eis-1', self.gh.f[f'{h}.json'])

    def test_cache_and_wait(self):
        h = itogi.itogi_hash('eis-1', SALT_B64)
        self.assertEqual(self.run_one(), 'ok')
        calls = len(self.sess.calls)
        self.assertEqual(self.run_one(req='R2'), 'cache')
        self.assertEqual(json.loads(self.gh.f[f'{h}.json'])['req'], 'R2')
        self.assertEqual(len(self.sess.calls), calls)

    def test_unknown_and_failures(self):
        h = itogi.itogi_hash('zzz', SALT_B64)
        self.assertEqual(self.run_one('zzz'), 'unknown')
        st = json.loads(self.gh.f[f'{h}.json'])
        self.assertEqual((st['ok'], st['err']), (False, 'unknown'))
        self.assertFalse([k for k in self.gh.f if k.endswith('.enc.json')])
        self.assertEqual(self.run_one('zzz', 'R2'), 'wait')
        self.assertEqual(json.loads(self.gh.f[f'{h}.json'])['err'], 'wait')

    def test_open_status(self):
        with mock.patch.object(S, 'result_for', side_effect=AssertionError('сеть')):
            self.tof = lambda pw, tid: (tender(deadline='2999-01-01T00:00:00+03:00'), SALT)
            self.assertEqual(self.run_one(), 'open')
        st = json.loads(self.gh.f[itogi.itogi_hash('eis-1', SALT_B64) + '.json'])
        self.assertEqual(st['err'], 'open')

    def test_no_salt_is_unknown(self):
        self.tof = lambda pw, tid: (tender(), None)
        self.assertEqual(self.run_one(), 'unknown')

    def test_log_has_no_ids_or_urls(self):
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        logging.getLogger('radar').addHandler(h)
        logging.getLogger('radar').setLevel(logging.INFO)
        try:
            self.run_one()
            self.run_one('zzz')
        finally:
            logging.getLogger('radar').removeHandler(h)
        out = buf.getvalue()
        self.assertIn('Итоги:', out)
        for bad in ('eis-1', 'zzz', 'etp.example', 'Протокол', 'http', '123'):
            self.assertNotIn(bad, out)

    def test_cleanup_handles_itogi_pairs(self):
        now = time.time()
        mk = lambda ago: json.dumps({'ok': True, 'at': now - ago}).encode()
        a, b, c = 'i' + 'a' * 20, 'i' + 'b' * 20, 'i' + 'c' * 20
        self.gh.f.update({f'{a}.enc.json': b'z', f'{a}.json': mk(86400), f'{b}.enc.json': b'z', f'{b}.json': mk(8 * 86400),
                          f'{c}.enc.json': b'z', 'README.md': b'r', 'd.zip': b'z', 'd.json': mk(0)})
        self.assertEqual(docs.cleanup('o/r', now), 2)   # старая пара b и сирота c
        self.assertEqual(sorted(t['path'] for t in self.gh.tree), sorted(['README.md', f'{a}.enc.json', f'{a}.json', 'd.zip', 'd.json']))
        self.assertEqual(docs.cleanup('o/r', now), 0)


class TRequest(unittest.TestCase):
    def test_pending_itogi_field(self):
        body = json.dumps({'numbers': [], 'queries': [], 'docs': ['a'], 'itogi': ['eis-1', 'bad id', 5, 'x/y']}).encode()
        r = mock.Mock(status_code=200, headers={})
        r.json = lambda: {'content': base64.b64encode(body).decode(), 'sha': 'abc'}
        with mock.patch.object(archive.requests, 'get', return_value=r):
            self.assertEqual(archive.pending('o/r'), ([], [], 'abc', ['a'], '', ['eis-1']))
        body = json.dumps({'numbers': [], 'itogi': ['eis-1']}).encode()  # только итоги — запрос не пустой
        r.json = lambda: {'content': base64.b64encode(body).decode(), 'sha': 'abc'}
        with mock.patch.object(archive.requests, 'get', return_value=r):
            self.assertEqual(archive.pending('o/r')[5], ['eis-1'])

    def test_serve_site_hands_off(self):
        os.environ['RADAR_PASSWORD'] = 'pw'
        with mock.patch.object(archive, 'pending', return_value=([], [], 'sha', [], 'R', ['eis-1'])), \
                mock.patch.object(archive, 'done') as done, mock.patch.object(docs, 'submit') as ds, \
                mock.patch.object(itogi, 'submit') as sub:
            archive.serve_site('o/r', object(), None)
        done.assert_called_once_with('o/r', 'sha')
        ds.assert_not_called()
        self.assertEqual((sub.call_args[0][2], sub.call_args[1]['req']), (['eis-1'], 'R'))


class TQueue(unittest.TestCase):
    def setUp(self):
        itogi._busy.clear()
        while not itogi._jobs.empty():
            itogi._jobs.get_nowait()
        p = mock.patch.object(itogi.threading, 'Thread')
        th = p.start()
        th.return_value.is_alive.return_value = True
        self.addCleanup(p.stop)
        itogi._worker[0] = None

    def test_unknown_dropped_and_busy(self):
        known = lambda pw, ids: [i for i in ids if i != 'zzz']
        itogi.submit('o/r', 'pw', ['a', 'zzz', 'b', 'a'], None, req='R', known_of=known)
        self.assertEqual([itogi._jobs.get_nowait() for _ in range(2)], [('a', 'R'), ('b', 'R')])

    def test_queue_full_counts(self):
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        logging.getLogger('radar').addHandler(h)
        logging.getLogger('radar').setLevel(logging.INFO)
        try:
            with mock.patch.object(itogi, '_jobs', itogi.queue.Queue(maxsize=1)):
                itogi.submit('o/r', 'pw', ['a', 'b'], None, known_of=lambda pw, ids: ids)
        finally:
            logging.getLogger('radar').removeHandler(h)
        self.assertIn('пропущено запросов 1', buf.getvalue())

    def test_ids_capped(self):
        itogi.submit('o/r', 'pw', [str(i) for i in range(20)], None, known_of=lambda pw, ids: ids)
        self.assertEqual(itogi._jobs.qsize(), docs.IDS_MAX)


class TSite(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(os.path.dirname(__file__), '..', '..', 'index.html'), encoding='utf-8') as fh:
            self.html = fh.read()

    def test_markup(self):
        h = self.html
        for needle in ('data-itg=', 'Ищу итоги…', 'Скачать итоги (', '"Итоги "', '|itogi|', '.enc.json?t=', 'itogi:ic', 'o.itogi=',
                       'Подача ещё идёт', 'Итогов на площадке нет', 'Площадка не отдаёт итоги', 'decObj(JSON.parse'):
            self.assertIn(needle, h, needle)
        self.assertIn('${docBtn(t,kont)}${itgBtn(t,kont)}', h)   # рядом с «Документацией»
        self.assertNotIn('REPO', h[h.index('const itgSt'):h.index('function itgBtn')])  # REPO на верхнем уровне скрипта не вычисляется
        self.assertNotRegex(h, r'const \w+\s*=\s*DOCRAW\(\)')

    def test_csp_allows_raw(self):
        import re
        csp = re.search(r'Content-Security-Policy" content="([^"]+)"', self.html)[1]
        self.assertIn('https://raw.githubusercontent.com', re.search(r'connect-src ([^;]+)', csp)[1].split())

    @unittest.skipUnless(CHROME, 'нет Chrome — JS не проверяется')
    def test_hash_matches_server(self):
        src = self.html[self.html.index('async function itgHash'):self.html.index('function itgBtn')]
        page = ('<script>const enc={salt:"' + SALT_B64 + '"};' + src + '(async()=>{const out={};try{out.h=await itgHash("eis-1")}catch(e){out.err=String(e)}'
                'await fetch("/r",{method:"POST",body:JSON.stringify(out)})})();</script>')
        self.assertEqual(chrome_eval(page).get('h'), itogi.itogi_hash('eis-1', SALT_B64))


if __name__ == '__main__':
    unittest.main()
