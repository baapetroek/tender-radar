#!/usr/bin/env python3
"""Тендерный радар — робот обновления.

Раз в час: берёт шаблоны из templates.enc.json, обходит площадки, сопоставляет закупки с шаблонами,
шифрует результат в data.enc.json и отправляет на GitHub (сайт baapetroek.github.io/tender-radar).

Переменные окружения (файл /etc/tender-radar.env):
  RADAR_PASSWORD  — пароль сайта (им шифруются данные)
  GITHUB_TOKEN    — токен GitHub с правом записи в репозиторий
  RADAR_REPO      — по умолчанию baapetroek/tender-radar
  RADAR_DIR       — рабочая копия репозитория, по умолчанию /opt/tender-radar/repo
  RADAR_SOURCES   — список площадок через запятую (по умолчанию все)
  RADAR_BASE      — папка установки, по умолчанию /opt/tender-radar (владелец root: код, окружение Python)
  RADAR_VAR       — рабочие файлы робота (кэши, cookie, ключ сервера, журнал), по умолчанию RADAR_BASE/var
"""
import argparse, datetime, json, logging, os, re, subprocess, sys, time, traceback
import requests
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))  # realpath: код живёт в releases/<версия>, указатель code переключается без остановки прогона
from radar.crypto import decrypt_file, decrypt_obj, encrypt_obj, file_salt
from radar import notify, diag, tgbot, sheet, archive, paths
from radar.matcher import Matcher, derive_queries, marks
from radar.klod import Klod
from radar import klod as klod_mod, smart
from radar.similar import Similar
from radar import sources as S
from radar.geo import foreign_reason, locate, by_number as geo_by_number
from radar.geocode import Geocoder, extract as extract_addr

log = logging.getLogger('radar')
PREFIX = {'ЕИС': 'eis', 'ТЭК-Торг': 'tek', 'РАД': 'rad', 'B2B-Center': 'b2b', 'Bidzaar': 'bz', 'Tender.Pro': 'tp', 'Фабрикант': 'fb', 'Росэлторг': 'rt', 'ЭТП ГПБ': 'gpb', 'ЭТП ТМК': 'tmk'}
KEEP_DAYS_AFTER_DEADLINE = 3
MAX_RESULT_CHECKS = 40
RECHECK_HOURS = 6
TRACK_DAYS = 60  # сколько дней после окончания подачи искать новые протоколы


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def git(repo, *args, check=True):
    r = subprocess.run(['git', '-C', repo, *args], capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f'git {" ".join(args)}: {r.stderr.strip()}')
    return r.stdout.strip()


def sync_repo(repo, slug, token):
    url = f'https://x-access-token:{token}@github.com/{slug}.git' if token else f'https://github.com/{slug}.git'
    if not os.path.isdir(os.path.join(repo, '.git')):
        os.makedirs(os.path.dirname(repo), exist_ok=True)
        subprocess.run(['git', 'clone', '-q', '--single-branch', '--branch', 'main', url, repo], check=True)  # ветку docs (архивы документации) не качаем
    git(repo, 'remote', 'set-url', 'origin', url)
    git(repo, 'fetch', '-q', 'origin', 'main')
    git(repo, 'reset', '-q', '--hard', 'origin/main')


REQ = 'requests/run.json'  # кнопка «Обновить» на сайте кладёт сюда запрос на прогон


def requested(slug):
    """Есть ли запрос на прогон с сайта (лёгкая проверка через GitHub API, без клонирования)."""
    tok = os.environ.get('GITHUB_TOKEN')
    h = {'Accept': 'application/vnd.github+json', **({'Authorization': 'Bearer ' + tok} if tok else {})}
    try:
        r = requests.get(f'https://api.github.com/repos/{slug}/contents/{REQ}?ref=main', headers=h, timeout=20)
        return r.status_code == 200
    except requests.RequestException:
        return False


def push(repo, files, msg):
    """Отправить файлы робота на GitHub. Если за время прогона в main появились чужие коммиты (сайт: пометки,
    кнопка «Обновить»), берём свежий origin/main, заново кладём поверх свои файлы и повторяем — без rebase и конфликтов."""
    snap = {}
    for f in files:
        p = os.path.join(repo, f)
        snap[f] = open(p, 'rb').read() if os.path.isfile(p) else None
    for i in range(5):
        for f, data in snap.items():
            p = os.path.join(repo, f)
            if data is None:
                if os.path.isfile(p):
                    os.remove(p)
            else:
                os.makedirs(os.path.dirname(p) or repo, exist_ok=True)
                with open(p, 'wb') as fh:
                    fh.write(data)
        present = [f for f in files if os.path.exists(os.path.join(repo, f)) or git(repo, 'ls-files', f, check=False)]
        if present:
            git(repo, 'add', '-A', '--', *present)
        staged = subprocess.run(['git', '-C', repo, 'diff', '--cached', '--quiet']).returncode != 0
        ahead = int(git(repo, 'rev-list', '--count', 'origin/main..HEAD', check=False) or 0)
        if not staged and not ahead:
            log.info('Изменений нет — пуш не нужен')
            return
        if staged:
            git(repo, '-c', 'user.name=tender-radar-bot', '-c', 'user.email=369544106+baapetroek@users.noreply.github.com', 'commit', '-q', '-m', msg)
        r = subprocess.run(['git', '-C', repo, 'push', '-q', 'origin', 'HEAD:main'], capture_output=True, text=True)
        if r.returncode == 0:
            log.info('Отправлено на GitHub' + (f' (с попытки {i + 1})' if i else ''))
            return
        log.warning('push не прошёл (%s) — беру свежий main и повторяю', r.stderr.strip()[:200])
        time.sleep(3 + 5 * i)
        git(repo, 'fetch', '-q', 'origin', 'main', check=False)
        git(repo, 'reset', '-q', '--hard', 'origin/main')
    raise RuntimeError('не удалось отправить на GitHub после 5 попыток')


def migrate_iter(pw):
    """Перешифровать templates/state/found.enc.json с текущим числом итераций PBKDF2 (через GitHub API, атомарно по sha)."""
    import base64
    from radar.crypto import ITER, decrypt_obj
    for name in ('templates.enc.json', 'state.enc.json', 'found.enc.json'):
        raw, sha = tgbot.gh_get(name)
        if not raw:
            continue
        E = json.loads(raw)
        if E.get('iter', 0) >= ITER:
            continue
        new = encrypt_obj(decrypt_obj(E, pw), pw, base64.b64decode(E['salt']))
        r = tgbot.gh_put(name, json.dumps(new).encode(), sha, f'Шифрование {name}: PBKDF2 {ITER}')
        log.info('%s перешифрован (PBKDF2 %d → %d): HTTP %s', name, E.get('iter', 0), ITER, r.status_code)


def vault_load():
    """Логины площадок из vault.enc.json (мастер-пароль VAULT_PASSWORD): список {platform, url, login, password, note}."""
    tok, slug = os.environ.get('GITHUB_TOKEN'), os.environ.get('RADAR_REPO', 'baapetroek/tender-radar')
    pw = os.environ.get('VAULT_PASSWORD')
    if not pw:  # мастер-пароль, переданный с сайта (зашифрован ключом сервера)
        from radar import serverkey
        pw = serverkey.vault_password(slug, os.environ.get('RADAR_DIR', '/opt/tender-radar/repo'))
    if not pw:
        return None
    E = None
    if tok:  # свежая версия прямо с GitHub (сохранили на сайте минуту назад — локальная копия может отставать)
        try:
            r = requests.get(f'https://api.github.com/repos/{slug}/contents/vault.enc.json', params={'ref': 'main'}, timeout=30,
                             headers={'Authorization': 'Bearer ' + tok, 'Accept': 'application/vnd.github.raw+json'})
            if r.status_code == 200:
                E = r.json()
        except (requests.RequestException, ValueError):
            pass
    if E is None:
        path = os.path.join(os.environ.get('RADAR_DIR', '/opt/tender-radar/repo'), 'vault.enc.json')
        if not os.path.exists(path):
            return None
        E = json.load(open(path))
    from radar.crypto import decrypt_obj
    return decrypt_obj(E, pw).get('rows', [])


def vault_check():
    try:
        rows = vault_load()
    except Exception as e:
        return 'ERR:' + (str(e) if 'vault-access' in str(e) else 'мастер-пароль не подходит к хранилищу')
    if rows is None:
        return 'ERR:нет мастер-пароля (передайте доступ с сайта: «Логины площадок» → «Дать доступ роботу») или хранилища vault.enc.json'
    from collections import Counter
    c = Counter(r.get('platform') or 'без названия' for r in rows)
    return 'OK:' + str(len(rows)) + ' записей: ' + ', '.join(f'{k} {v}' for k, v in c.most_common())


def make_id(platform, num):
    # тот же формат, что у прежнего сборщика (кириллица → _xx), чтобы сохранились отметки на сайте
    s = PREFIX.get(platform, 'x') + '-' + re.sub(r'[А-Яа-яЁё]', lambda m: '_%x' % ord(m.group()), num)
    return re.sub(r'[^A-Za-z0-9_\-.~:@+]', '', s)[:120]


def to_tender(platform, it, tids, found):
    num = str(it.get('n') or '').strip()
    return {
        'id': make_id(platform, num), 'title': it.get('t') or '', 'customer': it.get('c') or '', 'inn': it.get('inn') or '',
        **({'kpp': it['kpp']} if it.get('kpp') else {}),
        'law': it.get('law') or '', 'method': (it.get('m') or '').split(' · ', 1)[-1] if ' · ' in (it.get('m') or '') else '',
        'number': num, 'price': it.get('pr'), 'currency': it.get('cur') or 'RUB', 'platform': platform, 'deadline': it.get('d') or '',
        'region': it.get('reg') or '', 'url': it.get('u') or '', 'templateIds': tids, 'status': 'new', 'foundAt': found,
        'published': it.get('pub') or '',
        **({'agg': True} if it.get('agg') else {}),
        **({'eis': it['eis']} if it.get('eis') else {}),
        **({'why': it['why']} if it.get('why') else {}),
        'kind': it.get('kind') or '', **({'prequal': it['prequal']} if it.get('prequal') else {}), **({'frame': True} if it.get('frame') else {}), **({'ml': it['ml']} if it.get('ml') is not None else {}),
        'score': it.get('score') or 0, 'tier': 'exact' if (it.get('score') or 0) >= 3 else 'maybe',
    }


