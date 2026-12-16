import os, sys, json
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
os.environ['TELEGRAM_CHAT_ID'] = '-100'
from radar import tgbot, notify

sent = []
notify.tg_ready = lambda: True
notify.tg_call = lambda method, params=None, timeout=60: sent.append((method, params))
LABELS = [{'id': 'new', 'name': 'Новая'}, {'id': 'watch', 'name': 'Интересно'}, {'id': 'apply', 'name': 'Готовим заявку'},
          {'id': 'track', 'name': 'Отследить'}, {'id': 'part', 'name': 'Участвуем'}, {'id': 'skip', 'name': 'Не подходит'}]
T1 = {'id': 'eis-1', 'number': '32616439263', 'title': 'Поставка реклоузеров 10 кВ', 'customer': 'ПАО Россети Центр', 'price': 1234567.5,
      'currency': 'RUB', 'platform': 'ЕИС', 'deadline': '2026-12-25T10:00:00+03:00', 'url': 'https://x/1'}
T2 = {**T1, 'id': 'eis-2', 'number': '32616439264'}
marks = []
tgbot.by_number = lambda n, pw, ctx: [(T1, 'radar')]
tgbot.by_words = lambda q, pw, ctx, limit=5: [(T1, 'radar'), (T2, 'archive')]
tgbot.load_state = lambda pw, fb=None: ({'items': {'eis-2': {'status': 'watch'}}, 'labels': LABELS}, 'sha', 'salt')
tgbot._labels = lambda pw, ctx: LABELS
tgbot._data = lambda pw, ctx: ({}, 'salt')
tgbot.set_mark = lambda pw, ids, lid, salt: marks.append((ids, lid)) or True

ctx = {}
tgbot.handle({'text': '/find 32616439263', 'mid': 5}, 'pw', ctx)
m, p = sent[-1]
print(p['text']); print(json.dumps(p['reply_markup'], ensure_ascii=False)[:300])
lines = p['text'].split('\n')
assert [l.split(':')[0].split(' ')[0] if l.startswith('№') else l.split(':')[0] for l in lines] == ['№', 'Наименование', 'Заказчик', 'НМЦ', 'Подача до', 'Найдена на', 'Ссылка'], lines
kb = p['reply_markup']['inline_keyboard']
assert [b['text'] for r in kb for b in r] == ['Интересно', 'Готовим заявку', 'Отследить', 'Участвуем', 'Не подходит']
assert all(len(b['callback_data'].encode()) <= 64 for r in kb for b in r)

sent.clear(); tgbot.handle({'text': 'найти реклоузер', 'mid': 6}, 'pw', ctx)
assert len(sent) == 3 and 'Найдено закупок: 2' in sent[0][1]['text'] and 'Пометка сейчас: Интересно' in sent[2][1]['text']
assert 'Снять пометку' in json.dumps(sent[2][1]['reply_markup'], ensure_ascii=False)

# нажатие кнопки «Участвуем»
sent.clear()
tgbot.handle({'text': 'tag:part:32616439263', 'callback': 'cb1', 'from': 'Иван', 'chat': {'id': -100}}, 'pw', ctx)
assert sent[0][0] == 'answerCallbackQuery' and sent[0][1]['callback_query_id'] == 'cb1' and 'Участвуем' in sent[0][1]['text'], sent[0]
assert marks == [(['eis-1'], 'part')], marks
assert sent[1][0] == 'sendMessage' and 'Пометка «Участвуем» — Иван' in sent[1][1]['text'], sent[1]
# устаревшая кнопка
sent.clear(); marks.clear()
tgbot.handle({'text': 'tag:zzz:32616439263', 'callback': 'cb2'}, 'pw', ctx)
assert sent[0][1]['text'] == 'Кнопка устарела' and not marks
print('OK')
