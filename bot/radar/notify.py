"""Отправка итоговых протоколов: Telegram и/или почта (что настроено в /etc/tender-radar.env)."""
import os, re, smtplib, logging, html, mimetypes
from email.message import EmailMessage
import requests

log = logging.getLogger('radar')
MAX_FILE = 19 * 1024 * 1024


def _text(t, r, plain=False):
    e = (lambda x: x) if plain else html.escape
    lines = [('Итоги закупки' if plain else '<b>Итоги закупки</b>'), e(t.get('title') or '')]
    meta = ' · '.join(x for x in [('№ ' + str(t['number'])) if t.get('number') else '', t.get('platform') or '', t.get('customer') or ''] if x)
    if meta:
        lines.append(e(meta))
    if r.get('stage'):
        lines.append('Этап: ' + e(r['stage']))
    if r.get('winner'):
        lines.append('Победитель: ' + e(r['winner']) + (f", {r['winPrice']:,.2f} ₽".replace(',', ' ') if r.get('winPrice') else ''))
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
    tok, chat = os.environ.get('TELEGRAM_BOT_TOKEN'), os.environ.get('TELEGRAM_CHAT_ID')
    files = [f for f in (_download(sess, p['url']) for p in r.get('protocols', [])[:2]) if f]
    if tok and chat:
        api = f'https://api.telegram.org/bot{tok}/'
        try:
            requests.post(api + 'sendMessage', data={'chat_id': chat, 'text': _text(t, r), 'parse_mode': 'HTML', 'disable_web_page_preview': 'true'}, timeout=30).raise_for_status()
            for name, data in files:
                requests.post(api + 'sendDocument', data={'chat_id': chat}, files={'document': (name, data)}, timeout=120)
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
    return bool((os.environ.get('TELEGRAM_BOT_TOKEN') and os.environ.get('TELEGRAM_CHAT_ID')) or (os.environ.get('SMTP_HOST') and os.environ.get('MAIL_TO')))


def tg_check():
    """Проверяет токен бота: печатает @имя бота или 'ERR:<причина>' (для установщика)."""
    tok = os.environ.get('TELEGRAM_BOT_TOKEN') or ''
    try:
        r = requests.get(f'https://api.telegram.org/bot{tok}/getMe', timeout=20)
    except requests.RequestException as e:
        print('ERR:нет связи с api.telegram.org (' + type(e).__name__ + ')')
        return
    if r.status_code in (401, 404):
        print('ERR:Telegram не принял токен — скопируйте его из @BotFather ещё раз')
        return
    try:
        u = r.json().get('result') or {}
        requests.get(f'https://api.telegram.org/bot{tok}/deleteWebhook', timeout=20)
        print('@' + (u.get('username') or '?') + ('' if u.get('can_read_all_group_messages') else ' PRIVACY'))
    except Exception as e:
        print('ERR:' + type(e).__name__)


def tg_link():
    """Ждёт сообщение боту и печатает chat_id (для установщика)."""
    import time
    tok = os.environ.get('TELEGRAM_BOT_TOKEN')
    if not tok:
        print('')
        return
    api = f'https://api.telegram.org/bot{tok}/'
    private = None
    for _ in range(100):
        try:
            u = requests.get(api + 'getUpdates', params={'timeout': 5}, timeout=15).json()
            for x in reversed(u.get('result', [])):
                msg = x.get('message') or x.get('channel_post') or x.get('my_chat_member') or {}
                chat = msg.get('chat') or {}
                cid = (msg.get('migrate_to_chat_id') or chat.get('id'))
                if not cid:
                    continue
                if chat.get('type') in ('group', 'supergroup', 'channel'):
                    import sys
                    print('   Нашёл группу: ' + (chat.get('title') or str(cid)), file=sys.stderr)
                    print(cid)  # группа важнее лички
                    return
                private = private or cid
        except Exception:
            pass
        time.sleep(3)
    print(private or '')