def etp_links(raw_by_platform):
    """Карта «реестровый номер ЕИС → (площадка, ссылка на карточку)» по сырым записям ВСЕХ площадок (до отбора по шаблонам).
    Номер ЕИС дают: РАД (eisNumber в поле n), Фабрикант (eis), ТЭК-Торг и ЭТП ТМК (registryNumber в n). У Росэлторга, ЭТП ГПБ,
    B2B-Center, Bidzaar, Tender.Pro номера ЕИС в выдаче нет. Не берём ЕИС, агрегаторные записи ТЭК-Торг (bi_*: ссылка у них в ЕИС)
    и ссылки в zakupki.gov.ru."""
    out = {}
    for name, items in raw_by_platform:
        if name == 'ЕИС':
            continue
        for it in items:
            u = it.get('u') or ''
            if it.get('agg') or not u.startswith('https://') or 'zakupki.gov.ru' in u:
                continue
            n = next((str(k).strip() for k in (it.get('eis'), it.get('eisNumber'), it.get('n'))
                      if re.fullmatch(r'\d{11}|\d{19}', str(k or '').strip())), '')
            if n and n not in out:  # номер ЕИС — из eis/eisNumber, иначе из n, если n строго 11 или 19 цифр
                out[n] = (name, u)
    return out


def prequal_links(raw_by_platform):
    """Карта «номер ЕИС → prequal» по сырым записям площадок: признак отбора у РАД и др. стоит в способе/форме закупки, а запись ЕИС
    (на неё ведут пометки) его не видит. Ключи те же, что в etp_links; пустые значения не пишутся."""
    out = {}
    for name, items in raw_by_platform:
        if name == 'ЕИС':
            continue
        for it in items:
            n = next((str(k).strip() for k in (it.get('eis'), it.get('eisNumber'), it.get('n'))
                      if re.fullmatch(r'\d{11}|\d{19}', str(k or '').strip())), '')
            v = smart.prequal(it.get('t'), ((it.get('m') or '') + ' ' + (it.get('form') or '')).strip()) if n else ''
            if v and out.get(n) != 'by':
                out[n] = v
    return out


def frame_links(raw_by_platform):
    """Номера ЕИС, у которых хотя бы одна запись площадки говорит о рамочном договоре (ключи те же, что в prequal_links)."""
    out = set()
    for name, items in raw_by_platform:
        if name == 'ЕИС':
            continue
        for it in items:
            n = next((str(k).strip() for k in (it.get('eis'), it.get('eisNumber'), it.get('n'))
                      if re.fullmatch(r'\d{11}|\d{19}', str(k or '').strip())), '')
            if n and smart.frame(it.get('t'), ((it.get('m') or '') + ' ' + (it.get('form') or '')).strip()):
                out.add(n)
    return out


def match_record(platform, it, links, pq, frames, old_by_id):
    """Запись площадки для сопоставления с шаблонами: у записи ЕИС метки prequal и frame берутся по тем же правилам, что в
    relink_eis (с записей площадок по номеру ЕИС или из прошлого прогона) — иначе рамочные шаблоны её не увидят."""
    if platform != 'ЕИС':
        return it
    num = str(it.get('n') or '').strip()
    prequal, frame = marks(it)
    old = (old_by_id or {}).get(make_id(platform, num)) or {}
    frame = bool(frame or num in frames or (num not in links and old.get('frame')))
    prequal = prequal or pq.get(num) or ('' if num in links else old.get('prequal') or '')
    return {**it, 'prequal': '' if frame and prequal == 'pq' else prequal, 'frame': frame}


def relink_eis(fresh, links, old_by_id=None, pq=None, frames=None):
    """Записи ЕИС (platform и id остаются прежними — на них держатся пометки, carry_over и dedupe): основная ссылка url — на площадку
    проведения, её название — в etp, ссылка на ЕИС — в eisUrl. Номера нет в карте, но в прошлом прогоне ссылка уже была на площадку
    (площадка в этот раз не вернула закупку) — берём прежнюю. Метки prequal и frame переносятся с записей площадок по номеру ЕИС;
    у рамочной закупки (любой площадки, в том числе из прошлых прогонов) метка 'pq' снимается. Возвращает число записей со ссылкой."""
    old_by_id = old_by_id or {}
    n = 0
    for t in fresh.values():
        if smart.frame(t.get('title'), t.get('method')):  # и прежние записи, которые в этом прогоне не пересчитывались
            t['frame'] = True
        if t.get('frame') and t.get('prequal') == 'pq':
            del t['prequal']
        if t.get('platform') != 'ЕИС':
            continue
        hit = links.get(str(t.get('number') or ''))
        v = (pq or {}).get(str(t.get('number') or ''))
        if not v and not hit and not t.get('prequal'):  # площадка с этим номером не ответила — прежняя метка; иначе ошибочная осталась бы навсегда
            v = (old_by_id.get(t['id']) or {}).get('prequal')
        num = str(t.get('number') or '')
        if num in (frames or ()) or (not hit and (old_by_id.get(t['id']) or {}).get('frame')):
            t['frame'] = True
        if v and not t.get('prequal') and not (v == 'pq' and t.get('frame')):
            t['prequal'] = v  # признак отбора найден у записи площадки с тем же номером ЕИС
        if t.get('frame') and t.get('prequal') == 'pq':
            del t['prequal']
        cur = t.get('url') or ''
        eis_u = t.get('eisUrl') or (cur if 'zakupki.gov.ru' in cur else '') or S.eis_link(t.get('number'))
        if not hit:
            prev = old_by_id.get(t['id']) or {}
            if prev.get('etp') and prev.get('url') and 'zakupki.gov.ru' not in prev['url']:
                hit = (prev['etp'], prev['url'])
        if hit:
            t['etp'], t['url'] = hit
            if eis_u:
                t['eisUrl'] = eis_u
            n += 1
    return n


NO_DEADLINE_DAYS = 60
RUN_T0 = time.time()
RUN_BUDGET = int(os.environ.get('RADAR_RUN_BUDGET_MIN', '38')) * 60  # служба: TimeoutStartSec=50min
POLL_BUDGET = int(os.environ.get('RADAR_POLL_MIN', '30')) * 60  # опрос площадок; остальное до 50 мин — на обработку и отправку
PLATFORM_SOFT_LIMIT = int(os.environ.get('RADAR_PLATFORM_SOFT_MIN', '15')) * 60  # мягкий лимит на площадку: дальше слова не перебираются
# Свои мягкие лимиты площадок, мин. ТЭК-Торг: 18.12 упёрся в 15 мин (901 с), полный перебор ~988 с — даём 22 мин.
# ЕИС: 22.12 за 15 мин проходила ~104 из 155 запросов (круг за 2–3 прогона); 23.12 по решению пользователя — 25 мин.
# ТЭК-Торг: 23–24.12 перебор обрезан на ~1320 с (22 мин), полное время неизвестно; по решению пользователя 24.12 — 26 мин.
PLATFORM_SOFT_DEFAULT = {'ТЭК-Торг': 26, 'ЕИС': 25}


def parse_soft_limits(text, default=None):
    """Словарь {площадка: секунды} из PLATFORM_SOFT_DEFAULT и строки вида «ТЭК-Торг=22, ЕИС=10» (минуты;
    переменная RADAR_PLATFORM_SOFT_BY). Неверные элементы пропускаются с предупреждением."""
    out = {k: v * 60 for k, v in (PLATFORM_SOFT_DEFAULT if default is None else default).items()}
    for part in (text or '').split(','):
        if not part.strip():
            continue
        name, _, val = part.partition('=')
        try:
            m = int(val.strip())
            if m <= 0 or not name.strip():
                raise ValueError
            out[name.strip()] = m * 60
        except ValueError:
            log.warning('RADAR_PLATFORM_SOFT_BY: не понял «%s» (нужно Площадка=минуты) — пропускаю', part.strip())
    return out


PLATFORM_SOFT_LIMITS = parse_soft_limits(os.environ.get('RADAR_PLATFORM_SOFT_BY', ''))


def soft_limits(names):
    """Мягкий лимит каждой площадки, с (не больше лимита опроса — дальше всё равно остановит он)."""
    cap = min(POLL_BUDGET, RUN_BUDGET)
    return {n: min(PLATFORM_SOFT_LIMITS.get(n, PLATFORM_SOFT_LIMIT), cap) for n in names}


def poll_order(want, prev_skip):
    """Порядок опроса: пропущенные в прошлый раз — первыми, затем площадки с увеличенным мягким лимитом
    (чтобы они стартовали в первой волне и успели свой лимит до конца опроса), затем остальные в прежнем порядке."""
    head = [x for x in prev_skip if x in want]
    long_ = [x for x in want if x not in head and PLATFORM_SOFT_LIMITS.get(x, 0) > PLATFORM_SOFT_LIMIT]
    return head + long_ + [x for x in want if x not in head and x not in long_]
PARALLEL_SOURCES = int(os.environ.get('RADAR_PARALLEL', '4'))  # 23.12: 3 -> 4 — ЕИС 25 мин и ТЭК-Торг 22 мин (24.12 — 26) занимают два потока на весь опрос  # площадки опрашиваются одновременно, у каждой своя сессия
DEEP_DEADLINE = int(os.environ.get('RADAR_DEEP_END_MIN', '42')) * 60  # после этого (от старта прогона) Клод не начинает глубокую проверку
POST_DEADLINE = int(os.environ.get('RADAR_POST_END_MIN', '43')) * 60  # после этого не начинаются проверки итогов и запросы геокодера; сохранение и push — всегда
DEADLINES_DEFAULT = (30 * 60, 42 * 60, 43 * 60)


