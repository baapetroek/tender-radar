"""Отправка итоговых протоколов: Telegram и/или почта (что настроено в /etc/tender-radar.env)."""
import os, re, smtplib, logging, html, mimetypes, socket, ipaddress, unicodedata
from urllib.parse import urljoin, urlsplit
from email.message import EmailMessage
import requests

log = logging.getLogger('radar')
MAX_FILE = 19 * 1024 * 1024


# ---------------------------------------------------------------- связь с Telegram
# В России api.telegram.org недоступен. Поэтому бот работает в Google Apps Script (bot/apps-script/Code.gs),
# а обмен идёт через закрытый репозиторий TG_REPO (по умолчанию baapetroek/tender-radar-tg) токеном GITHUB_TOKEN:
#   out/<время>-<id>.json (+ .bin) — что отправить в Telegram; скрипт отправляет и удаляет;
#   in/queue.json — последние сообщения группы; status.json — состояние бота.
# Без TG_REPO — напрямую по TELEGRAM_BOT_TOKEN (если сервер вне России).
import base64, json, secrets, time


GH_API = 'https://api.github.com'


class TgError(Exception):
    pass


def _repo():
    return os.environ.get('TG_REPO', '')


def tg_ready():
    return bool(_repo() or os.environ.get('TELEGRAM_BOT_TOKEN'))


_QETAG = [None]


def _gh(method, path, raw=False, headers_extra=None, **kw):
    h = {'Authorization': 'Bearer ' + os.environ.get('GITHUB_TOKEN', ''), 'X-GitHub-Api-Version': '2022-11-28',
         'Accept': 'application/vnd.github.raw+json' if raw else 'application/vnd.github+json', **(headers_extra or {})}
    return requests.request(method, f'{GH_API}/repos/{_repo()}/contents/{path}', headers=h, timeout=kw.pop('timeout', 60), **kw)


def _put(path, data, msg):
    r = _gh('PUT', path, json={'message': msg, 'content': base64.b64encode(data).decode()}, timeout=180)
    if r.status_code == 404:
        raise TgError(f'нет доступа к репозиторию {_repo()} — добавьте его в токен GitHub сервера (Repository access, Contents: Read and write)')
    if r.status_code >= 300:
        raise TgError(f'GitHub: HTTP {r.status_code} {r.text[:200]}')


def _out_name():
    return 'out/' + time.strftime('%Y%m%d-%H%M%S', time.gmtime()) + f'-{int(time.time() * 1000) % 1000:03d}-' + secrets.token_hex(3)


def night():
    """22:00–08:00 МСК — сообщения без звука."""
    h = (time.gmtime().tm_hour + 3) % 24
    return h >= 22 or h < 8


def tg_call(method, params=None, timeout=60):
    """Отправить запрос в Telegram. Через репозиторий — асинхронно (скрипт Google отправит в течение минуты), результат None."""
    if method == 'sendMessage' and params is not None and night():
        params.setdefault('disable_notification', True)
    if _repo():
        _put(_out_name() + '.json', json.dumps({'method': method, 'params': params or {}}, ensure_ascii=False).encode(), 'Telegram: ' + method)
        return None
    tok = os.environ.get('TELEGRAM_BOT_TOKEN', '')
    j = requests.post(f'https://api.telegram.org/bot{tok}/{method}', json=params or {}, timeout=timeout).json()
    if not j.get('ok'):
        raise TgError(j.get('description') or 'ошибка')
    return j.get('result')


def tg_document(chat, name, data, caption=''):
    if _repo():
        extra = {'disable_notification': True} if night() else {}
        base = _out_name()
        _put(base + '.bin', data, 'Telegram: файл')  # сначала файл, потом запрос — скрипт ждёт оба
        _put(base + '.json', json.dumps({'op': 'sendDocument', 'params': {'chat_id': chat, 'caption': caption, **extra}, 'filename': name}, ensure_ascii=False).encode(), 'Telegram: sendDocument')
        return None
    tok = os.environ.get('TELEGRAM_BOT_TOKEN', '')
    j = requests.post(f'https://api.telegram.org/bot{tok}/sendDocument', data={'chat_id': chat, 'caption': caption},
                      files={'document': (name, data)}, timeout=180).json()
    if not j.get('ok'):
        raise TgError(j.get('description') or 'ошибка')
    return j.get('result')


