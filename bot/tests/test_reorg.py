"""Разовая перестройка шаблонов (решение 01.01.2027): выключение дублей, исключения, заказчики; повтор ничего не меняет."""
import io, json, os, shutil, sys, tempfile, unittest
from contextlib import redirect_stdout

BOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, BOT)
import radar_bot
from radar.crypto import decrypt_file, encrypt_obj


class TestReorg(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        spec = {'off': ['gpt'], 'exclude_add': {'Дилерство': ['220 кв', 'неликвид']},
                'customers': {'Поставка ЛЭ/Урал': [{'inn': '1', 'name': 'А'}, {'inn': '2', 'name': 'Б'}]}}
        self.spec = os.path.join(self.d, 'spec.json')
        json.dump(spec, open(self.spec, 'w'), ensure_ascii=False)
        json.dump(encrypt_obj({'tenders': []}, 'pw'), open(os.path.join(self.d, 'data.enc.json'), 'w'))
        tpls = [{'id': 'dil', 'name': 'Дилерство', 'exclude': ['Неликвид'], 'keywords': ['x']},
                {'id': 'ural', 'name': 'Поставка ЛЭ / Урал', 'customers': [{'inn': '1', 'name': 'А'}, {'inn': '9', 'name': 'Я'}]},
                {'id': 'gpt', 'name': 'Дилерство ЭЭ_ГПТ'}, {'id': 'other', 'name': 'Своё', 'keywords': ['y']}]
        json.dump(encrypt_obj({'templates': tpls}, 'pw'), open(os.path.join(self.d, 'templates.enc.json'), 'w'))
        self.pushed = []
        self.env = {k: os.environ.get(k) for k in ('RADAR_PASSWORD', 'RADAR_DIR', 'RADAR_VAR')}
        os.environ.update(RADAR_PASSWORD='pw', RADAR_DIR=self.d, RADAR_VAR=self.d)
        self.orig = radar_bot.sync_repo, radar_bot.push
        radar_bot.sync_repo = lambda *a, **k: None
        radar_bot.push = lambda repo, files, msg: self.pushed.append(files)

    def tearDown(self):
        radar_bot.sync_repo, radar_bot.push = self.orig
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.d)

    def run_it(self, dry=False):
        out = io.StringIO()
        with redirect_stdout(out):
            radar_bot.reorganize_templates(self.spec, 'x/y', dry)
        return out.getvalue()

    def test_apply_and_idempotent(self):
        dry = self.run_it(dry=True)
        self.assertIn('ничего не записано', dry)
        self.assertEqual(self.pushed, [])
        out = self.run_it()
        self.assertIn('выключен gpt', out)
        self.assertIn('было 2, стало 2, добавлено 1, убрано 1', out)
        self.assertNotIn('Я', out)  # в вывод — только числа
        t = {x['id']: x for x in decrypt_file(os.path.join(self.d, 'templates.enc.json'), 'pw')['templates']}
        self.assertIs(t['gpt']['on'], False)
        self.assertEqual(t['dil']['exclude'], ['Неликвид', '220 кв'])
        self.assertEqual([c['inn'] for c in t['ural']['customers']], ['1', '2'])
        self.assertEqual(t['other'], {'id': 'other', 'name': 'Своё', 'keywords': ['y']})
        self.assertEqual(len(self.pushed), 1)
        self.assertIn('Изменений нет', self.run_it())
        self.assertEqual(len(self.pushed), 1)
        from radar.crypto import file_salt
        self.assertEqual(file_salt(os.path.join(self.d, 'templates.enc.json')), file_salt(os.path.join(self.d, 'data.enc.json')))

    def test_stops_without_writing(self):
        before = open(os.path.join(self.d, 'templates.enc.json')).read()
        for bad in ({'off': ['nope']}, {'customers': {'Нет такого': []}},
                    {'off': ['gpt'], 'extra_tpl': True}):
            if bad.get('extra_tpl'):  # наследник выключаемого шаблона — стоп
                doc = decrypt_file(os.path.join(self.d, 'templates.enc.json'), 'pw')
                doc['templates'].append({'id': 'kid', 'name': 'Наследник', 'inheritFrom': 'gpt'})
                json.dump(encrypt_obj(doc, 'pw'), open(os.path.join(self.d, 'templates.enc.json'), 'w'))
                before = open(os.path.join(self.d, 'templates.enc.json')).read()
                bad = {'off': ['gpt']}
            json.dump(bad, open(self.spec, 'w'))
            with self.assertRaises(SystemExit):
                self.run_it()
            self.assertEqual(open(os.path.join(self.d, 'templates.enc.json')).read(), before)
        self.assertEqual(self.pushed, [])

    def test_off_and_test_heirs_ignored(self):
        doc = decrypt_file(os.path.join(self.d, 'templates.enc.json'), 'pw')
        doc['templates'] += [{'id': 'h1', 'name': 'Тест_Урал', 'inheritFrom': 'ural', 'group': 'test'},
                             {'id': 'h2', 'name': 'Дубль', 'inheritFrom': 'dil'}]
        json.dump(encrypt_obj(doc, 'pw'), open(os.path.join(self.d, 'templates.enc.json'), 'w'))
        json.dump({'off': ['h2'], 'exclude_add': {'Дилерство': ['220 кв']},
                   'customers': {'Поставка ЛЭ/Урал': [{'inn': '5', 'name': 'В'}]}}, open(self.spec, 'w'))
        out = self.run_it()
        self.assertIn('выключен h2', out)
        t = {x['id']: x for x in decrypt_file(os.path.join(self.d, 'templates.enc.json'), 'pw')['templates']}
        self.assertEqual([c['inn'] for c in t['ural']['customers']], ['5'])

    def test_inherited_exclude_kept(self):
        doc = decrypt_file(os.path.join(self.d, 'templates.enc.json'), 'pw')
        for t in doc['templates']:
            if t['id'] == 'dil':
                t['name'] = 'База'
        doc['templates'].append({'id': 'd2', 'name': 'Дилерство', 'inheritFrom': 'dil'})
        json.dump(encrypt_obj(doc, 'pw'), open(os.path.join(self.d, 'templates.enc.json'), 'w'))
        json.dump({'exclude_add': {'Дилерство': ['220 кв']}}, open(self.spec, 'w'))
        self.run_it()
        t = {x['id']: x for x in decrypt_file(os.path.join(self.d, 'templates.enc.json'), 'pw')['templates']}
        self.assertEqual(t['d2']['exclude'], ['Неликвид', '220 кв'])
        self.assertEqual(t['dil']['exclude'], ['Неликвид'])


if __name__ == '__main__':
    unittest.main()