def check_deadlines():
    """Сроки должны идти по порядку: опрос < Клод <= итоги < 48 мин (служба убивает прогон на 50-й)."""
    global POLL_BUDGET, DEEP_DEADLINE, POST_DEADLINE
    if not (POLL_BUDGET < DEEP_DEADLINE <= POST_DEADLINE < 48 * 60):
        log.warning('Сроки прогона заданы неверно (опрос %d, Клод %d, итоги %d мин; нужно опрос < Клод <= итоги < 48) — беру 30, 42, 43',
                    POLL_BUDGET // 60, DEEP_DEADLINE // 60, POST_DEADLINE // 60)
        POLL_BUDGET, DEEP_DEADLINE, POST_DEADLINE = DEADLINES_DEFAULT
        return False
    return True


def late(limit):
    return time.time() - RUN_T0 > limit


def dedupe(fresh, tracked=(), marked=()):
    """Удаление дублей (после того как добавлены прежние закупки не ответивших и неполных площадок):
    - чужие закупки ТЭК-Торг (bi_*), если та же закупка есть из ЕИС, — оставляем ЕИС;
    - 223-ФЗ: одна закупка в ЕИС и на площадке (номер или реестровый номер eis) — оставляем ссылку на площадку.
    Закупки с пометками и отслеживаемые не удаляются. Возвращает число удалённых."""
    keep = set(tracked) | set(marked)
    eis_numbers = {t.get('number') for t in fresh.values() if t.get('platform') == 'ЕИС'}
    gone = [k for k, t in fresh.items() if t.get('agg') and t.get('number') in eis_numbers and k not in keep]
    for k in gone:
        del fresh[k]
    etp_numbers = set()
    for t in fresh.values():
        if t.get('platform') != 'ЕИС':
            etp_numbers |= {t.get('number'), t.get('eis')}
    etp_numbers.discard(None)
    etp_numbers.discard('')
    gone2 = [k for k, t in fresh.items() if t.get('platform') == 'ЕИС' and t.get('number') in etp_numbers and k not in keep]
    for k in gone2:
        del fresh[k]
    return len(gone) + len(gone2)


def stale_no_deadline(pub):
    """Закупка без срока подачи, объявленная больше NO_DEADLINE_DAYS дней назад (или без даты объявления — тогда нет)."""
    try:
        dt = datetime.datetime.fromisoformat(str(pub).replace('Z', '+00:00'))
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=S.MSK)
    return dt < datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=NO_DEADLINE_DAYS)


MARKED_NO_DEADLINE_DAYS = 60


def marked_current(t):
    """Закупку с пометкой ещё держать: подача не закончилась; без срока подачи — найдена не раньше MARKED_NO_DEADLINE_DAYS назад."""
    if t.get('deadline'):
        return S.is_open(t['deadline'])
    try:
        found = datetime.datetime.fromisoformat(str(t.get('foundAt')).replace('Z', '+00:00'))
    except ValueError:
        return False
    if found.tzinfo is None:
        found = found.replace(tzinfo=S.MSK)
    return found > datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=MARKED_NO_DEADLINE_DAYS)


def carry_over(old_tenders, fresh, ok, partial, tracked=(), marked=()):
    """Перенос прежних закупок в fresh: площадка не ответила или собрала не всё — её закупки, ещё актуальные, сохраняются;
    отслеживаемые — всегда; с пометкой или заметкой (marked) — пока подача не закончилась (без срока подачи — MARKED_NO_DEADLINE_DAYS
    с foundAt), даже если закупка больше не проходит ни в один шаблон. Отключённые площадки (S.DISABLED) не опрашиваются, поэтому «не ответившими» не считаются:
    их прежние закупки без пометок убираются, с пометкой — живут до срока подачи (+KEEP_DAYS_AFTER_DEADLINE),
    отслеживаемые — как раньше. Возвращает (сохранено, отброшено не из России, убрано с отключённых)."""
    kept = foreign = off_dropped = 0
    for t in old_tenders:
        if t['id'] not in tracked and t['id'] not in marked and foreign_reason(t):
            foreign += 1
            continue  # только Россия; закупки с пометками пользователя не трогаем
        if t.get('platform') in S.DISABLED and t['id'] not in tracked and t['id'] not in marked:
            off_dropped += 1  # их берём через ЕИС
            continue
        if t['id'] not in fresh and (t['id'] in tracked or (t['id'] in marked and marked_current(t))
                                     or ((t.get('platform') not in ok or t.get('platform') in partial) and still_relevant(t))):
            fresh[t['id']] = t
            kept += 1
    return kept, foreign, off_dropped


def archive_input(old_tenders, fresh):
    """Прежние закупки для архива завершённых (archive.update помечает «завершённой» каждую, которой нет в новом списке).
    Не берём: не из России; закупки отключённой площадки, убранные carry_over до окончания подачи (+3 дня), — они
    не завершены, просто больше не показываются (их берём через ЕИС)."""
    return [t for t in old_tenders if not foreign_reason(t)
            and not (t.get('platform') in S.DISABLED and t['id'] not in fresh and still_relevant(t))]


def still_relevant(t):
    d = t.get('deadline')
    if not d:
        # без срока подачи: старые (объявлены больше NO_DEADLINE_DAYS назад) не переносим из прошлого прогона
        return not stale_no_deadline(t.get('published'))
    try:
        dt = datetime.datetime.fromisoformat(d.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=S.MSK)
        return dt > datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=KEEP_DAYS_AFTER_DEADLINE)
    except ValueError:
        return True


# ---------------------------------------------------------------- файлы протоколов для сайта
# Протоколы отслеживаемых закупок сохраняются в репозиторий: protocols/<sha256(адрес)[:20]>.enc.json, зашифрованы паролем
# сайта с солью data.enc.json ({'name', 'type', 'b64'}); у протокола в result.protocols — 'file' и 'size'.
PROTO_DIR = 'protocols'
PROTO_MAX = 10 * 1024 * 1024       # файл больше — не сохраняем (в Telegram уходит до notify.MAX_FILE, как раньше)
PROTO_PER_TENDER = 4               # сохранений на закупку за прогон
PROTO_RUN_FILES = 25               # сохранений за прогон
PROTO_RUN_BYTES = 50 * 1024 * 1024  # байт за прогон (в репозитории файл ~1,8 раза больше: base64 дважды)
PROTO_TRIES = 4                    # неудачных попыток на протокол при постоянных ошибках (PROTO_FINAL_ERR)
PROTO_RETRY_DAYS = 7               # временные ошибки (403, сеть): повтор при каждой проверке итогов (не чаще RECHECK_HOURS)
                                   # ещё столько дней с первой ошибки (fileErrAt), потом — стоп
PROTO_FINAL_ERR = ('html', 'size', 'markup', 'blocked')  # 'size' и 'blocked' — сразу стоп, остальные — PROTO_TRIES попыток
PROTO_FETCH_SEC = 90               # на одно скачивание
PROTO_OFF_HOSTS = {'Tender.Pro': ('tender.pro',)}  # адреса отключённых площадок (S.DISABLED) — файлы с них не качаем


def proto_path(url):
    import hashlib
    return PROTO_DIR + '/' + hashlib.sha256(url.encode()).hexdigest()[:20] + '.enc.json'


def proto_host_off(url):
    from urllib.parse import urlsplit
    host = (urlsplit(url).hostname or '').lower()
    return any(host == h or host.endswith('.' + h) for name in S.DISABLED for h in PROTO_OFF_HOSTS.get(name, ()))


class ProtoStore:
    """Сохранение файлов протоколов в рабочую копию репозитория с лимитами прогона. files — пути для push()."""

    def __init__(self, repo, pw, salt):
        self.repo, self.pw, self.salt = repo, pw, salt
        self.files, self.n, self.bytes = [], 0, 0

    def _abs(self, rel):
        return os.path.join(self.repo, rel)

    def exists(self, rel):
        """Файл есть и зашифрован текущей солью (соль в начале файла — читаем только её, файл бывает ~18 МБ)."""
        import base64
        try:
            with open(self._abs(rel)) as fh:
                m = re.search(r'"salt":\s*"([^"]+)"', fh.read(400))
            return bool(m) and base64.b64decode(m[1]) == self.salt
        except (OSError, ValueError):
            return False

    def room(self, size=0):
        return self.n < PROTO_RUN_FILES and self.bytes + size <= PROTO_RUN_BYTES

    def keep(self, rel):
        if rel not in self.files:
            self.files.append(rel)

    def save(self, rel, f):
        import base64
        path = self._abs(rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        E = encrypt_obj({'name': f['name'], 'type': f['type'], 'b64': base64.b64encode(f['data']).decode()}, self.pw, self.salt)
        with open(path + '.tmp', 'w') as fh:
            json.dump(E, fh)
        os.replace(path + '.tmp', path)
        self.n += 1
        self.bytes += len(f['data'])
        self.keep(rel)

    def load(self, rel):
        """(имя, байты) сохранённого файла — для повторной отправки в Telegram без скачивания."""
        import base64
        try:
            o = decrypt_file(self._abs(rel), self.pw)
            return o['name'], base64.b64decode(o['b64'])
        except Exception:
            return None


def _iso_age(stamp, now):
    """Сколько прошло с отметки времени stamp (ISO) до now (ISO или None — сейчас); None, если отметка не читается."""
    def dt(x):
        d = datetime.datetime.fromisoformat(str(x).replace('Z', '+00:00'))
        return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)
    try:
        return (dt(now) if now else datetime.datetime.now(datetime.timezone.utc)) - dt(stamp)
    except (TypeError, ValueError):
        return None


def proto_retry(p, now=None):
    """Можно ли ещё раз скачать файл протокола после прежних ошибок. Временные ('http', 'net') — PROTO_RETRY_DAYS с первой
    ошибки (fileErrAt); 'size', 'blocked' — нет; 'html', 'markup' — до PROTO_TRIES попыток."""
    err = p.get('fileErr')
    if not err:
        return True
    if err in ('size', 'blocked'):
        return False
    if err in PROTO_FINAL_ERR:
        return p.get('fileTries', 0) < PROTO_TRIES
    age = _iso_age(p.get('fileErrAt'), now) if p.get('fileErrAt') else None
    return age is None or age < datetime.timedelta(days=PROTO_RETRY_DAYS)


PROTO_KEYS = ('file', 'size', 'fileErr', 'fileTries', 'fileErrAt', 'expanded', 'parent')


def _proto_ok(p):
    for k in ('fileErr', 'fileTries', 'fileErrAt'):
        p.pop(k, None)


PROTO_PAGES = 3          # страниц ЕИС на закупку за прогон при разборе протокола (сама ссылка + до двух вглубь)
PROTO_PAGE_PAUSE = 1     # пауза между запросами страниц, с
EIS_STATS = {'pages': 0, 'files': 0}  # за прогон: страниц ЕИС разобрано, файлов-вложений найдено (в журнал — только числа)