def tg_updates(after=0):
    """Сообщения боту после update_id=after в кратком виде: {id, chat{id,type,title}, from, date, text, file?}."""
    if _repo():
        # условный запрос: пока очередь не менялась, GitHub отвечает 304 и не списывает лимит — можно спрашивать каждые 3 с
        h = {'If-None-Match': _QETAG[0]} if _QETAG[0] else {}
        r = _gh('GET', 'in/queue.json', raw=True, headers_extra=h, timeout=20)
        if r.status_code == 304:
            return []
        if r.status_code == 404:
            return []
        r.raise_for_status()
        _QETAG[0] = r.headers.get('ETag')
        return [x for x in r.json() if x.get('id', 0) > after]
    tok = os.environ.get('TELEGRAM_BOT_TOKEN', '')
    j = requests.get(f'https://api.telegram.org/bot{tok}/getUpdates', params={'offset': after + 1 if after else 0, 'timeout': 5}, timeout=20).json()
    out = []
    for u in j.get('result', []):
        m = u.get('message') or u.get('channel_post') or u.get('my_chat_member') or {}
        chat = m.get('chat') or {}
        out.append({'id': u['update_id'], 'chat': {'id': m.get('migrate_to_chat_id') or chat.get('id'), 'type': chat.get('type'), 'title': chat.get('title') or ''},
                    'text': m.get('text') or m.get('caption') or ''})
    return out


def tg_status():
    """status.json, который пишет скрипт Google: {version, time, bot{username, privacy}, lastError, lastErrorAt}."""
    r = _gh('GET', 'status.json', raw=True)
    if r.status_code == 404:
        root = _gh('GET', '')
        if root.status_code in (401, 403, 404):
            raise TgError(f'нет доступа к репозиторию {_repo()} — проверьте, что он создан и добавлен в токен GitHub сервера '
                          '(github.com → Settings → Developer settings → Fine-grained tokens → токен сервера → Edit → Repository access)')
        raise TgError('скрипт Google ещё не запускался — выполните в нём функцию setup')
    r.raise_for_status()
    return r.json()


def _text(t, r, plain=False, protos=None, head='Итоги закупки'):
    e = (lambda x: x) if plain else html.escape
    lines = [(head if plain else f'<b>{e(head)}</b>'), e(t.get('title') or '')]
    meta = ' · '.join(x for x in [('№ ' + str(t['number'])) if t.get('number') else '', t.get('platform') or '', t.get('customer') or ''] if x)
    if meta:
        lines.append(e(meta))
    if r.get('stage'):
        lines.append('Этап: ' + e(r['stage']))
    if r.get('winner'):
        lines.append('Победитель: ' + e(r['winner']) + ((', ' + f"{r['winPrice']:,.2f}".replace(',', ' ').replace('.', ',') + ' ₽') if r.get('winPrice') else ''))
    for p in (r.get('protocols', []) if protos is None else protos)[:4]:
        name = (p.get('name') or 'Протокол') + (' от ' + p['date'] if p.get('date') else '')
        lines.append(f"{name}: {p['url']}" if plain else f'<a href="{html.escape(p["url"])}">{html.escape(name)}</a>')
    if t.get('url'):
        lines.append(('Процедура: ' + t['url']) if plain else f'<a href="{html.escape(t["url"])}">Открыть процедуру</a>')
    return '\n'.join(lines)


