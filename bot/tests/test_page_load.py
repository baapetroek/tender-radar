"""Сайт (index.html): страница открывается без необработанных ошибок JS (22.12 сайт висел на «Загружаю закупки» из-за обращения к REPO до объявления)."""
import os, subprocess, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_rekey import INDEX, CHROME


class TestPageLoad(unittest.TestCase):
    @unittest.skipUnless(CHROME, 'нет Chrome — загрузка страницы не проверяется')
    def test_no_uncaught(self):
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.run([CHROME, '--headless=new', '--disable-gpu', '--no-sandbox', '--user-data-dir=' + d,
                                '--enable-logging=stderr', '--v=0', '--virtual-time-budget=4000', '--dump-dom',
                                'file://' + os.path.abspath(INDEX)], capture_output=True, text=True, timeout=60)
        bad = [l for l in p.stderr.splitlines() if 'CONSOLE' in l and 'Uncaught' in l]
        self.assertEqual(bad, [], '\n'.join(bad))
        self.assertIn('id="bulkBar"', p.stdout)


if __name__ == '__main__':
    unittest.main()
