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
            self.assertLessEqual(sum(i.file_size for i in zipfile.ZipFile(io.BytesIO(r['zip'])).infolist()
                                     if i.filename != docs.SKIPPED_NAME), 250)

    def test_new_limits(self):
        mb = 1024 * 1024
        self.assertEqual((docs.MAX_FILE, docs.MAX_TOTAL, docs.SECONDS), (50 * mb, 60 * mb, 480))
        self.assertLess(docs.MAX_TOTAL * 4 / 3, 100 * mb)  # тело запроса contents API
        s = Sess({PAGE: html(('/huge.7z', 'ТЗ'), ('/big.7z', 'прочее')),
                  'https://etp.example/big.7z': Resp(body=b'7' * (27 * mb), ctype='application/x-7z-compressed'),
                  'https://etp.example/huge.7z': Resp(body=b'7' * (50 * mb + 1), ctype='application/x-7z-compressed')})
        r = docs.make(s, [PAGE])
        self.assertEqual((r['n'], r['miss'], r['errs']), (1, 1, {'size': 1}))
        self.assertIn('ТЗ — больше 50 МБ — https://etp.example/huge.7z', self.txt(r['zip']))

    def txt(self, z):
        raw = zipfile.ZipFile(io.BytesIO(z)).read('Не вошли в архив.txt')
        self.assertTrue(raw.startswith(b'\xef\xbb\xbf'))
        self.assertNotIn(b'\n', raw.replace(b'\r\n', b''))
        return raw.decode('utf-8-sig')

    def test_skipped_list(self):
        ok = Resp(body=b'%PDF')
        s = Sess({PAGE: html(('/a.pdf', 'a'), ('/b.pdf', 'Смета\n\u202eчасть 2'), ('/c.pdf', 'c'), ('/d.pdf', 'd'), ('/e.pdf', '')),
                  'https://etp.example/a.pdf': ok, 'https://etp.example/b.pdf': Resp(code=500),
                  'https://etp.example/c.pdf': Resp(body=b'<html></html>', ctype='text/html'),
                  'https://etp.example/e.pdf': Resp(body=b'x' * 20)})  # d — сбой сети
        with mock.patch.object(docs, 'MAX_TOTAL', 10):
            r = docs.make(s, [PAGE])
        self.assertEqual((r['n'], r['miss'], r['size']), (1, 4, len(r['zip'])))
        self.assertEqual(names(r['zip']), ['a.pdf', 'Не вошли в архив.txt'])
        lines = self.txt(r['zip']).split('\r\n')[1:-1]
        self.assertEqual(len(lines), 4)
        u = 'https://etp.example/'
        self.assertEqual(lines[0], f'Смета часть 2 — площадка не отдала файл — {u}b.pdf')
        self.assertIn('отдала страницу', lines[1])
        self.assertEqual(lines[2], f'd — сбой сети или площадки — {u}d.pdf')
        self.assertIn('не поместился', lines[3])
        self.assertTrue(lines[3].endswith(u + 'e.pdf') and not lines[3].startswith(' '))
        # всё вошло — списка нет
        r = docs.make(Sess({PAGE: html(('/a.pdf', 'a')), 'https://etp.example/a.pdf': ok}), [PAGE])
        self.assertEqual(names(r['zip']), ['a.pdf'])
        # ничего не вошло — архива нет
        self.assertEqual(docs.build_zip(Sess({}), [('a', u + 'a.pdf')], time.time() + 60)[:3], (None, 0, 0))

    def test_skipped_by_time(self):
        now = [1e9]

        def fetch(sess, url, max_bytes=0, until=None):
            if url.endswith('a'):
                return {'name': 'a.pdf', 'named': True, 'data': b'%PDF'}
            now[0] = until + 1  # срок вышел посреди второго файла
            return {'err': 'net'}
        links = [(x, 'https://etp.example/' + x) for x in 'abcd']
        with mock.patch.object(docs.time, 'time', lambda: now[0]), mock.patch.object(notify, 'fetch', fetch):
            data, n, _size, errs = docs.build_zip(Sess({}), links, 1e9 + 100)
        self.assertEqual((n, errs), (1, {'net': 1, 'time': 1}))
        lines = self.txt(data).split('\r\n')[1:-1]
        self.assertEqual(lines, [f'{x} — не успел скачать — https://etp.example/{x}' for x in 'bcd'])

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