def eis_expand(sess, url, pages, deadline=None, first_html=None):
    """Ссылка протокола ведёт на страницу ЕИС, а не на файл: разобрать её и найти вложения ([{'name', 'url'}]).
    Нет вложений — смотрим страницы протоколов с неё (на 1 уровень вглубь). pages — [осталось страниц на закупку];
    first_html — страница url, уже полученная (второй раз не запрашиваем). Страницы — через notify.fetch (проверка адреса и
    переадресаций, только ЕИС, до HTML_MAX, срок deadline)."""
    files, todo, seen = [], [(url, 0)], {url}
    while todo and pages[0] > 0:
        if deadline and time.time() > deadline:
            break
        u, lvl = todo.pop(0)
        if first_html is not None and u == url:
            h, first_html = first_html, None
        else:
            pages[0] -= 1
            time.sleep(PROTO_PAGE_PAUSE)
            f = notify.fetch(sess, u, max_bytes=notify.HTML_MAX, until=deadline, want_html=True, host_ok=S.is_eis_url)
            if 'html' not in f:
                continue
            h = f['html']
        EIS_STATS['pages'] += 1
        for f in S.eis_files(h, u):
            if f['url'] not in {x['url'] for x in files}:
                files.append(f)
        if not files and lvl == 0:
            todo += [(x, 1) for x in S.eis_protocol_pages(h, u) if x not in seen][:2]
            seen.update(x for x, _ in todo)
    EIS_STATS['files'] += len(files)
    return files[:PROTO_PER_TENDER]


def proto_files(nr, new_p, sess, store, deadline=None, now=None, stats=None):
    """Скачать файлы протоколов закупки: новые (их первые два уходят в Telegram — до notify.MAX_FILE, как раньше) и прежние
    без файла (докачка, без повторной отправки). Сохраняет для сайта (store; None — только для отправки), пишет в протокол
    file/size или fileErr/fileTries/fileErrAt. Возвращает [(имя, байты)] для notify.send — каждый файл скачивается один раз.
    now — время проверки (ISO) для повторов после ошибок; stats — Counter: ошибки по видам (в журнал — только счётчики:
    он публикуется открыто, адреса протоколов и номера отслеживаемых закупок раскрыли бы пометки)."""
    from urllib.parse import urlsplit
    stats = {} if stats is None else stats
    send = [p['url'] for p in new_p[:2]]
    attach, per, pages = {}, 0, [PROTO_PAGES]
    queue = sorted(nr.get('protocols', []), key=lambda p: p.get('url') not in send)
    for p in queue:  # вложения, найденные на странице ЕИС, дописываются в конец и скачиваются в этом же проходе
        url = p.get('url') or ''
        if p.get('expanded'):
            continue  # страница уже разобрана, её файлы — отдельные записи ниже
        try:
            if urlsplit(url).scheme not in ('http', 'https'):
                continue
        except ValueError:
            continue
        rel, to_tg = proto_path(url), url in send
        if store and store.exists(rel):  # уже скачан (этой закупкой или другой с тем же адресом) — не качаем повторно
            f = store.load(rel) if to_tg else True
            if f:  # для Telegram файл не прочитался (повреждён) — ниже скачаем заново обычным путём и перезапишем
                p['file'] = rel
                _proto_ok(p)
                if to_tg:
                    attach[url] = f
                continue
        if store:
            p.pop('file', None)  # ссылка есть, а файла нет (или он на старой соли) — скачаем заново
        off = proto_host_off(url)  # площадка отключена: для сайта не сохраняем, но в Telegram приложим, как раньше
        if off and not to_tg:
            continue
        can_save = bool(store) and not off and proto_retry(p, now) and per < PROTO_PER_TENDER and store.room() and not (deadline and time.time() > deadline)
        if not (can_save or to_tg):
            continue
        if can_save:
            per += 1
        eis = can_save and S.is_eis_url(url) and not p.get('parent') and pages[0] > 0
        f = notify.fetch(sess, url, max_bytes=notify.MAX_FILE if to_tg else PROTO_MAX, until=time.time() + PROTO_FETCH_SEC,
                         want_html=eis, html_ok=S.is_eis_url if eis else None)
        page_html = f.get('html')
        if 'err' not in f and 'html' not in f and to_tg:
            attach[url] = (f['name'], f['data'])
        if not can_save:
            continue
        if page_html is not None:
            f = {'err': 'html'}  # страница (не файл): разбираем, а если вложений нет — обычная ошибка
            subs = eis_expand(sess, url, pages, deadline=deadline, first_html=page_html)
            if subs:
                have = {x.get('url') for x in nr['protocols']}
                for sf in subs:
                    if sf['url'] not in have:
                        c = {'name': sf['name'] or p.get('name') or 'Протокол', 'url': sf['url'], 'date': p.get('date', ''),
                             'final': p.get('final', False), 'parent': url}
                        nr['protocols'].append(c)
                        queue.append(c)
                p['expanded'] = True
                _proto_ok(p)
                continue
        if 'err' not in f and len(f['data']) > PROTO_MAX:
            f = {'err': 'size'}
        if 'err' in f:
            prev = p.get('fileErr')  # вид ошибки сменился (временная ↔ постоянная) — попытки считаются заново
            same = bool(prev) and (prev in PROTO_FINAL_ERR) == (f['err'] in PROTO_FINAL_ERR)
            p['fileErr'] = f['err']
            p['fileTries'] = p.get('fileTries', 0) + 1 if same else 1
            if f['err'] in PROTO_FINAL_ERR:
                p.pop('fileErrAt', None)
            else:
                p.setdefault('fileErrAt', now or _now_iso())
            stats[f['err']] = stats.get(f['err'], 0) + 1
            continue
        if not store.room(len(f['data'])):
            continue  # лимит прогона — сохраним при следующей проверке
        try:
            store.save(rel, f)
        except Exception as e:
            k = 'write:' + type(e).__name__
            stats[k] = stats.get(k, 0) + 1
            continue
        p['file'], p['size'] = rel, len(f['data'])
        _proto_ok(p)
    return [attach[u] for u in send if u in attach]


def _now_iso():
    return now()


def proto_stats_text(stats):
    """Счётчики ошибок для журнала: «http 2, net 1» (без адресов и номеров закупок)."""
    return ', '.join(f'{k} {v}' for k, v in sorted(stats.items()))


def need_files(r, now=None):
    """У результата есть протокол, файл которого ещё можно скачать (нет file, повтор после ошибок не исчерпан, площадка не отключена)."""
    from urllib.parse import urlsplit
    for p in r.get('protocols') or []:
        url = p.get('url') or ''
        try:
            ok = urlsplit(url).scheme in ('http', 'https')
        except ValueError:
            ok = False
        if ok and not p.get('file') and not p.get('expanded') and not proto_host_off(url) and proto_retry(p, now):
            return True
    return False


def result_plan(t, r, now_utc, force=False):
    """Что делать с отслеживаемой закупкой при проверке итогов: 'open' (подача идёт), 'off' (площадка отключена), 'old' (закрыта
    давно, TRACK_DAYS), 'recent' (проверена меньше RECHECK_HOURS назад) — пропустить; 'full' — запросить страницу площадки;
    'files' — только докачать файлы по уже известным ссылкам (закупка давно закрыта, а у протоколов нет файла: без этого
    протоколы, найденные до появления файлов на сайте, оставались бы одной ссылкой навсегда)."""
    if S.is_open(t.get('deadline')):
        return 'open'
    if t.get('platform') in S.DISABLED:
        return 'off'
    stale = False
    try:
        dl = datetime.datetime.fromisoformat((t.get('deadline') or '').replace('Z', '+00:00'))
        if dl.tzinfo is None:
            dl = dl.replace(tzinfo=S.MSK)
        stale = now_utc - dl > datetime.timedelta(days=TRACK_DAYS)
    except ValueError:
        pass
    if r.get('checkedAt'):
        try:
            age = now_utc - datetime.datetime.fromisoformat(r['checkedAt'].replace('Z', '+00:00'))
            if age < datetime.timedelta(hours=RECHECK_HOURS) and not force:
                return 'recent'
        except ValueError:
            pass
    if stale:
        return 'files' if need_files(r, now=now_utc.isoformat()) else 'old'
    return 'full'


def apply_result(t, r, nr, sess, store, stamp, deadline=None, stats=None, fetch=True):
    """Итоги закупки t после проверки: r — прежние (t['result']), nr — свежие с площадки. Переносит сведения о файлах,
    скачивает файлы протоколов (proto_files), присылает новые протоколы (каждый — один раз), пишет t['result'].
    stats — счётчики ошибок (см. proto_files); fetch=False (--dry-run) — файлы не скачиваются и не пишутся.
    Возвращает True, если сообщение отправлено."""
    stats = {} if stats is None else stats
    sent = False
    nr = {**r, **{k: v for k, v in nr.items() if v}}
    nr['checkedAt'] = stamp
    oldp = {p.get('url'): p for p in r.get('protocols', [])}
    for p in nr.get('protocols', []):  # свежий список с площадки — без file/fileErr: переносим из прежнего
        o = oldp.get(p.get('url'))
        if o is not None and o is not p:
            for k in PROTO_KEYS:
                if k in o and k not in p:
                    p[k] = o[k]
    if nr.get('protocols') is not r.get('protocols'):  # скачанный протокол пропал со страницы площадки — файл оставляем
        urls = {p.get('url') for p in nr.get('protocols', [])}
        nr['protocols'] = nr.get('protocols', []) + [p for p in r.get('protocols', []) if (p.get('file') or p.get('parent')) and p.get('url') not in urls]
    done = set(r.get('sentUrls') or ([p['url'] for p in r.get('protocols', [])] if r.get('sentAt') else []))
    new_p = [p for p in nr.get('protocols', []) if p['url'] not in done and not p.get('parent')]  # вложения страницы протокола в Telegram отдельно не шлём
    if not fetch:
        att = []  # --dry-run: без скачивания (и notify.send не качает сам)
    else:
        try:
            att = proto_files(nr, new_p, sess, store, deadline=deadline, now=stamp, stats=stats)
        except Exception as e:  # файлы для сайта не должны мешать отправке в Telegram
            k = 'exc:' + type(e).__name__
            stats[k] = stats.get(k, 0) + 1
            att = None
    sent_set = done | {p['url'] for p in new_p}  # вложения страницы протокола отдельно не рассылаем: родитель уже учтён
    kids = {p['url'] for p in nr.get('protocols', []) if p.get('parent') in sent_set}
    if kids - sent_set and not new_p and done:
        nr['sentUrls'] = sorted(sent_set | kids)
    if new_p:
        nr.setdefault('foundAt', stamp)
        head = 'Итоги закупки' if any(p.get('final') for p in new_p) else 'Новый протокол по закупке'
        if notify.configured() and notify.send(t, nr, sess, protos=new_p, head=head, files=att):
            nr['sentAt'] = stamp
            nr['sentUrls'] = sorted(sent_set | kids)
            sent = True
    t['result'] = nr
    return sent


