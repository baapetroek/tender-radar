"""Поиск «похожих на образец»: TF-IDF и косинусная близость к эталонным документам (опросные листы, ТЗ).
Образцы кладут в папку examples/ репозитория (или /opt/tender-radar/examples): txt, md, docx, xlsx, pdf."""
import logging, math, os, re
from collections import Counter
from .textmatch import tokens, stem

log = logging.getLogger('radar.similar')


def _tf(text):
    return Counter(stem(w) for w in tokens(text) if len(w) >= 4 and re.match('^[а-я]+$', w))


class Similar:
    def __init__(self, dirs, threshold=0.30, extract=None):
        self.thr, self.docs = threshold, []
        names = []
        for d in dirs:
            if d and os.path.isdir(d):
                names += [os.path.join(d, f) for f in sorted(os.listdir(d)) if not f.startswith('.')]
        for p in names:
            try:
                raw = open(p, 'rb').read()
                txt = raw.decode('utf-8', 'ignore') if p.lower().endswith(('.txt', '.md')) else (extract(os.path.basename(p), raw) if extract else '')
            except OSError:
                continue
            tf = _tf(txt)
            if sum(tf.values()) >= 20:
                self.docs.append((os.path.basename(p), tf))
        df = Counter(w for _n, tf in self.docs for w in tf)
        n = len(self.docs)
        self.idf = {w: math.log((n + 1) / (c + 1)) + 1 for w, c in df.items()}
        self.vec = [(name, self._norm(tf)) for name, tf in self.docs]
        log.info('Образцы для поиска похожих: %d', n)

    def _norm(self, tf):
        v = {w: c * self.idf.get(w, 0) for w, c in tf.items() if w in self.idf}
        n = math.sqrt(sum(x * x for x in v.values())) or 1
        return {w: x / n for w, x in v.items()}

    @property
    def ready(self):
        return bool(self.vec)

    def best(self, text):
        """-> (близость 0..1, имя образца)"""
        if not self.vec or not text:
            return 0.0, ''
        q = self._norm(_tf(text[:200000]))
        best = (0.0, '')
        for name, v in self.vec:
            s = sum(x * v.get(w, 0) for w, x in q.items())
            if s > best[0]:
                best = (s, name)
        return best
