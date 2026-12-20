"""Сводка прогона в служебную группу (#20)."""
import os, sys, datetime
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from radar import tgbot, notify
MSK = datetime.timezone(datetime.timedelta(hours=3))
t = tgbot.run_summary(datetime.datetime(2026,12,20,5,1,tzinfo=MSK), datetime.datetime(2026,12,20,5,24,tzinfo=MSK), False, 671, 7,
    {'ТЭК-Торг': 345, 'ЕИС': 402, 'РАД': 249}, [], {}, {'ЕИС': '3 ответа 403 подряд'}, [], {'Tender.Pro': 'x'},
    {'deep_checked': 40, 'deep_hit': 4, 'errors': 12, 'skipped_budget': 311}, 644, 0)
assert "671 закупок, новых 7" in t and "ЕИС 402 — собрано не всё" in t and "Tender.Pro" in t, t
sent = []
notify.tg_ready = lambda: True
notify.tg_call = lambda m, p: sent.append((m, p))
assert tgbot.send_summary(t) and sent[0][1]['chat_id'] == '-5265485173'
os.environ['TELEGRAM_SERVICE_CHAT'] = 'off'; assert not tgbot.send_summary(t)
print('ok')