def proto_store(repo, pw, dry_run=False):
    """Хранилище файлов протоколов прогона: None без соли данных и при --dry-run (тогда файлы не качаются и не пишутся)."""
    if dry_run:
        return None
    psalt = file_salt(os.path.join(repo, 'data.enc.json'))  # соль данных: сайт расшифровывает файлы тем же ключом
    return ProtoStore(repo, pw, psalt) if psalt else None


def read_archive(path, pw):
    """(закупки архива, прочитан ли он). Архив есть, но не расшифровался — ([], False): чистить protocols/ по такому
    архиву нельзя (удалились бы файлы закупок, которые есть только в нём)."""
    try:
        return (decrypt_file(path, pw).get('tenders', []) if os.path.exists(path) else []), True
    except Exception:
        return [], False


def write_archive(repo, pw, old_tenders, tenders, stamp, salt):
    """Обновить archive.enc.json. (архив, прочитан ли прежний). Прежний не расшифровался — файл не перезаписывается
    (и не коммитится: в run он не попадает в files), иначе архив потерялся бы; следующий прогон прочитает его снова."""
    arc_path = os.path.join(repo, 'archive.enc.json')
    old_arc, arc_ok = read_archive(arc_path, pw)
    arc, arc_new = archive.update(old_arc, old_tenders, tenders, stamp)
    if arc_ok:
        with open(arc_path, 'w') as fh:
            json.dump(encrypt_obj({'tenders': arc}, pw, salt), fh)
        log.info('Архив завершённых: %d (новых %d)', len(arc), arc_new)
    else:
        log.warning('Архив завершённых не расшифровался — прежний файл оставляю как есть, не перезаписываю; '
                    'не попали в архив закупок: %d', arc_new)
    return arc, arc_ok


def proto_commit_files(repo, pstore, tenders, arc, arc_ok, files=()):
    """Файлы protocols/ для коммита: новые этого прогона и оставшиеся неотправленными с прошлого (push не прошёл), на которые
    ссылаются данные или архив; файлы, на которые никто не ссылается, удаляются (в том же коммите) — только если архив
    прочитан (arc_ok)."""
    out = []
    try:
        refs = proto_refs(tenders, arc)
        left = git(repo, 'ls-files', '--others', '--modified', '--exclude-standard', '--', PROTO_DIR, check=False).splitlines()
        out += [f for f in dict.fromkeys((pstore.files if pstore else []) + left) if f in refs and f not in files]
        if not arc_ok:
            log.warning('Файлы протоколов: архив не расшифровался — чистку пропускаю')
            return out
        gone = proto_cleanup(repo, refs)
        out += [f for f in gone if f not in out and f not in files]
        if gone:
            log.info('Файлы протоколов: удалено ненужных %d', len(gone))
    except OSError as e:
        log.warning('Файлы протоколов не почищены (%s)', type(e).__name__)
    return out


def proto_refs(*lists):
    """Файлы protocols/, на которые ссылаются закупки (данные и архив)."""
    return {p['file'] for ts in lists for t in ts for p in ((t.get('result') or {}).get('protocols') or [])
            if isinstance(p, dict) and str(p.get('file') or '').startswith(PROTO_DIR + '/')}


def proto_cleanup(repo, refs):
    """Удалить файлы protocols/, на которые больше никто не ссылается. Возвращает их пути (для push — git rm)."""
    d = os.path.join(repo, PROTO_DIR)
    if not os.path.isdir(d):
        return []
    gone = []
    for fn in sorted(os.listdir(d)):
        rel = PROTO_DIR + '/' + fn
        if (fn.endswith('.enc.json') or fn.endswith('.tmp')) and rel not in refs:
            os.remove(os.path.join(d, fn))
            gone.append(rel)
    return gone


def probe(outdir=None):
    """Проверка доступности площадок с этого сервера; возвращает {файл: содержимое} для ветки diag."""
    files, lines = {}, []
    s = S.session()
    for name, url in S.PROBE.items():
        fn = 'probe/' + name.replace(' ', '_') + '.html'
        try:
            r = s.get(url, timeout=30)
            note = ''
            if S.anubis.is_challenge(r.text):
                ok, info = S.anubis.solve(s, r)
                note = '  проверка браузера ' + info
                if ok:
                    r = s.get(url, timeout=30)
                    if S.anubis.is_challenge(r.text):
                        note += ', но сайт снова показывает проверку'
            files[fn] = r.content
            lines.append(f'{name:14} HTTP {r.status_code}  {len(r.content):>8} байт{note}')
        except Exception as e:
            lines.append(f'{name:14} НЕДОСТУПНО: {type(e).__name__}: {str(e)[:400]}')
    text = '\n'.join(lines)
    print(text)
    files['probe/summary.txt'] = text.encode()
    if outdir:
        os.makedirs(os.path.join(outdir, 'probe'), exist_ok=True)
        for k, v in files.items():
            open(os.path.join(outdir, k), 'wb').write(v)
    return files


def install_template(tid, slug, replace=False):
    """Разовая команда пользователя: кладёт встроенный шаблон в templates.enc.json (другие шаблоны и правки не трогает).
    replace — заменить установленный шаблон с тем же id на встроенный, на том же месте в списке."""
    pw = os.environ.get('RADAR_PASSWORD')
    if not pw:
        sys.exit('Нет RADAR_PASSWORD (см. /etc/tender-radar.env)')
    repo = os.environ.get('RADAR_DIR', '/opt/tender-radar/repo')
    sync_repo(repo, slug, os.environ.get('GITHUB_TOKEN', ''))
    src = os.path.join(repo, 'bot', 'radar', 'builtin', tid + '.json')
    if not os.path.isfile(src):
        sys.exit('Нет встроенного шаблона ' + tid)
    new = json.load(open(src, encoding='utf-8'))
    path = os.path.join(repo, 'templates.enc.json')
    doc = decrypt_file(path, pw)
    pos = next((i for i, t in enumerate(doc['templates']) if t.get('id') == new['id']), None)
    if pos is None:
        doc['templates'].append(new)
    elif replace:
        doc['templates'][pos] = new
    else:
        print('Шаблон уже есть, ничего не меняю:', new['name'])
        return
    with open(path, 'w') as fh:
        # соль как у data.enc.json: сайт расшифровывает templates одним ключом с данными
        json.dump(encrypt_obj(doc, pw, file_salt(os.path.join(repo, 'data.enc.json')) or file_salt(path)), fh)
    done = 'добавлен' if pos is None else 'обновлён'
    push(repo, ['templates.enc.json'], f'{done.capitalize()} шаблон {new["name"]}')
    print(f'Шаблон {done}:', new['name'], '— обновите страницу сайта; закупки появятся после ближайшего прогона')


def reorganize_templates(spec_path, slug, dry=False):
    """Разовая команда пользователя (решение 01.01.2027). Описание — JSON-файл ВНЕ репозитория (списки заказчиков по шаблонам
    не публикуются открыто): off — id шаблонов-дублей выключить, exclude_add — дописать исключения, customers — поставить
    списки заказчиков шаблонам с этими названиями. Остальное не трогается; повтор ничего не меняет. В вывод — только числа.
    Останавливается без записи, если имя не найдено или изменение задело бы шаблоны-наследники (inheritFrom, custDropInn)."""
    from radar.matcher import norm_name, resolve
    pw = os.environ.get('RADAR_PASSWORD')
    if not pw:
        sys.exit('Нет RADAR_PASSWORD (см. /etc/tender-radar.env)')
    spec = json.load(open(spec_path, encoding='utf-8'))
    lk = paths.lock('run.lock')  # прогон пишет в ту же рабочую копию
    if lk is None:
        sys.exit('Идёт прогон робота — повторите через несколько минут')
    try:
        repo = os.environ.get('RADAR_DIR', '/opt/tender-radar/repo')
        sync_repo(repo, slug, os.environ.get('GITHUB_TOKEN', ''))
        path = os.path.join(repo, 'templates.enc.json')
        doc = decrypt_file(path, pw)
        tpls = doc['templates']
        resolved = resolve(tpls)
        by_name = {}
        for t in tpls:
            by_name.setdefault(norm_name(t.get('name')), []).append(t)
        lines, problems, changed = [], [], False

        def targets(name, what):
            got = by_name.get(norm_name(name)) or []
            if not got:
                problems.append(f'{what} «{name}»: шаблон не найден')
            return got

        off_ids = set(spec.get('off') or [])

        def heirs(tid, field):  # действующие наследники, которые берут поле у этого шаблона (выключенные и тестовые не в счёт)
            return [t['id'] for t in tpls if t.get('inheritFrom') == tid and field not in t
                    and t.get('on') is not False and t['id'] not in off_ids and t.get('group') != 'test']

        for tid in spec.get('off') or []:
            t = next((x for x in tpls if x.get('id') == tid), None)
            if t is None:
                problems.append(f'выключить {tid}: нет такого шаблона')
            elif heirs(tid, 'on'):
                problems.append(f'выключить {tid}: от него наследуют другие шаблоны ({len(heirs(tid, "on"))})')
            elif t.get('on') is not False:
                t['on'] = False
                changed = True
                lines.append(f'выключен {tid}')
            else:
                lines.append(f'{tid} уже выключен')
        for name, words in (spec.get('exclude_add') or {}).items():
            for t in targets(name, 'исключения'):
                if heirs(t['id'], 'exclude'):
                    problems.append(f'исключения «{name}»: от шаблона наследуют исключения другие шаблоны')
                    continue
                ex = list(resolved[t['id']].get('exclude') or [])  # с учётом inheritFrom: унаследованные не теряются
                low = {w.lower() for w in ex}
                add = [w for w in words if w.lower() not in low]
                if add:
                    t['exclude'] = ex + add
                    changed = True
                lines.append(f'исключения «{name}»: добавлено {len(add)}')
        for name, cus in (spec.get('customers') or {}).items():
            for t in targets(name, 'заказчики'):
                if heirs(t['id'], 'customers') or t.get('custDropInn'):
                    problems.append(f'заказчики «{name}»: у шаблона наследники или исключённые заказчики — меняйте на сайте')
                    continue
                cur = resolved[t['id']].get('customers') or []
                old = {c.get('inn') for c in cur if c.get('inn')}
                new = {c['inn'] for c in cus}
                no_inn = sum(1 for c in cur if not c.get('inn'))
                if old != new or no_inn or len(cur) != len(cus):
                    t['customers'] = [dict(c) for c in cus]
                    changed = True
                lines.append(f'заказчики «{name}»: было {len(cur)}, стало {len(cus)}, добавлено {len(new - old)}, '
                             f'убрано {len(old - new) + no_inn}')
        print('\n'.join(lines + problems))
        if problems:
            sys.exit('Остановлено, ничего не записано: исправьте описание или шаблоны')
        if not changed:
            print('Изменений нет')
            return
        if dry:
            print('Проверка (--dry-run): ничего не записано')
            return
        with open(path, 'w') as fh:
            # соль как у data.enc.json: сайт расшифровывает templates одним ключом с данными
            json.dump(encrypt_obj(doc, pw, file_salt(os.path.join(repo, 'data.enc.json')) or file_salt(path)), fh)
        push(repo, ['templates.enc.json'], 'Шаблоны перестроены по решению 01.01.2027')
        print('Шаблоны записаны — обновите страницу сайта во всех вкладках; распределение закупок — после ближайшего прогона')
    finally:
        lk.close()