class TEis(unittest.TestCase):
    E = 'https://zakupki.gov.ru'
    OLD = E + '/223/purchase/public/purchase/info/common-info.html?regNumber=32600000001'
    NEW = E + '/epz/order/notice/notice223/common-info.html?regNumber=32600000001'
    TAB = E + '/epz/order/notice/notice223/documents.html?purchaseNoticeNumber=32600000001&noticeGuid=abc-1'
    BY_NAME = E + '/epz/order/notice/notice223/documents.html?regNumber=32600000001'
    FILE = E + '/223/filestore/public/1.0/download/fz223/file.html?uid=ABC123'
    TRAFFIC = E + '/rpt/cat02/zakupki-traffic.xlsx'
    FOOTER = f'<footer><a href="{TRAFFIC}">Отчет о посещаемости</a></footer>'

    def page(self, body):
        return Resp(body=f'<html><body>{body}{self.FOOTER}</body></html>'.encode(), ctype='text/html')

    def sess(self, tabs, **extra):
        moved = Resp(code=302, ctype='text/html')
        moved.headers['location'] = self.NEW
        other = '/epz/order/notice/notice223/documents.html?purchaseNoticeNumber=32699999999&noticeGuid=zzz'
        common = ''.join(f'<a href="{t}">Документы</a>' for t in tabs) + f'<a href="{other}">Чужая</a>'
        return Sess({self.OLD: moved, self.NEW: self.page(common),
                     self.TAB: self.page(f'<a href="{self.FILE}">Документация.docx</a>'), **extra})

    def test_223_documents_tab(self):
        s = self.sess([self.TAB[len(self.E):].replace('&', '&amp;') + '#top', self.TAB.replace('&', '&amp;')])
        links, opened, err = docs.collect_links(s, [self.OLD], time.time() + 60)
        self.assertEqual(links, [('Документация.docx', self.FILE)])
        self.assertEqual((opened, err), (2, None))
        self.assertEqual(s.calls, [self.OLD, self.NEW, self.TAB, self.BY_NAME])  # без чужой закупки, повторов и /223/…/documents.html

    def test_raw_ampersand(self):
        s = self.sess([self.TAB])  # «&noticeGuid=» без &amp;
        links, _, _ = docs.collect_links(s, [self.OLD], time.time() + 60)
        self.assertEqual((links, s.calls[2]), ([('Документация.docx', self.FILE)], self.TAB))

    def test_extra_pages_capped(self):
        tabs = [f'{self.TAB}&amp;p={i}' for i in range(10)]
        s = self.sess(tabs)
        docs.collect_links(s, [self.OLD], time.time() + 60)
        self.assertEqual(len(s.calls), 2 + docs.EIS_EXTRA)

    def test_card_failed_tab_by_name(self):
        card = self.E + '/epz/order/notice/ea20/view/common-info.html?regNumber=1'
        tab = card.replace('common-info', 'documents')
        s = Sess({card: Resp(code=500, ctype='text/html'), tab: self.page(f'<a href="{self.FILE}">ТЗ</a>')})
        links, opened, err = docs.collect_links(s, [card], time.time() + 60)
        self.assertEqual((links, opened, err), ([('ТЗ', self.FILE)], 1, None))

    def test_doc_links(self):
        from bs4 import BeautifulSoup
        from radar import klod
        h = (self.FOOTER + f'<a href="{self.FILE}">ТЗ.docx</a><a href="/epz/help/manual.pdf">Руководство.pdf</a>'
             '<a href="https://other.example/spec.xlsx">spec.xlsx</a>')
        soup = BeautifulSoup(h, 'html.parser')
        self.assertEqual([x[2] for x in klod.doc_links(soup, self.NEW)], [self.FILE, 'https://other.example/spec.xlsx'])
        soup = BeautifulSoup(self.FOOTER + '<a href="/f/smeta.xlsx">Смета</a><a href="/rpt/a.xlsx">Отчёт</a>', 'html.parser')
        self.assertEqual([x[2] for x in klod.doc_links(soup, PAGE)],  # не-ЕИС: свои ссылки, в том числе /rpt/, как раньше
                         ['https://etp.example/f/smeta.xlsx', 'https://etp.example/rpt/a.xlsx'])


