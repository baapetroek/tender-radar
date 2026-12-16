"""Отправка итоговых протоколов: Telegram и/или почта (что настроено в /etc/tender-radar.env)."""
import os, re, smtplib, logging, html, mimetypes
from email.message import EmailMessage
import requests

log = logging.getLogger('radar')
MAX_FILE = 19 * 1024 * 1024


# ---------------------------------------------------------------- связь с Telegram
# В России api.telegram.org недоступен, поэтому по умолчанию запросы идут через скрипт Google Apps Script
# (bot/apps-script/Code.gs): TG_RELAY_URL — адрес веб-приложения, TG_RELAY_KEY — ключ из его журнала.
# Без TG_RELAY_URL — напрямую по TELEGRAM_BOT_TOKEN (если сервер вне России).

class TgError(Exception):
    pass


def tg_ready():
    return bool(os.environ.get('TG_RELAY_URL') or os.environ.get('TELEGRAM_BOT_TOKEN'))


def _relay(op, timeout=60, **kw):
    url, key = os.environ.get('TG_RELAY_URL', ''), os.environ.get('TG_RELAY_KEY', '')
    r = requests.post(url, json=dict(kw, key=key, op=op), timeout=timeout)  # Google отвечает через редирект — requests его проходит
    try:
        j = r.json()
    except ValueError:
        raise TgError(f'скрипт Google ответил не JSON (HTTP {r.status_code}) — проверьте, что развёрнут веб-приложением с доступом «Все»')
    if not j.get('ok'):
        raise TgError(j.get('description') or 'ошибка')
    return j


def tg_call(method, params=None, timeout=60):
    if os.environ.get('TG_RELAY_URL'):
        return _relay('call', timeout, method=method, params=params or {}).get('result')
    tok = os.environ.get('TELEGRAM_BOT_TOKEN', '')
    j = requests.post(f'https://api.telegram.org/bot{tok}/{method}', json=params or {}, timeout=timeout).json()
    if not j.get('ok'):
        raise TgError(j.get('description') or 'ошибка')
    return j.get('result')


def tg_document(chat, name, data, caption=''):
    if os.environ.get('TG_RELAY_URL'):
        import base64
        return _relay('sendDocument', 180, params={'chat_id': chat, 'caption': caption}, filename=name,
                      mime=mimetypes.guess_type(name)[0] or 'application/octet-stream', b64=base64.b64encode(data).decode()).get('result')
    tok = os.environ.get('TELEGRAM_BOT_TOKEN', '')
    j = requests.post(f'https://api.telegram.org/bot{tok}/sendDocument', data={'chat_id': chat, 'caption': caption},
                      files={'document': (name, data)}, timeout=180).json()
    if not j.get('ok'):
        raise TgError(j.get('description') or 'ошибка')
    return j.get('result')


def tg_updates(after=0):
    """Сообщения боту после update_id=after в кратком виде: {id, chat{id,type,title}, from, date, text, file?}."""
    if os.environ.get('TG_RELAY_URL'):
        return _relay('updates', after=after).get('result') or []
    tok = os.environ.get('TELEGRAM_BOT_TOKEN', '')
    j = requests.get(f'https://api.telegram.org/bot{tok}/getUpdates', params={'offset': after + 1 if after else 0, 'timeout': 5}, timeout=20).json()
    out = []
    for u in j.get('result', []):
        m = u.get('message') or u.get('channel_post') or u.get('my_chat_member') or {}
        chat = m.get('chat') or {}
        out.append({'id': u['update_id'], 'chat': {'id': m.get('migrate_to_chat_id') or chat.get('id'), 'type': chat.get('type'), 'title': chat.get('title') or ''},
                    'text': m.get('text') or m.get('caption') or ''})
    return out


def _text(t, r, plain=False):
    e = (lambda x: x) if plain else html.escape
    lines = [('Итоги закупки' if plain else '<b>Итоги закупки</b>'), e(t.get('title') or '')]
    meta = ' · '.join(x for x in [('№ ' + str(t['number'])) if t.get('number') else '', t.get('platform') or '', t.get('customer') or ''] if x)
    if meta:
        lines.append(e(meta))
    if r.get('stage'):
        lines.append('Этап: ' + e(r['stage']))
    if r.get('winner'):
        lines.append('Победитель: ' + e(r['winner']) + ((', ' + f"{r['winPrice']:,.2f}".replace(',', ' ').replace('.', ',') + ' ₽') if r.get('winPrice') else ''))
    for p in r.get('protocols', [])[:4]:
        name = (p.get('name') or 'Протокол') + (' от ' + p['date'] if p.get('date') else '')
        lines.append(f"{name}: {p['url']}" if plain else f'<a href="{html.escape(p["url"])}">{html.escape(name)}</a>')
    if t.get('url'):
        lines.append(('Процедура: ' + t['url']) if plain else f'<a href="{html.escape(t["url"])}">Открыть процедуру</a>')
    return '\n'.join(lines)