def daily_xlsx():
    """Только читает данные (опубликованные на GitHub, запасной путь — рабочая копия), поэтому run.lock не берёт."""
    from radar import daily, kontur_sheet
    try:
        pw = os.environ['RADAR_PASSWORD']
        repo = os.environ.get('RADAR_DIR', '/opt/tender-radar/repo')

        def published(name):
            raw, _ = tgbot.gh_get(name)
            if raw is None:
                raise ValueError('нет файла')
            return decrypt_obj(json.loads(raw), pw)

        def load(name):
            try:
                return published(name)
            except Exception as e:
                log.warning('Выгрузка за сутки: %s с GitHub не получен (%s), читаю рабочую копию', name, type(e).__name__)
                return kontur_sheet.read_local(os.path.join(repo, name), pw)

        data = load('data.enc.json')
        templates = load('templates.enc.json')['templates']
        try:
            state = load('state.enc.json')
        except FileNotFoundError:
            state = {}  # пометок ещё не было
        except Exception as e:  # как в прогоне: без пометок лучше, чем без выгрузки
            log.warning('Выгрузка за сутки: пометки не прочитаны (%s)', type(e).__name__)
            state = {}
        daily.send(data, templates, state)
    except Exception as e:
        log.warning('Выгрузка за сутки не отправлена: %s', diag.redact(str(e))[:300])
        tgbot.send_summary('Выгрузка новых закупок за сутки не отправлена — ' + diag.redact(str(e))[:200])
        sys.exit(1)


def main():
    ap = argparse.ArgumentParser(description='Тендерный радар — обновление')
    ap.add_argument('--dry-run', action='store_true', help='не отправлять на GitHub, только собрать')
    ap.add_argument('--probe', action='store_true', help='проверить доступность площадок и выйти')
    ap.add_argument('--sources', default=os.environ.get('RADAR_SOURCES', ''), help='площадки через запятую')
    ap.add_argument('--no-sync', action='store_true', help='не обновлять рабочую копию репозитория')
    ap.add_argument('--tg-link', action='store_true', help='узнать chat_id Telegram (для установщика)')
    ap.add_argument('--tg-check', action='store_true', help='проверить токен Telegram-бота (для установщика)')
    ap.add_argument('--test-notify', action='store_true', help='отправить пробное сообщение')
    ap.add_argument('--vault-check', action='store_true', help='проверить, что робот открывает хранилище логинов (без вывода секретов)')
    ap.add_argument('--install-template', metavar='ID', help='добавить встроенный шаблон (например dilerstvo-klod) в templates.enc.json; существующий не перезаписывается без --replace')
    ap.add_argument('--replace', action='store_true', help='вместе с --install-template: заменить уже установленный шаблон встроенным (правки с сайта в нём пропадут)')
    ap.add_argument('--reorganize-templates', metavar='SPEC', help='разовая перестройка шаблонов по JSON-описанию вне репозитория (с --dry-run — только показать числа)')
    ap.add_argument('--tg-loop', action='store_true', help='служба Telegram-бота: команды из группы каждые 20 с')
    ap.add_argument('--sheet-export', action='store_true', help='выгрузить актуальные закупки для Google-таблицы и выйти')
    ap.add_argument('--kontur-sheet', action='store_true', help='закупки радара за 2 суток — в таблицу сверки с Контуром (служба tender-radar-kontur)')
    ap.add_argument('--daily-xlsx', action='store_true', help='новые за сутки закупки файлом Excel в служебную группу (служба tender-radar-daily)')
    ap.add_argument('--alert', metavar='TEXT', help='отправить тревогу в рабочую группу Telegram и выйти (для update.sh)')
    ap.add_argument('--if-requested', action='store_true', help='запустить прогон, только если на сайте нажали «Обновить»')
    a = ap.parse_args()
    if a.replace and not a.install_template:
        ap.error('--replace работает только вместе с --install-template')
    slug = os.environ.get('RADAR_REPO', 'baapetroek/tender-radar')
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    logging.getLogger('urllib3').setLevel(logging.ERROR)  # предупреждения urllib3 содержат адреса (журнал публикуется)
    base = None  # рабочие файлы Telegram-бота — в папке робота (radar.paths: RADAR_VAR)
    var = paths.var_dir()
    if a.if_requested:
        try:
            tgbot.CTX['to_tender'] = to_tender
            tgbot.CTX['eis_expand'] = eis_expand
            tgbot.process_inbox(base)  # запасной путь: обычно команды разбирает служба tender-radar-tg каждые 3 с
        except Exception as e:
            log.warning('Telegram: команды не обработаны: %s', diag.redact(str(e))[:300])
        try:
            from radar import serverkey
            serverkey.publish(slug)  # открытый ключ сервера — для передачи мастер-пароля с сайта
        except Exception as e:
            log.warning('Ключ сервера не выложен: %s', diag.redact(str(e))[:200])
        try:  # «Найти на площадках» с сайта — обычно отвечает служба Telegram-бота за секунды; здесь запасной путь
            archive.serve_site(slug, S, to_tender, conditional=False)
        except Exception as e:
            log.warning('Поиск по номеру: %s', diag.redact(str(e))[:300])
        if not requested(slug):
            return  # тихо выходим: журнал прошлого прогона не трогаем
    logfile = None
    for h in logging.getLogger().handlers:
        h.addFilter(diag.Redact())

    if a.install_template:
        return install_template(a.install_template, slug, a.replace)
    if a.reorganize_templates:
        return reorganize_templates(a.reorganize_templates, slug, a.dry_run)
    if a.vault_check:
        print(vault_check())
        return
    if a.tg_loop:
        tgbot.CTX['eis_expand'] = eis_expand  # «Итоги» с сайта раскрывают страницы ЕИС тем же кодом, что проверка протоколов
        S.FAST = True  # поиск по запросу — быстро, без долгих повторов
        tgbot.loop(base, extra=lambda: archive.serve_site(slug, S, to_tender), to_tender=to_tender)
        return
    if a.sheet_export:
        data, _ = tgbot.load_data(os.environ['RADAR_PASSWORD'])
        n = sheet.export(data)
        print(f'Выгружено для Google-таблицы: {n} актуальных закупок. Теперь в скрипте Google запустите sheetSync.' if n is not None
              else 'Не настроено: нужен TG_REPO (Telegram через GitHub) в /etc/tender-radar.env')
        return
    if a.kontur_sheet:
        from radar import kontur_sheet
        pw = os.environ['RADAR_PASSWORD']
        try:
            try:  # опубликованная версия с GitHub; запасной путь — рабочая копия (с повтором, если её как раз пишут)
                data, _ = tgbot.load_data(pw)
                if not data.get('tenders'):
                    raise ValueError('пусто')
            except Exception as e:
                log.warning('Сверка с Контуром: data.enc.json с GitHub не получен (%s), читаю рабочую копию', type(e).__name__)
                data = kontur_sheet.read_local(os.path.join(os.environ.get('RADAR_DIR', '/opt/tender-radar/repo'), 'data.enc.json'), pw)
            kontur_sheet.export(data)
        except Exception as e:
            log.warning('Сверка с Контуром не выполнена: %s', diag.redact(str(e))[:300])
            tgbot.send_summary('Сверка с Контуром: закупки радара для таблицы не выложены — ' + diag.redact(str(e))[:200])
            sys.exit(1)
        return
    if a.daily_xlsx:
        return daily_xlsx()
    if a.tg_check:
        notify.tg_check()
        return
    if a.tg_link:
        notify.tg_link()
        return
    if a.alert:
        print('Отправлено' if tgbot.say(a.alert) else 'Не отправлено')
        return
    if a.test_notify:
        ok = notify.send({'title': 'Проверка связи: Тендерный радар', 'number': '', 'platform': ''}, {'stage': 'робот настроен, итоговые протоколы будут приходить сюда'}, S.session())
        print(('Поставлено в очередь: скрипт Google отправит в Telegram в течение 1–2 минут' if os.environ.get('TG_REPO') else 'Отправлено') if ok else 'Не отправлено: проверьте TELEGRAM_* / SMTP_* в /etc/tender-radar.env')
        return
    if a.probe:
        files = probe(var)
        try:
            if diag.upload(files, slug, 'Проверка площадок'):
                print('Образцы страниц отправлены в ветку diag на GitHub')
        except Exception as e:
            print('Не удалось отправить образцы:', diag.redact(str(e)))
        return
    if os.path.isdir(var):
        lock = paths.lock('run.lock')  # держим до конца прогона
        if lock is None:
            log.info('Прогон уже идёт — этот запуск пропускаю')
            return
    # журнал открываем только после захвата блокировки: пропущенный запуск не должен затирать журнал идущего прогона
    logfile = os.path.join(var, 'last-run.log')
    try:
        fh = logging.FileHandler(logfile, mode='w', encoding='utf-8')
        fh.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        fh.addFilter(diag.Redact())
        logging.getLogger().addHandler(fh)
    except OSError:
        logfile = None
    if a.if_requested:
        log.info('Запуск по кнопке «Обновить» на сайте')
    try:
        run(a, slug, logfile)
    except BaseException as e:
        if not isinstance(e, KeyboardInterrupt) and not a.dry_run:
            tgbot.say('Робот: прогон завершился с ошибкой — ' + diag.redact(str(e) or type(e).__name__)[:300] +
                      '\nДанные на сайте остались от прошлого прогона.')
        raise
    finally:
        if logfile and not a.dry_run and os.environ.get('GITHUB_TOKEN'):
            try:
                files = probe(os.path.dirname(logfile)) if os.environ.get('RADAR_PROBE', '1') == '1' else {}
                files['last-run.log'] = diag.redact(open(logfile, encoding='utf-8').read()).encode()
                diag.upload(files, slug)
            except Exception as e:
                log.warning('Диагностика не отправлена: %s', diag.redact(str(e)))
                print('Диагностика не отправлена в ветку diag:', diag.redact(str(e))[:500], file=sys.stderr)


