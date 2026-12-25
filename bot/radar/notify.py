"""Отправка итоговых протоколов: Telegram и/или почта (что настроено в /etc/tender-radar.env)."""
import os, re, smtplib, logging, html, mimetypes, socket, ipaddress, unicodedata
from email.header import decode_header, make_header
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
    meta = ' · '.join(x for x in [('№ ' + str(t['number'])) if t.get('number') else '', t.get('etp') or t.get('platform') or '', t.get('customer') or '',
                                                 {'by': 'по отбору', 'pq': 'предв. отбор'}.get(t.get('prequal'), ''),
                                                 'рамочный договор' if t.get('frame') else ''] if x)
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


def _clean_name(name):
    """Без символов управления (Cc), форматирования (Cf: U+200E/U+200F, U+202A–U+202E, U+2066–U+2069 — смена направления
    текста прячет настоящее расширение: «протокол\u202Efdp.exe») и одиночных суррогатов (Cs: не кодируются в zip)."""
    return ''.join(ch for ch in name if unicodedata.category(ch) not in ('Cc', 'Cf', 'Cs'))


def _base_name(name):
    """Очищенное имя без папок; может быть пустым."""
    return _clean_name(name).replace('\\', '/').rsplit('/', 1)[-1].strip(' .')


def _cut(name, limit=150):
    """Не длиннее limit: укорачивается основа, расширение (до 10 знаков) остаётся."""
    if len(name) <= limit:
        return name
    base, dot, ext = name.rpartition('.')
    if not dot or len(ext) > 10:
        return name[:limit]
    return base[:limit - len(ext) - 1] + '.' + ext


def _rfc2047(name):
    """«=?UTF-8?B?…?=» (так отдаёт имя РАД) -> текст; не такое или не разбирается — None."""
    if '=?' not in name or '?=' not in name:
        return None
    try:
        out = str(make_header(decode_header(name)))
    except Exception:
        return None
    return out if out != name else None


