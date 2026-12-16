"""Поиск слов по основе и с опечаткой в одну букву (для исключений и ключевых слов).

Слово из запроса сокращается до основы (отбрасываются окончания), в тексте ищутся слова, начинающиеся с этой основы
или отличающиеся от неё не более чем одной буквой (замена, пропуск, лишняя, перестановка соседних). Фраза из нескольких слов
находится, если все её слова найдены рядом (в пределах числа слов + 2). Тот же алгоритм продублирован на сайте (index.html).
"""
import re

_TOK = re.compile(r'[0-9a-zа-я]+')


def tokens(s):
    return _TOK.findall((s or '').lower().replace('ё', 'е'))


def stem(w):
    """Основа: короткие слова не трогаем, у длинных отбрасываем окончание (но не короче 5 букв)."""
    if len(w) <= 5 or not re.match('^[а-я]+$', w):
        return w
    return w[:max(5, len(w) - 2)] if len(w) > 7 else w[:len(w) - 1]


def near(a, b):
    """Расстояние Дамерау-Левенштейна <= 1 (быстрая проверка без матрицы)."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        d = [i for i in range(la) if a[i] != b[i]]
        if len(d) == 1:
            return True
        return len(d) == 2 and d[1] == d[0] + 1 and a[d[0]] == b[d[1]] and a[d[1]] == b[d[0]]
    if la > lb:
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]


def tok_match(ws, tok, fuzzy=True):
    """ws — основа искомого слова, tok — слово текста."""
    if tok.startswith(ws):
        return True
    if not fuzzy or len(ws) < 5 or not re.match('^[а-я]+$', ws):
        return False
    return any(near(ws, tok[:n]) for n in (len(ws) - 1, len(ws), len(ws) + 1) if n > 0)


def phrase_in(phrase, text, fuzzy=True):
    words = [stem(w) for w in tokens(phrase)]
    if not words:
        return False
    toks = tokens(text)
    if len(words) == 1:
        return any(tok_match(words[0], t, fuzzy) for t in toks)
    span = len(words) + 2
    for i, t in enumerate(toks):
        if not tok_match(words[0], t, fuzzy):
            continue
        win = toks[i:i + span]
        pos, ok = 0, True
        for w in words[1:]:
            j = next((k for k in range(pos + 1, len(win)) if tok_match(w, win[k], fuzzy)), None)
            if j is None:
                ok = False
                break
            pos = j
        if ok:
            return True
    return False