def run(a, slug, logfile=None):
    global RUN_T0
    RUN_T0 = time.time()

    pw = os.environ.get('RADAR_PASSWORD')
    if not pw:
        sys.exit('Нет RADAR_PASSWORD (см. /etc/tender-radar.env)')
    repo = os.environ.get('RADAR_DIR', '/opt/tender-radar/repo')
    if not a.no_sync:
        sync_repo(repo, slug, os.environ.get('GITHUB_TOKEN', ''))

    templates = decrypt_file(os.path.join(repo, 'templates.enc.json'), pw)['templates']
    try:
        old = decrypt_file(os.path.join(repo, 'data.enc.json'), pw)
    except FileNotFoundError:
        old = {'tenders': [], 'meta': {}}
    old_by_id = {t['id']: t for t in old.get('tenders', [])}
    # пометки пользователя (сайт сохраняет их в state.enc.json)
    tracked, marked, items, st_labels = set(), set(), {}, []
    try:
        st = decrypt_file(os.path.join(repo, 'state.enc.json'), pw)
        trk_labels = {l['id'] for l in st.get('labels', []) if l.get('track')}
        items = st.get('items') or {}
        st_labels = st.get('labels') or []
        tracked = {i for i, v in items.items() if v.get('status') in trk_labels}
        marked = {i for i, v in (st.get('items') or {}).items() if (v.get('status') or 'new') != 'new' or v.get('note')}
        log.info('Пометки: отслеживается %d закупок', len(tracked))
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning('Не удалось прочитать пометки: %s', e)
    matcher = Matcher(templates)
    ktpl = next((t for t in templates if t.get('engine') == 'klod' and t.get('on') is not False), None)
    sim = None
    try:  # образцы для поиска похожих: папка examples/ в репозитории и на сервере
        bdir = paths.base()
        sim = Similar([os.path.join(repo, 'examples'), os.path.join(bdir, 'examples')], (ktpl or {}).get('similarMin', 0.30), klod_mod.extract)
    except Exception as e:
        log.warning('Образцы не загружены: %s', e)
    klod = Klod(ktpl, None, S.session(), similar=sim) if ktpl else None
    if klod:
        klod.set_priority(matcher)
    # обучение на пометках и профиль заказчика (по пометкам пользователя и прежним закупкам)
    lab_for_learn = st_labels or tgbot.DEF_LABELS
    pos_t, neg_t = smart.training(items, old_by_id, lab_for_learn)
    learner = smart.Learner(pos_t, neg_t)
    profile = smart.Profile(items, old_by_id, lab_for_learn)
    log.info('Обучение на пометках: нужных %d, ненужных %d (%s)', len(pos_t), len(neg_t), 'включено' if learner.ready else f'нужно минимум {learner.MIN} каждого вида')
    try:
        vc = vault_check()
        log.info('Логины площадок: %s', vc[3:] if vc.startswith('OK:') else 'нет доступа (' + vc[4:] + ')')
    except Exception as e:
        log.info('Логины площадок: проверка не удалась (%s)', type(e).__name__)
    kw, cu, inn = derive_queries(templates)
    log.info('Шаблонов: %d, запросов: ключевые слова %d, заказчики %d, ИНН %d', len(templates), len(kw), len(cu), len(inn))

    want = [x.strip() for x in a.sources.split(',') if x.strip()] or list(S.SOURCES)
    # площадки, пропущенные в прошлый раз из-за лимита времени, опрашиваем первыми
    prev_skip = [x for x in ((old.get('meta') or {}).get('skipped') or []) if x in want]
    want = poll_order(want, prev_skip)
    stamp = now()
    fresh, ok, failed, stats, errors = {}, [], [], {}, {}
    skipped, partial = [], []
    foreign = stale = 0
    # Площадки опрашиваются параллельно (PARALLEL_SOURCES потоков); сопоставление с шаблонами и Клод — после, в этом
    # потоке и в прежнем порядке want, поэтому порядок и формат итоговых данных прежние.
    # Служба убивает прогон через 50 мин — без сохранения. Опрос ограничен POLL_BUDGET: площадку, которая не началась
    # или не закончилась к сроку, пропускаем (в следующий раз она первая); начатая останавливается по мягкому лимиту
    # площадки (собранное берём, прежние закупки сохраняем) или по лимиту опроса (собранное берём, площадка — в skipped).
    disabled = {x: S.DISABLED[x] for x in want if x in S.DISABLED}
    want = [x for x in want if x not in S.DISABLED]
    for name, why_off in disabled.items():
        log.info('%s: %s — площадка не опрашивается', name, why_off)
    for name in want:
        if name not in S.SOURCES:
            log.warning('Неизвестная площадка %s', name)
    check_deadlines()
    soft = soft_limits([x for x in want if x in S.SOURCES])
    longer = {k: v for k, v in soft.items() if v != PLATFORM_SOFT_LIMIT}
    if longer:
        log.info('Мягкий лимит площадки: %d мин, свои: %s', PLATFORM_SOFT_LIMIT // 60, ', '.join(f'{k} {v // 60} мин' for k, v in longer.items()))
    got = S.collect([x for x in want if x in S.SOURCES], kw, cu, inn, run_end=RUN_T0 + min(POLL_BUDGET, RUN_BUDGET),
                    soft=soft, workers=PARALLEL_SOURCES)
    if klod:
        klod.deadline = RUN_T0 + DEEP_DEADLINE

        def klod_entries():  # те же отборы, что в основном проходе ниже
            for name in want:
                g = got.get(name)
                if not g or g[0] != 'ok':
                    continue
                for it in g[1]:
                    if not it.get('n') or not S.is_open(it.get('d')):
                        continue
                    if (not it.get('d') and stale_no_deadline(it.get('pub'))) or foreign_reason(it):
                        continue
                    yield name + ':' + str(it.get('n')), it
        try:  # глубокая проверка по очереди приоритета; при сбое — прежний порядок (проверка в основном проходе)
            klod.prefetch(klod_entries())
        except Exception as e:
            log.warning('Клод: очередь глубокой проверки не сработала (%s) — проверяю в порядке опроса', type(e).__name__)
    part_why = {}
    _gl = [(nm, g[1]) for nm, g in got.items() if g and g[0] not in ('skip', 'err') and isinstance(g[1], list)]
    links = etp_links(_gl)
    pq_links = prequal_links(_gl)
    fr_links = frame_links(_gl)
    for name in want:
        if name not in got:
            continue
        g = got[name]
        if g[0] == 'skip':
            if name not in skipped:
                skipped.append(name)
            continue
        if g[0] == 'err':
            e = g[1]
            log.error('%s: ошибка %s', name, e)
            errors[name] = str(e)
            log.info(g[2])
            failed.append(name)
            continue
        raw, why_part, secs, cut = g[1], g[2], g[3], g[4]
        if cut:
            skipped.append(name)
            log.warning('%s: остановлена по лимиту опроса — собранное берём, прежние закупки сохраняются, в следующий раз пойдёт первой', name)
        elif why_part:
            partial.append(name)
            part_why[name] = why_part
            log.warning('%s: собрано не всё (%s) — прежние закупки площадки сохраняются', name, why_part)
        t0 = time.time() - secs
        n = 0
        for it in raw:
            if not it.get('n') or not S.is_open(it.get('d')):
                continue
            if not it.get('d') and stale_no_deadline(it.get('pub')):
                stale += 1
                continue  # срок подачи не указан, а объявлена давно (у ТЭК-Торг бывают закупки 2013–2025 годов)
            if foreign_reason(it):
                foreign += 1
                continue
            sc = matcher.match_scored(match_record(name, it, links, pq_links, fr_links, old_by_id))
            why = ''
            if klod:
                okk, why, ks = klod.match(name + ':' + str(it.get('n')), it)
                if okk:
                    sc[ktpl['id']] = ks
                else:
                    why = ''
            if not sc:
                continue
            tids = list(sc)
            title_ = it.get('t') or ''
            adj, notes = 0, [why] if why else []
            p_ = learner.p(title_)
            if p_ is not None:
                if p_ >= 0.85:
                    adj += 1
                    notes.append(f'похоже на ваши нужные ({int(p_ * 100)}%)')
                elif p_ <= 0.15:
                    adj -= 1
                    notes.append(f'похоже на «Не подходит» ({int((1 - p_) * 100)}%)')
            pa, pn = profile.adjust({'title': title_, 'customer': it.get('c'), 'inn': it.get('inn')})
            if pa:
                adj += pa
                notes.append(pn)
            it = {**it, 'why': ' · '.join(x for x in notes if x), 'kind': smart.kind(title_), 'prequal': smart.prequal(title_, ((it.get('m') or '') + ' ' + (it.get('form') or '')).strip()), 'frame': smart.frame(title_, ((it.get('m') or '') + ' ' + (it.get('form') or '')).strip()), 'ml': int(p_ * 100) if p_ is not None else None,
                  'score': max(1, min(9, max(sc.values()) + (1 if len(sc) > 1 else 0) + adj))}
            t = to_tender(name, it, tids, stamp)
            prev = old_by_id.get(t['id']) or fresh.get(t['id'])
            if prev:
                t['foundAt'] = prev.get('foundAt') or stamp
                if not t.get('published') and prev.get('published'):
                    t['published'] = prev['published']
                for k in ('result', 'remind'):
                    if prev.get(k):
                        t[k] = prev[k]
                t['templateIds'] = sorted(set(t['templateIds']) | set(fresh.get(t['id'], {}).get('templateIds', [])))
            fresh[t['id']] = t
            n += 1
        if not cut:
            ok.append(name)
        stats[name] = n
        log.info('%s: получено %d, подходит %d (%.0f с)', name, len(raw), n, time.time() - t0)

    if skipped:
        log.warning('Лимит опроса площадок (%d мин): пропущены %s — их прежние закупки сохранены, в следующий раз пойдут первыми',
                    min(POLL_BUDGET, RUN_BUDGET) // 60, ', '.join(skipped))
    if klod:
        klod.save()
        log.info('Дилерство_Клод: %s', ', '.join(f'{k}={v}' for k, v in klod.stats.items()))
    try:  # копии словарей: зависший поток площадки может ещё писать в них
        for name, keys in dict(S.SAMPLE_KEYS).items():
            log.info('Поля %s: %s', name, ', '.join(keys)[:1500])
        tts = dict(S.TT_SECTIONS)
        if tts:
            log.info('Разделы ТЭК-Торг: %s', '; '.join(f'{k} {v[0]}' + (f' (etp: {v[1]})' if v[1] else '') for k, v in tts.items())[:1500])
    except Exception as e:
        log.warning('Журнал полей площадок не записан: %s', e)
    # Площадки, которые сейчас не ответили, — сохраняем их прошлые закупки; отслеживаемые храним всегда
    kept, fr, off_dropped = carry_over(old.get('tenders', []), fresh, ok, partial, tracked, marked)
    foreign += fr
    if off_dropped:
        log.info('Отключённые площадки (%s): прежних закупок без пометок убрано %d', ', '.join(S.DISABLED), off_dropped)
    # дубли — после возврата прежних закупок, иначе у неполной площадки они вернулись бы через kept
    dedupe(fresh, tracked, marked)
    n_etp = relink_eis(fresh, links, old_by_id, pq_links, fr_links)
    log.info('Ссылки на площадку вместо ЕИС: %d', n_etp)
    for t in fresh.values():
        if t['id'] in tracked:
            t['pinned'] = True
        else:
            t.pop('pinned', None)

    # Протоколы отслеживаемых закупок («Отследить», «Участвуем»): присылаем каждый новый протокол и сохраняем файлы для сайта
    sent = checked = 0
    pstore = proto_store(repo, pw, a.dry_run)
    pstats, res_err, skipped = {}, {}, {}
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    s_res = S.session()
    for t in sorted((fresh[i] for i in tracked if i in fresh), key=lambda t: t.get('deadline') or ''):
        if checked >= MAX_RESULT_CHECKS:
            break
        if late(POST_DEADLINE):
            log.warning('Итоги: крайний срок прогона (%d мин) — остальные проверю в следующий раз', POST_DEADLINE // 60)
            break
        r = t.get('result') or {}
        plan = result_plan(t, r, now_utc, bool(a.sources))
        if plan in ('open', 'off', 'old', 'recent'):
            skipped[plan] = skipped.get(plan, 0) + 1
            continue
        checked += 1
        try:
            if plan == 'files':  # закупка давно закрыта, но у протоколов нет файла: страницу площадки не запрашиваем, докачиваем по прежним ссылкам
                nr = {'stage': r.get('stage', ''), 'protocols': r.get('protocols', [])}
            else:
                nr = S.result_for(s_res, t, deadline=RUN_T0 + POST_DEADLINE, tries=2)
        except Exception as e:  # без номера закупки и текста ошибки (там адрес): журнал публикуется открыто
            res_err[type(e).__name__] = res_err.get(type(e).__name__, 0) + 1
            nr = {'stage': r.get('stage', ''), 'protocols': r.get('protocols', [])}
        if apply_result(t, r, nr, s_res, pstore, stamp, deadline=RUN_T0 + POST_DEADLINE, stats=pstats, fetch=not a.dry_run):
            sent += 1
        time.sleep(1)
    if tracked:
        log.info('Итоги: проверено %d, отправлено протоколов %d, файлов для сайта сохранено %d (%.1f МБ)', checked, sent,
                 pstore.n if pstore else 0, (pstore.bytes if pstore else 0) / 1048576)
    if EIS_STATS['pages'] or EIS_STATS['files']:
        log.info('Протоколы ЕИС: страниц разобрано %d, файлов найдено %d', EIS_STATS['pages'], EIS_STATS['files'])
    if tracked and skipped:  # почему отслеживаемые закупки не проверялись: подача идёт / площадка отключена / давно закрыта / проверена недавно
        log.info('Итоги: не проверялись — %s', proto_stats_text(skipped))
    if res_err:
        log.warning('Итоги: ошибка проверки у %d закупок (%s)', sum(res_err.values()), proto_stats_text(res_err))
    if pstats:
        log.info('Файлы протоколов: не сохранено — %s', proto_stats_text(pstats))

    tenders = sorted(fresh.values(), key=lambda t: t.get('deadline') or '9999')
    notified = (old.get('meta') or {}).get('notified') or {}
    if not a.dry_run:
        try:
            tgbot.remind(tenders, items, stamp)
            notified = tgbot.report_failures(failed, errors, (old.get('meta') or {}).get('failed'),
                                             partial=part_why, old_partial=(old.get('meta') or {}).get('partial'), notified=notified)
        except Exception as e:
            log.warning('Telegram: %s', e)
    located = addressed = 0
    gc = Geocoder()
    for t in tenders:  # регион и город для карты на сайте; если в названии есть адрес — точка по адресу
        g = locate(t)
        addr = extract_addr(t.get('title'))
        if addr and not gc.down and late(POST_DEADLINE):
            gc.down = True  # после крайнего срока — только кэш геокодера, новых запросов нет
            log.warning('Геокодер: крайний срок прогона (%d мин) — новые адреса не ищу, беру только из кэша', POST_DEADLINE // 60)
        if addr:
            p = gc.lookup(addr, g['region'] if g else '')
            if p:
                if not g:
                    g = locate({'title': p['label']})
                if g:
                    g = {**g, 'lat': p['lat'], 'lon': p['lon'], 'addr': addr, 'by': 'address' if p.get('precise') else 'address~'}
                    addressed += 1
        if g:
            t['geo'] = g
            located += 1
        else:
            t.pop('geo', None)
    gc.save()
    borrowed = geo_by_number(tenders)  # та же закупка на другой площадке (номер ЕИС) — регион оттуда
    located += borrowed
    from collections import Counter
    by = Counter((t.get('geo') or {}).get('by') for t in tenders if t.get('geo'))
    nogeo = Counter(t.get('platform') or '?' for t in tenders if not t.get('geo'))
    log.info('Регион определён у %d из %d закупок; по адресу из названия — %d, по КПП — %d, по ИНН — %d, по номеру ЕИС с другой '
             'площадки — %d (геокодер: новых запросов %d, из кэша %d)%s', located, len(tenders), addressed, by['kpp'], by['inn'],
             borrowed, gc.new, gc.hits,
             ('; без региона: ' + ', '.join(f'{k} {v}' for k, v in nogeo.most_common())) if nogeo else '')
    new_count = sum(1 for t in tenders if t['id'] not in old_by_id)
    data = {'templates': templates, 'tenders': tenders,
            'meta': {'lastRun': stamp, 'source': ', '.join(ok), 'failed': failed, 'skipped': skipped, 'partial': partial, 'stats': stats,
                     **({'disabled': disabled} if disabled else {}),
                     'notified': notified, 'robot': 'vps'}}
    if not tenders and not ok:
        sys.exit('Ни одна площадка не ответила — данные не трогаю')
    out = os.path.join(repo, 'data.enc.json')
    json.dump(encrypt_obj(data, pw, file_salt(out)), open(out, 'w'))
    # архив завершённых закупок — для поиска по номеру и словам на сайте
    arc, arc_ok = write_archive(repo, pw, archive_input(old.get('tenders', []), fresh), tenders, stamp, file_salt(out))
    log.info('Предварительный отбор: %d, по отбору: %d', sum(1 for t in tenders if t.get('prequal') == 'pq'), sum(1 for t in tenders if t.get('prequal') == 'by'))
    log.info('Итого %d закупок (новых %d, сохранено со старых площадок %d, убрано с отключённых %d, отброшено не из России %d, старых без срока подачи %d). Не ответили: %s',
             len(tenders), new_count, kept, off_dropped, foreign, stale, ', '.join(failed) or '—')
    if a.dry_run:
        log.info('dry-run: на GitHub не отправляю')
        return
    files = ['data.enc.json'] + (['archive.enc.json'] if arc_ok else []) + [REQ]
    files += proto_commit_files(repo, pstore, tenders, arc, arc_ok, files)
    if os.path.exists(os.path.join(repo, REQ)):
        os.remove(os.path.join(repo, REQ))  # запрос с сайта выполнен
    # журнал прогона — в папку diag/ основной ветки (запасной путь, если ветка diag не создаётся)
    try:
        os.makedirs(os.path.join(repo, 'diag'), exist_ok=True)
        if logfile and os.path.exists(logfile):
            open(os.path.join(repo, 'diag', 'last-run.log'), 'w', encoding='utf-8').write(diag.redact(open(logfile, encoding='utf-8').read()))
            files.append('diag/last-run.log')
        ps = os.path.join(os.path.dirname(logfile or ''), 'probe', 'summary.txt')
        if logfile and os.path.exists(ps):
            open(os.path.join(repo, 'diag', 'probe-summary.txt'), 'w', encoding='utf-8').write(diag.redact(open(ps, encoding='utf-8').read()))
            files.append('diag/probe-summary.txt')
    except OSError as e:
        log.warning('Журнал в diag/ не записан: %s', e)
    push(repo, files, f'Обновление: {len(tenders)} закупок, новых {new_count}')
    try:  # сводка прогона в служебную группу (только после успешной публикации)
        end = datetime.datetime.now(S.MSK)
        tgbot.send_summary(tgbot.run_summary(
            datetime.datetime.fromtimestamp(RUN_T0, S.MSK), end, a.if_requested, len(tenders), new_count, stats, failed, errors,
            part_why, skipped, disabled, klod.stats if klod else None, located, sent))
    except Exception as e:
        log.warning('Сводка прогона не отправлена: %s', diag.redact(str(e))[:200])
    try:
        migrate_iter(pw)  # файлы, которые пишет сайт, — на более стойкое шифрование
    except Exception as e:
        log.warning('Перешифровка не удалась: %s', diag.redact(str(e))[:300])
    try:
        sheet.export(data)  # список для Google-таблицы (вкладка Claude_Шаблоны)
    except Exception as e:
        log.warning('Выгрузка для Google-таблицы не удалась: %s', diag.redact(str(e))[:300])


if __name__ == '__main__':
    main()
