"""Логические операторы в ключевом слове шаблона.

а+б — нужны все части, в любом порядке; «+» между цифрами и перед цифрой (3х2,5+1х1,5, от +5) — просто знак
-слово, -"фраза", -(а|б) — этого в названии нет (минус после пробела или в начале); одни минусы ничего не находят
(а|б|в) — любой из вариантов; (а) — то же, что а, если это отдельная часть
"точная фраза" или «…» — слова подряд; числа и слова до 4 букв целиком, длинные по основе, без опечаток
кабел* — начало слова; запятая не разделяет (строка с запятой ищется буквально)
Незакрытая скобка или кавычка, пустая часть («А+») — вся строка ищется буквально, как обычное слово.

Слово без операторов разбору не подлежит (parse -> None) и ищется прежним способом в matcher.
"""
import itertools
from collections import namedtuple
from .textmatch import tokens, stem

# text — в нижнем регистре без «*»; pre — было «*»; quoted — точная фраза
Term = namedtuple('Term', 'text pre quoted')
# need — список частей (все обязательны), каждая — список вариантов (Term); ban — запрещённые Term
Query = namedtuple('Query', 'need ban')

_QUOTES = {'"': '"', '«': '»'}
_BEFORE = ' \t\n+(|,-'
_AFTER = ' \t\n+)|,'


def _scan(s):
    """(позиции вне кавычек и скобок, {открывающая: закрывающая}) или None, если пары не сходятся."""
    top, pair, stack, quote = set(), {}, [], None
    for i, c in enumerate(s):
        if quote is not None:
            if c == _QUOTES[s[quote]] and (i + 1 == len(s) or s[i + 1] in _AFTER):
                pair[quote], quote = i, None
            continue
        if c in _QUOTES and (i == 0 or s[i - 1] in _BEFORE):
            quote = i
        elif c == '(':
            stack.append(i)
        elif c == ')':
            if not stack:
                return None
            pair[stack.pop()] = i
        elif not stack:
            top.add(i)
    return None if stack or quote is not None else (top, pair)


def _cut(s, seps):
    """Куски s между разделителями в позициях seps."""
    return [s[a + 1:b] for a, b in zip([-1] + seps, seps + [len(s)])]


def _term(text, quoted=False):
    text = text.strip()
    return Term(text.replace('*', '').strip().lower(), '*' in text, quoted)


def _atom(s, i, pair, lone):
    """Фраза в кавычках или группа в скобках с позиции i -> (варианты, конец) или None.
    lone — скобки без «|» считать словом (они составляют всю часть или стоят после минуса)."""
    j = pair.get(i)
    if j is None:
        return None
    body = s[i + 1:j]
    if s[i] in _QUOTES:
        return [_term(body, True)], j + 1
    if i and s[i - 1] not in _BEFORE:
        return None  # скобки внутри слова — часть слова
    sc = _scan(body)
    seps = [k for k in sorted(sc[0]) if body[k] == '|'] if sc else []
    if not seps and not lone:
        return None  # обычные скобки рядом со словом — часть слова
    alts = [a.strip() for a in _cut(body, seps)]
    return [_term(a[1:-1], True) if len(a) > 1 and _QUOTES.get(a[0]) == a[-1] else _term(a) for a in alts], j + 1


def _part(s, need, ban):
    """Разбирает одну часть между «+»; True, если в ней есть операторы."""
    sc = _scan(s)
    if not sc:
        raise ValueError
    pair = sc[1]
    text, i, found = '', 0, False

    def flush():
        nonlocal text
        if text.strip():
            need.append([_term(text)])
        text = ''

    while i < len(s):
        neg = s[i] == '-' and (i == 0 or s[i - 1].isspace()) and (s[i + 1:i + 2].isalpha() or s[i + 1:i + 2] in ('"', '«', '('))
        k = i + 1 if neg else i
        lone = neg or (k == 0 and pair.get(0) == len(s) - 1)
        atom = _atom(s, k, pair, lone) if s[k] in '"«(' else None
        if atom:
            alts, i = atom
        elif neg and s[k].isalpha():
            i = k
            while i < len(s) and not s[i].isspace():
                i += 1
            alts = [_term(s[k:i])]
        else:  # обычный текст; скобки без «|» берём целиком
            end = pair.get(i, i) + 1 if s[i] == '(' else i + 1
            text += s[i:end]
            i = end
            continue
        flush()
        found = True
        if neg:
            ban.extend(alts)
        else:
            need.append(alts)
    flush()
    return found


def _is_plus(s, i):
    """«+» — оператор, если это не знак в числах и марках: «1х1,5», «от +5», «1 + 1»."""
    return s[i] == '+' and not s[i + 1:i + 2].isdigit() and not (s[:i].rstrip()[-1:].isdigit() and s[i + 1:].lstrip()[:1].isdigit())


def parse(s):
    """Query для строки с операторами; None — обычное слово (в том числе при ошибке записи)."""
    sc = _scan(s)
    if not sc:
        return None
    top = sorted(sc[0])
    if any(s[i] == ',' and not (s[i - 1:i].isdigit() and s[i + 1:i + 2].isdigit()) for i in top):
        return None  # список через запятую разбивает сайт; сохранённая строка — буквальная
    seps = [i for i in top if _is_plus(s, i)]
    need, ban, found = [], [], bool(seps)
    try:
        for p in _cut(s, seps):
            if not p.strip():
                return None
            found = _part(p.strip(), need, ban) or found
    except ValueError:
        return None
    if not found or any(not t.text for t in itertools.chain(ban, *need)):
        return None
    return Query(need, ban)


def phrase_exact(phrase, text):
    """Слова фразы стоят в тексте подряд: числа и слова до 4 букв — целиком, длинные — по основе, без опечаток."""
    ws, ts = tokens(phrase), tokens(text)

    def same(w, t):
        return t == w if len(w) <= 4 or w.isdigit() else t.startswith(stem(w))
    return bool(ws) and any(all(map(same, ws, ts[i:i + len(ws)])) for i in range(len(ts) - len(ws) + 1))


def positive(q, cap=4):
    """Поисковые запросы из положительных слов: части через пробел, варианты — отдельными запросами."""
    if not q.need:
        return []
    return [' '.join(t.text for t in combo) for combo in itertools.islice(itertools.product(*q.need), cap)]