def _download(sess, url):
    try:
        r = sess.get(url, timeout=60, stream=True)
        r.raise_for_status()
        data = b''
        for ch in r.iter_content(65536):
            data += ch
            if len(data) > MAX_FILE:
                return None
        name = 'protocol'
        cd = r.headers.get('content-disposition', '')
        m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
        if m:
            name = requests.utils.unquote(m[1])
        elif '.' in url.rsplit('/', 1)[-1]:
            name = url.rsplit('/', 1)[-1].split('?')[0]
        ctype = r.headers.get('content-type', '').split(';')[0]
        if 'html' in ctype:
            return None
        if '.' not in name:
            name += mimetypes.guess_extension(ctype or '') or '.bin'
        return name, data
    except Exception:
        return None


def send(t, r, sess):
    sent = False
    chat = os.environ.get('TELEGRAM_CHAT_ID')
    files = [f for f in (_download(sess, p['url']) for p in r.get('protocols', [])[:2]) if f]
    if tg_ready() and chat:
        try:
            tg_call('sendMessage', {'chat_id': chat, 'text': _text(t, r), 'parse_mode': 'HTML', 'disable_web_page_preview': True})
            for name, data in files:
                try:
                    tg_document(chat, name, data)
                except Exception as e:
                    log.warning('Telegram, файл %s: %s', name, e)
            sent = True
        except Exception as e:
            log.warning('Telegram: %s', e)
    host, to = os.environ.get('SMTP_HOST'), os.environ.get('MAIL_TO')
    if host and to:
        try:
            m = EmailMessage()
            m['Subject'] = 'Итоги: ' + (t.get('title') or '')[:120]
            m['From'] = os.environ.get('SMTP_USER') or to
            m['To'] = to
            m.set_content(_text(t, r, plain=True))
            for name, data in files:
                m.add_attachment(data, maintype='application', subtype='octet-stream', filename=name)
            port = int(os.environ.get('SMTP_PORT') or 465)
            srv = smtplib.SMTP_SSL(host, port, timeout=60) if port == 465 else smtplib.SMTP(host, port, timeout=60)
            if port != 465:
                srv.starttls()
            if os.environ.get('SMTP_USER'):
                srv.login(os.environ['SMTP_USER'], os.environ.get('SMTP_PASS', ''))
            srv.send_message(m)
            srv.quit()
            sent = True
        except Exception as e:
            log.warning('Почта: %s', e)
    return sent


def configured():
    return bool((tg_ready() and os.environ.get('TELEGRAM_CHAT_ID')) or (os.environ.get('SMTP_HOST') and os.environ.get('MAIL_TO')))


def tg_check():
    """Проверяет связь с ботом: печатает @имя бота (+ ' PRIVACY') или 'ERR:<причина>' (для установщика)."""
    try:
        if os.environ.get('TG_RELAY_URL'):
            me = (_relay('ping', 60).get('me') or {})
            if not me.get('ok'):
                print('ERR:скрипт Google работает, но Telegram не принял токен — проверьте TG_TOKEN в свойствах скрипта')
                return
            u = me.get('result') or {}
        else:
            u = tg_call('getMe', timeout=20) or {}
        print('@' + (u.get('username') or '?') + ('' if u.get('can_read_all_group_messages') else ' PRIVACY'))
    except TgError as e:
        print('ERR:' + str(e))
    except requests.RequestException as e:
        host = 'со скриптом Google' if os.environ.get('TG_RELAY_URL') else 'с api.telegram.org'
        print(f'ERR:нет связи {host} ({type(e).__name__})')


def tg_link():
    """Ждёт сообщение в группе (или боту в личку) до 5 минут и печатает chat_id (для установщика)."""
    import sys, time
    if not tg_ready():
        print('')
        return
    try:
        old = tg_updates(0)
    except Exception:
        old = []
    after = max([x['id'] for x in old] or [0])
    private = None
    for _ in range(60):
        time.sleep(5)
        try:
            for x in reversed(tg_updates(after)):
                chat = x.get('chat') or {}
                if not chat.get('id'):
                    continue
                if chat.get('type') in ('group', 'supergroup', 'channel'):
                    print('   Нашёл группу: ' + (chat.get('title') or str(chat['id'])), file=sys.stderr)
                    print(chat['id'])  # группа важнее лички
                    return
                private = private or chat['id']
        except Exception as e:
            print('   (ошибка связи: ' + str(e)[:200] + ', пробую снова)', file=sys.stderr)
        if private and _ > 6:
            break
    print(private or '')