class TRad(unittest.TestCase):
    URL = 'https://tender.lot-online.ru/procedure?procedureNumber=RAD1&lotNumber=2'
    API = 'https://tender.lot-online.ru/api-gateway/etp/procedure/RAD1/2'
    DL = 'https://tender.lot-online.ru/etp/downloadppf?uuid='

    @staticmethod
    def js(obj):
        return Resp(body=json.dumps(obj).encode(), ctype='application/json')

    @staticmethod
    def dto(uuid, name, **kw):
        return {'fileDTO': {'uuid': uuid, 'fileName': name, 'external': False, **kw}}

    @staticmethod
    def rfc(name):
        return '=?UTF-8?B?' + base64.b64encode(name.encode()).decode() + '?='

    def test_nested_duplicates_external(self):
        j = {'notices': [{'fileSignResponse': [self.dto('dbfile1', 'Приглашение.zip'), self.dto('dbfile2', 'b.pdf', external=True),
                                               self.dto(None, 'c.pdf'), self.dto('', 'd.pdf'), None]}],
             'protocols': {'deep': [[self.dto('dbfile3', 'Протокол.pdf')]]}, 'again': self.dto('dbfile1', 'Приглашение.zip'),
             'stages': [{'stageList': [{'docsInfo': None}]}]}
        s = Sess({self.API: self.js(j)})
        links, opened, err = docs.collect_links(s, [self.URL], time.time() + 60)
        self.assertEqual(links, [('Приглашение.zip', self.DL + 'dbfile1'), ('Протокол.pdf', self.DL + 'dbfile3')])
        self.assertEqual((opened, err), (1, None))
        self.assertEqual(s.calls, [self.API])  # пустую страницу приложения не открываем

    def test_build_and_names(self):
        j = [self.dto('u1', 'из-json.zip'), self.dto('u2', 'Без имени\u202e.docx')]
        s = Sess({self.API: self.js(j),
                  self.DL + 'u1': Resp(body=b'PK1', ctype='application/x-zip-compressed',
                                       cd=f'attachment; filename="{self.rfc("Приглашение.zip")}"'),
                  self.DL + 'u2': Resp(body=b'PK2', ctype='application/octet-stream')})
        r = docs.make(s, [self.URL])
        self.assertTrue(r['ok'], r)
        self.assertEqual(names(r['zip']), ['Без имени.docx', 'Приглашение.zip'])

    def test_default_lot_and_no_files(self):
        url = 'https://tender.lot-online.ru/procedure?procedureNumber=RAD1'
        s = Sess({self.API[:-1] + '1': self.js({'notices': []})})
        self.assertEqual(docs.make(s, [url])['err'], 'none')

    def test_bad_number(self):
        base = 'https://tender.lot-online.ru/procedure'
        for q in ('', '?procedureNumber=', '?procedureNumber=..%2F..%2Fx', '?procedureNumber=a/b', '?procedureNumber=RAD1%3Fx',
                  '?procedureNumber=RAD1&lotNumber=1/..', '?procedureNumber=RAD1&lotNumber=x'):
            self.assertIsNone(docs._rad_api(base + q), q)
        self.assertIsNone(docs._rad_api('https://etp.example/procedure?procedureNumber=RAD1'))
        s = Sess({base + '?procedureNumber=a/b': html()})
        docs.collect_links(s, [base + '?procedureNumber=a/b'], time.time() + 60)
        self.assertEqual(s.calls, [base + '?procedureNumber=a/b'])  # API не запрашивался

    def test_api_fail_falls_back_to_page(self):
        for bad in (Resp(code=401, ctype='application/json'), Resp(body=b'<html></html>', ctype='text/html'),
                    Resp(body=b'not json', ctype='application/json')):
            s = Sess({self.API: bad, self.URL: html(('/a.pdf', 'a'))})
            links, opened, err = docs.collect_links(s, [self.URL], time.time() + 60)
            self.assertEqual((links, opened, err), ([('a', 'https://tender.lot-online.ru/a.pdf')], 1, None))
            self.assertEqual(s.calls, [self.API, self.URL])

    def test_api_fail_is_not_none(self):
        """API не ответил, а на странице приложения ссылок нет — это не «файлов нет»."""
        for bad, code in ((Resp(code=500, ctype='application/json'), 'page'), (Resp(code=429, ctype='application/json'), 'page'),
                          (Resp(body=b'not json', ctype='application/json'), 'page'), (Resp(body=b'1', ctype='application/json'), 'page'),
                          (None, 'net')):  # None — сбой сети
            s = Sess({self.API: bad, self.URL: html()})
            self.assertEqual(docs.make(s, [self.URL])['err'], code, code)
        with mock.patch.object(docs, 'RAD_JSON_MAX', 10):
            s = Sess({self.API: self.js({'notices': ['x' * 20]}), self.URL: html()})
            self.assertEqual(docs.make(s, [self.URL])['err'], 'page')
        s = Sess({self.API: Resp(code=500)})  # и страница не открылась
        self.assertEqual(docs.make(s, [self.URL])['err'], 'page')

    def test_extension_kept(self):
        j = [self.dto('u1', 'ТЗ'), self.dto('u2', 'п. 5 ТЗ'), self.dto('u3', 'д' * 200 + '.docx')]
        s = Sess({self.API: self.js(j), **{self.DL + u: Resp(body=b'%PDF') for u in ('u1', 'u2', 'u3')}})
        r = docs.make(s, [self.URL])
        self.assertEqual(names(r['zip']), sorted(['ТЗ.pdf', 'п. 5 ТЗ.pdf', 'д' * 145 + '.docx']))
        cd = f'attachment; filename="{self.rfc("ж" * 200 + ".xlsx")}"'  # и имя из заголовка
        self.assertEqual(notify._fname(Resp(cd=cd), self.DL + 'u', 'application/zip'), 'ж' * 145 + '.xlsx')
        self.assertEqual(docs._safe_name('a' * 200 + '.pdf', set()), 'a' * 146 + '.pdf')

    def test_named_only_when_extracted(self):
        for cd, named in (("attachment; filename*=windows-1251''%D2%C7.pdf", False), ('attachment; filename=""', False),
                          ('attachment; filename=". "', False), ('attachment', False), ('', False),
                          ('attachment; filename="a.pdf"', True), ("attachment; filename*=UTF-8''%D0%A2.pdf", True)):
            f = notify.fetch(Sess({self.DL + 'u': Resp(body=b'%PDF', cd=cd)}), self.DL + 'u')
            self.assertEqual(f['named'], named, cd)
        s = Sess({self.API: self.js([self.dto('u1', 'ТЗ.pdf')]),
                  self.DL + 'u1': Resp(body=b'%PDF', cd="attachment; filename*=windows-1251''%D2%C7.pdf")})
        self.assertEqual(names(docs.make(s, [self.URL])['zip']), ['ТЗ.pdf'])

    def test_surrogates_and_bad_uuid(self):
        j = [self.dto('u1', 'a\ud800b.pdf'), self.dto('../x', 'c.pdf'), self.dto('u&v=1', 'd.pdf'), self.dto('u' * 65, 'e.pdf')]
        s = Sess({self.API: self.js(j), self.DL + 'u1': Resp(body=b'%PDF')})
        r = docs.make(s, [self.URL])
        self.assertTrue(r['ok'], r)
        self.assertEqual((r['links'], names(r['zip'])), (1, ['ab.pdf']))

    def test_rfc2047_name(self):
        def got(cd):
            return notify._fname(Resp(cd=cd), self.DL + 'u', 'application/zip')
        long = 'ж' * 20 + '.zip'
        raw = long.encode()
        two = ' '.join('=?UTF-8?B?' + base64.b64encode(p).decode() + '?=' for p in (raw[:30], raw[30:]))
        self.assertEqual(got(f'attachment; filename="{two}"'), long)
        slash = 'Приглашение???.zip'
        self.assertIn('/', self.rfc(slash))  # «/» в base64 не должен обрезать имя
        self.assertEqual(got(f'attachment; filename="{self.rfc(slash)}"'), slash)
        self.assertEqual(got(f'attachment; filename="{self.rfc("../../x.pdf")}"'), 'x.pdf')
        self.assertEqual(got('attachment; filename="=?nope?B?eA==?=.pdf"'), '=?nope?B?eA==?=.pdf')  # неизвестная кодировка — как есть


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
        self.gh.sizes['a.zip'] = 451 * 1024 * 1024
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
            self.assertEqual(archive.pending('o/r'), ([], [], 'abc', ['eis-1'], '', []))

    def test_serve_site_hands_off(self):
        os.environ['RADAR_PASSWORD'] = 'pw'
        with mock.patch.object(archive, 'pending', return_value=([], [], 'sha', ['eis-1'], '2026-12-22T10:00:00Z', [])), \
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
        self.assertIn('Date.now()-t0<540000', h)
        self.assertIn('Робот не ответил за 8 минут', h)
        self.assertIn('st.req>=myAt', h)
        self.assertIn('/docs/"', h)  # архивы читаются из ветки docs, не из main
        self.assertNotIn('/main/docs/', h)

    def test_csp_allows_raw(self):
        """CSP connect-src разрешает origin, с которого сайт качает архивы (DOCRAW)."""
        origin = re.search(r'DOCRAW(?:=|\(\)\{return )"(https://[^/"]+)', self.html)[1]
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
