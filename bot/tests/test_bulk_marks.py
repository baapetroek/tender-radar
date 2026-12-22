"""Сайт (index.html): массовая пометка закупок. Проверяется разметка и (если есть Chrome) работа bulkSet в браузере."""
import json, os, re, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_rekey import INDEX, CHROME, chrome_eval


class TestBulkMarks(unittest.TestCase):
    def setUp(self):
        with open(INDEX, encoding='utf-8') as fh:
            self.html = fh.read()

    def test_markup(self):
        for needle in ('id="selMode"', 'id="bulkBar"', 'id="bulkAll"', 'id="bulkNone"', 'id="bulkLab"', 'id="bulkGo"',
                       'id="bulkToast"', 'data-sel aria-label="Выбрать закупку:', 'Выбрано: '):
            self.assertIn(needle, self.html, needle)
        # Esc выходит из режима (в фазе перехвата, чтобы не мешать закрытию окон)
        self.assertRegex(self.html, r'e\.key==="Escape"&&selMode[^\n]*bulkMode\(false\)\},true\)')
        # галочка не должна считаться «просмотром» и не открывает карточку
        self.assertIn('if(e.target.matches("[data-sel]")){bulkPick(', self.html)

    def test_one_write_path(self):
        """Массовое применение идёт через ghQueue (тот же путь и подтверждение), а не через patch на каждую закупку."""
        body = self.html[self.html.index('function bulkSet'):self.html.index('function bulkToastShow')]
        self.assertEqual(body.count('ghQueue()'), 1)
        self.assertNotIn('patch(', body)
        self.assertNotIn('repoPut', body)

    @unittest.skipUnless(CHROME, 'нет Chrome — JS не проверяется')
    def test_js(self):
        scripts = re.findall(r'<script(?:\s[^>]*)?>(.*?)</script>', self.html, re.S)
        fn = self.html[self.html.index('function bulkSet'):self.html.index('function bulkToastShow')]
        page = ('<!DOCTYPE html><meta charset="utf-8"><script>(async()=>{const out={};try{'
                f'out.parse={json.dumps(scripts)}.map(s=>{{try{{new Function(s);return "ok"}}catch(e){{return String(e)}}}});'
                'let live=false,db=null,state={},local={"a1":{note:"n",status:"watch",updatedAt:"2020"}},q=0,sv=0,T=[];'
                'for(let i=0;i<500;i++)T.push({id:"a"+i,status:i?undefined:"watch"});'
                'const findT=id=>T.find(x=>x.id===id),saveLocal=()=>sv++,ghQueue=()=>q++;' + fn +
                'const ids=T.map(t=>t.id),map={};for(const id of ids)map[id]="skip";'
                'const prev=bulkSet(map);out.q=q;out.sv=sv;out.skip=T.every(t=>t.status==="skip"&&local[t.id].status==="skip");'
                'out.note=local.a1.note;out.upd=local.a1.updatedAt>"2020";out.prev0=prev.a0;out.prev1=prev.a1;'
                'bulkSet(prev);out.q2=q;out.back=T[0].status+","+T[1].status;'
                '}catch(e){out.err=String(e.stack||e)}await fetch("/r",{method:"POST",body:JSON.stringify(out)})})();</script>')
        r = chrome_eval(page)
        self.assertNotIn('err', r, r.get('err'))
        self.assertEqual(set(r['parse']), {'ok'}, r['parse'])
        self.assertEqual((r['q'], r['sv']), (1, 1), '500 закупок — одна постановка в очередь записи')
        self.assertTrue(r['skip']); self.assertEqual(r['note'], 'n'); self.assertTrue(r['upd'])
        self.assertEqual((r['prev0'], r['prev1']), ('watch', 'new'))
        self.assertEqual(r['q2'], 2); self.assertEqual(r['back'], 'watch,new')


if __name__ == '__main__':
    unittest.main()