def _fname(r, url, ctype):
    """Имя файла: из Content-Disposition (filename* или filename), иначе из адреса; без папок, с расширением."""
    name = ''
    cd = r.headers.get('content-disposition', '')
    m = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", cd) or re.search(r'filename\s*=\s*"?([^";]+)', cd)
    if m:
        name = requests.utils.unquote(m[1].strip())
        try:  # requests читает заголовки как latin-1: имя в UTF-8 (так отдаёт ЕИС) превращается в «кракозябры»
            name = name.encode('latin-1').decode('utf-8')
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    elif '.' in url.rsplit('/', 1)[-1]:
        name = requests.utils.unquote(url.rsplit('/', 1)[-1].split('?')[0])
    # символы управления (Cc) и форматирования (Cf: U+200E/U+200F, U+202A–U+202E, U+2066–U+2069 — смена направления
    # текста прячет настоящее расширение: «протокол\u202Efdp.exe»), без папок
    name = ''.join(ch for ch in name if unicodedata.category(ch) not in ('Cc', 'Cf'))
    name = name.replace('\\', '/').rsplit('/', 1)[-1].strip(' .')[:150] or 'protocol'
    if '.' not in name:
        name += mimetypes.guess_extension(ctype or '') or '.bin'
    return name


MARKUP_TYPES = ('image/svg+xml',)  # SVG может нести скрипт; XML-протоколы ЕИС пропускаем (сайт отдаёт файл только на скачивание)
REDIRECTS = 5  # переадресаций при скачивании (каждый адрес проверяется _safe_url)


def _resolve(host, port):
    """Адреса хоста (подменяется в тестах)."""
    return [ai[4][0] for ai in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def _safe_url(url):
    """Адрес можно скачивать: http/https, и все адреса хоста — внешние (не loopback, частные, link-local, multicast,
    зарезервированные, 0.0.0.0) — ссылка с площадки не должна вести робота во внутреннюю сеть сервера.
    Сбой DNS (OSError) — не «запрещено», а временная ошибка: исключение уходит наверх (в fetch — 'net')."""
    try:
        u = urlsplit(url)
        if u.scheme not in ('http', 'https') or not u.hostname:
            return False
        addrs = _resolve(u.hostname, u.port or (443 if u.scheme == 'https' else 80))
        if not addrs:
            return False
        for a in addrs:
            ip = ipaddress.ip_address(str(a).split('%', 1)[0])
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if not ip.is_global or ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast \
                    or ip.is_reserved or ip.is_unspecified:
                return False
        return True
    except (ValueError, UnicodeError):
        return False


def _markup(ctype, head):
    """SVG/XML: в браузере может выполнить скрипт — такие файлы не сохраняем и не пересылаем."""
    return ctype in MARKUP_TYPES or ctype.endswith('svg+xml') or head.startswith(b'<svg') or (head.startswith(b'<?xml') and b'<svg' in head[:2048])


def fetch(sess, url, max_bytes=MAX_FILE, until=None):
    """Скачать файл протокола. {'name', 'type', 'data'} или {'err': причина}: 'html' (страница вместо файла: вход,
    проверка браузера), 'markup' (SVG/XML), 'size' (больше max_bytes), 'http' (ответ 4xx/5xx, много переадресаций),
    'net' (сеть, время вышло), 'blocked' (не http/https или адрес во внутренней сети — и на любом шаге переадресации).
    until — time.time(), после которого скачивание прерывается (у requests timeout — только на паузу между пакетами)."""
    try:
        for _ in range(REDIRECTS + 1):
            if not _safe_url(url):
                return {'err': 'blocked'}
            r = sess.get(url, timeout=60, stream=True, allow_redirects=False)
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get('location'):
                url = urljoin(url, r.headers['location'])
                r.close()
                continue
            break
        else:
            return {'err': 'http'}  # больше REDIRECTS переадресаций
        try:
            if r.status_code >= 300:
                return {'err': 'http'}
            ctype = r.headers.get('content-type', '').split(';')[0].strip().lower()
            if 'html' in ctype:
                return {'err': 'html'}
            if _markup(ctype, b''):
                return {'err': 'markup'}
            try:
                if int(r.headers.get('content-length') or 0) > max_bytes:
                    return {'err': 'size'}
            except ValueError:
                pass
            data = bytearray()
            for ch in r.iter_content(65536):
                data += ch
                if len(data) > max_bytes:
                    return {'err': 'size'}
                if until and time.time() > until:
                    return {'err': 'net'}
            head = bytes(data[:512])
            if head.startswith(b'\xef\xbb\xbf'):
                head = head[3:]
            head = head.lstrip().lower()
            if head.startswith((b'<!doctype html', b'<html')):
                return {'err': 'html'}  # страница входа под видом файла
            if _markup(ctype, head):
                return {'err': 'markup'}
            return {'name': _fname(r, url, ctype), 'type': ctype or 'application/octet-stream', 'data': bytes(data)}
        finally:
            r.close()
    except Exception:
        return {'err': 'net'}


def _download(sess, url):
    f = fetch(sess, url)
    return None if 'err' in f else (f['name'], f['data'])


def _why(e):
    """Причина сбоя для журнала (он публикуется открыто): текст ответа Telegram или только тип ошибки —
    без адресов, имён файлов и данных закупки."""
    return str(e)[:100] if isinstance(e, TgError) else type(e).__name__


def send(t, r, sess, protos=None, head='Итоги закупки', files=None):
    """Сообщение о протоколах закупки. protos — какие протоколы прислать (по умолчанию все из r).
    files — уже скачанные файлы [(имя, байты)] (робот качает их сам и сохраняет для сайта); None — скачать первые два здесь."""
    sent = False
    chat = (os.environ.get('TELEGRAM_CHAT_ID') or '').split(',')[0].strip()
    protos = r.get('protocols', []) if protos is None else protos
    if files is None:
        files = [f for f in (_download(sess, p['url']) for p in protos[:2]) if f]
    if tg_ready() and chat:
        try:
            tg_call('sendMessage', {'chat_id': chat, 'text': _text(t, r, protos=protos, head=head), 'parse_mode': 'HTML', 'disable_web_page_preview': True})
            for name, data in files:
                try:
                    tg_document(chat, name, data)
                except Exception as e:
                    log.warning('Telegram: файл протокола не отправлен (%s)', _why(e))
            sent = True
        except Exception as e:
            log.warning('Telegram: сообщение о протоколе не отправлено (%s)', _why(e))
    host, to = os.environ.get('SMTP_HOST'), os.environ.get('MAIL_TO')
    if host and to:
        try:
            m = EmailMessage()
            m['Subject'] = head + ': ' + (t.get('title') or '')[:120]
            m['From'] = os.environ.get('SMTP_USER') or to
            m['To'] = to
            m.set_content(_text(t, r, plain=True, protos=protos, head=head))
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
            log.warning('Почта: письмо о протоколе не отправлено (%s)', type(e).__name__)
    return sent


def configured():
    return bool((tg_ready() and os.environ.get('TELEGRAM_CHAT_ID')) or (os.environ.get('SMTP_HOST') and os.environ.get('MAIL_TO')))


def tg_check():
    """Проверяет связь с ботом: печатает @имя бота (+ ' PRIVACY') или 'ERR:<причина>' (для установщика)."""
    import sys, datetime
    try:
        if _repo():
            st = tg_status()
            age = (datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(st['time'].replace('Z', '+00:00'))).total_seconds()
            if age > 3 * 3600:
                print(f'ERR:скрипт Google не отзывался {int(age // 3600)} ч — откройте его и снова выполните setup')
                return
            if st.get('lastError'):
                print('   Последняя ошибка скрипта Google (' + st.get('lastErrorAt', '') + '): ' + st['lastError'], file=sys.stderr)
            u = st.get('bot') or {}
            print('@' + (u.get('username') or '?') + (' PRIVACY' if u.get('privacy') else ''))
        else:
            u = tg_call('getMe', timeout=20) or {}
            print('@' + (u.get('username') or '?') + ('' if u.get('can_read_all_group_messages') else ' PRIVACY'))
    except TgError as e:
        print('ERR:' + str(e))
    except requests.RequestException as e:
        print('ERR:нет связи ' + ('с GitHub' if _repo() else 'с api.telegram.org') + f' ({type(e).__name__})')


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