def _header_name(cd):
    """Имя из Content-Disposition (filename* в UTF-8 или filename, в том числе RFC 2047); None — извлечь не удалось."""
    m = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", cd) or re.search(r'filename\s*=\s*"?([^";]+)', cd)
    if not m:
        return None
    name = _rfc2047(m[1].strip())  # до отрезания папок: «/» бывает в самом base64
    if name is None:
        name = requests.utils.unquote(m[1].strip())
        try:  # requests читает заголовки как latin-1: имя в UTF-8 (так отдаёт ЕИС) превращается в «кракозябры»
            name = name.encode('latin-1').decode('utf-8')
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return name


def _fname(r, url, ctype):
    """Имя файла: из Content-Disposition (filename* или filename, в том числе RFC 2047), иначе из адреса; без папок, с расширением."""
    name = _header_name(r.headers.get('content-disposition', ''))
    if name is None:
        name = requests.utils.unquote(url.rsplit('/', 1)[-1].split('?')[0]) if '.' in url.rsplit('/', 1)[-1] else ''
    name = _cut(_base_name(name)) or 'protocol'
    if '.' not in name:
        name += mimetypes.guess_extension(ctype or '') or '.bin'
    return name


MARKUP_TYPES = ('image/svg+xml',)  # SVG может нести скрипт; XML-протоколы ЕИС пропускаем (сайт отдаёт файл только на скачивание)
REDIRECTS = 5  # переадресаций при скачивании (каждый адрес проверяется _vet)
HEAD = 2048  # сколько первых байт файла смотрим, чтобы узнать HTML/SVG
HTML_MAX = 2 * 1024 * 1024  # страница (want_html) больше — 'size'
FETCH_TIMEOUT = 60  # тайм-аут запроса, с (не больше остатка до until)


def _resolve(host, port):
    """Адреса хоста (подменяется в тестах)."""
    return [ai[4][0] for ai in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def _bad_ip(a):
    """Адрес во внутренней сети: loopback, частный, link-local, multicast, зарезервированный, 0.0.0.0."""
    ip = ipaddress.ip_address(str(a).split('%', 1)[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not ip.is_global or ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast \
        or ip.is_reserved or ip.is_unspecified


def _idna(host):
    try:
        return requests.models.PreparedRequest._get_idna_encoded_host(host).lower()
    except Exception:
        return host


_TEST_PLAIN_GET = False  # только для тестов: поддельная сессия (не requests.Session) качает через sess.get без закрепления IP


def _bad_chars(url):
    """«\\» и управляющие символы (≤0x1f, 0x7f): urlsplit и requests/urllib3 читают такой адрес по-разному."""
    return any(ch == '\\' or ord(ch) <= 0x1f or ord(ch) == 0x7f for ch in url)


def _requote(url):
    """Адрес, как его отправит requests: пробелы, кириллица и прочее после хоста — в %XX (requests.utils.requote_uri).
    Хост не трогается (requote_uri испортил бы кириллический домен; его переводит в IDNA сам requests)."""
    m = re.match(r'[A-Za-z][A-Za-z0-9+.-]*://[^/?#]*', url)
    i = m.end() if m else 0
    return url[:i] + requests.utils.requote_uri(url[i:])


def _vet(url):
    """Проверка адреса перед скачиванием: (хост, порт, адреса, адрес для запроса) или None — нельзя.
    Адрес для запроса — после _requote (пробел в пути — %20, как раньше делал requests).
    Нельзя: не http/https; «\\» и управляющие символы (urlsplit и requests/urllib3 читают такой адрес
    по-разному: «http://127.0.0.1\\@evil.example/» — для urlsplit хост evil.example, а requests идёт на 127.0.0.1);
    хост, который увидит requests, не совпадает с хостом urlsplit; хоть один адрес хоста — во внутренней сети
    (ссылка с площадки не должна вести робота во внутреннюю сеть сервера). Разрешается имя, которое увидит requests.
    Сбой DNS (OSError) — не «запрещено», а временная ошибка: исключение уходит наверх (в fetch — 'net')."""
    if _bad_chars(url):
        return None
    try:
        url = _requote(url)
        u = urlsplit(url)
        if u.scheme not in ('http', 'https') or not u.hostname:
            return None
        try:
            from urllib3.util import parse_url
            pu = parse_url(requests.Request('GET', url).prepare().url)
        except Exception:
            return None
        host = (pu.host or '').lower().strip('[]')
        mine = u.hostname.lower().strip('[]')
        if not host or host not in (mine, _idna(mine)):
            return None
        port = pu.port or (443 if pu.scheme == 'https' else 80)
        if port != (u.port or (443 if u.scheme == 'https' else 80)):
            return None
        addrs = _resolve(host, port)
        if not addrs or any(_bad_ip(a) for a in addrs):
            return None
        return host, port, [str(a).split('%', 1)[0] for a in addrs], url
    except (ValueError, UnicodeError):
        return None


def _safe_url(url):
    """Адрес можно скачивать (см. _vet)."""
    return _vet(url) is not None


def _pinned_adapter(ips, deadline=None):
    """HTTPAdapter, который соединяется только с уже проверенными адресами ips (защита от DNS rebinding: requests разрешил бы имя
    заново после проверки). Подменяется только адрес TCP-соединения: заголовок Host, SNI и проверка сертификата
    по-прежнему по имени хоста. Каждый запрос — новый адаптер (пул соединений не переиспользуется между хостами).
    deadline — time.time(), до которого должно установиться соединение: тайм-аут каждого адреса — не больше остатка;
    срок вышел — ConnectTimeoutError (в fetch — 'net')."""
    from requests.adapters import HTTPAdapter
    from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
    from urllib3.exceptions import ConnectTimeoutError

    def pin(base):
        class C(base):
            def _new_conn(self):
                dns, tmo, err = self._dns_host, self.timeout, None  # host (Host, SNI, сертификат) — из _dns_host: подменяем на время connect
                try:
                    for ip in ips:  # как requests: по очереди все адреса хоста (все они проверены)
                        if deadline is not None:
                            rest = deadline - time.time()
                            if rest <= 0:
                                raise ConnectTimeoutError(self, 'срок скачивания вышел')
                            self.timeout = rest if not isinstance(tmo, (int, float)) else min(tmo, rest)
                        self._dns_host = ip
                        try:
                            return super()._new_conn()
                        except Exception as e:
                            err = e
                    raise err or ConnectTimeoutError(self, 'нет адресов')
                finally:
                    self._dns_host, self.timeout = dns, tmo
        return C

    http_pool = type('PinnedHTTPPool', (HTTPConnectionPool,), {'ConnectionCls': pin(HTTPConnectionPool.ConnectionCls)})
    https_pool = type('PinnedHTTPSPool', (HTTPSConnectionPool,), {'ConnectionCls': pin(HTTPSConnectionPool.ConnectionCls)})

    class A(HTTPAdapter):
        def init_poolmanager(self, *a, **kw):
            super().init_poolmanager(*a, **kw)
            self.poolmanager.pool_classes_by_scheme = {'http': http_pool, 'https': https_pool}
    return A(max_retries=0)


def _get(sess, url, ips, timeout):
    """GET без переадресаций с соединением на проверенные адреса ips (все вместе — не дольше timeout на соединение).
    Не requests.Session — только при _TEST_PLAIN_GET (поддельная сессия тестов) sess.get, иначе TypeError (в fetch — 'net')."""
    if not isinstance(sess, requests.Session):
        if not _TEST_PLAIN_GET:
            raise TypeError('сессия не requests.Session')
        return sess.get(url, timeout=timeout, stream=True, allow_redirects=False)
    prep = sess.prepare_request(requests.Request('GET', url))  # заголовки и cookie сессии
    ad = _pinned_adapter(ips, time.time() + timeout)
    try:
        r = ad.send(prep, stream=True, timeout=timeout, verify=sess.verify, cert=sess.cert, proxies={})
    except Exception:
        ad.close()
        raise
    requests.cookies.extract_cookies_to_jar(sess.cookies, prep, r.raw)
    close = r.close

    def done():
        try:
            close()
        finally:
            ad.close()
    r.close = done
    return r


def _markup(ctype, head):
    """SVG: в браузере может выполнить скрипт — такие файлы не сохраняем и не пересылаем. XML (протоколы ЕИС) пропускаем.
    head — начало файла (до HEAD байт, без BOM и пробелов, в нижнем регистре): SVG ищем и после <?xml, комментария, DOCTYPE —
    «<svg» в первых HEAD байтах, если файл начинается с «<»."""
    return ctype in MARKUP_TYPES or ctype.endswith('svg+xml') or (head.startswith(b'<') and b'<svg' in head[:HEAD])


def fetch(sess, url, max_bytes=MAX_FILE, until=None, want_html=False, host_ok=None, html_ok=None):
    """Скачать файл протокола. {'name', 'type', 'data', 'named'} или {'err': причина}: 'html' (страница вместо файла: вход,
    проверка браузера), 'markup' (SVG; XML пропускается), 'size' (больше max_bytes), 'http' (ответ 4xx/5xx, много
    переадресаций), 'net' (сеть, время вышло), 'blocked' (не http/https, адрес во внутренней сети или читается
    по-разному — и на любом шаге переадресации). Соединение — с адресом, который проверен (_vet), без повторного DNS.
    until — time.time(), после которого скачивание прерывается: проверяется перед каждым шагом и DNS, тайм-аут запроса —
    не больше остатка (у requests timeout — только на паузу между пакетами, поэтому срок проверяется и при чтении).
    want_html=True — вместо ошибки 'html' вернуть {'html': текст, 'url': конечный адрес} (разбор страницы, не файл); host_ok(url) —
    проверка адреса на каждом шаге, включая переадресации (нет — 'blocked'); html_ok(url) — то же, но только если ответ оказался
    страницей (файлы с любого хоста качаются как обычно); страница больше HTML_MAX — 'size'."""
    def left():
        if until is None:
            return FETCH_TIMEOUT
        rest = until - time.time()
        return min(FETCH_TIMEOUT, rest) if rest > 0 else None
    try:
        for _ in range(REDIRECTS + 1):
            if left() is None:
                return {'err': 'net'}
            v = _vet(url)
            if not v or (host_ok and not host_ok(url)):
                return {'err': 'blocked'}
            t = left()
            if t is None:
                return {'err': 'net'}
            url = v[3]
            r = _get(sess, url, v[2], t)
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get('location'):
                try:
                    loc = r.headers['location']
                    try:  # как requests: заголовок прочитан как latin-1, а сайты шлют UTF-8 (кириллица в адресе)
                        loc = loc.encode('latin-1').decode('utf-8')
                    except (UnicodeEncodeError, UnicodeDecodeError):
                        pass
                    url = urljoin(url, loc)
                finally:
                    r.close()
                continue
            break
        else:
            return {'err': 'http'}  # больше REDIRECTS переадресаций
        try:
            if r.status_code >= 300:
                return {'err': 'http'}
            ctype = r.headers.get('content-type', '').split(';')[0].strip().lower()
            if 'html' in ctype and not want_html:
                return {'err': 'html'}
            if want_html and 'html' in ctype:
                max_bytes = min(max_bytes, HTML_MAX)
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
            if want_html and ('html' in ctype or bytes(data[:HEAD + 64]).lstrip(b'\xef\xbb\xbf \r\n\t').lower().startswith((b'<!doctype html', b'<html'))):
                if html_ok and not html_ok(url):
                    return {'err': 'blocked'}
                return {'html': bytes(data).decode(getattr(r, 'encoding', None) or 'utf-8', 'replace'), 'url': url}
            head = bytes(data[:HEAD + 64])
            if head.startswith(b'\xef\xbb\xbf'):
                head = head[3:]
            head = head.lstrip().lower()
            if head.startswith((b'<!doctype html', b'<html')):
                return {'err': 'html'}  # страница входа под видом файла
            if _markup(ctype, head):
                return {'err': 'markup'}
            return {'name': _fname(r, url, ctype), 'type': ctype or 'application/octet-stream', 'data': bytes(data),
                    'named': bool(_base_name(_header_name(r.headers.get('content-disposition', '')) or ''))}  # имя прислал сервер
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
