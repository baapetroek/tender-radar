"""Диагностика: журнал запуска и образцы страниц площадок выкладываются в ветку diag репозитория,
чтобы разработчик мог посмотреть их без доступа к серверу. Секреты из журнала вырезаются."""
import base64, logging, os, re
import requests

SECRETS = ('GITHUB_TOKEN', 'RADAR_PASSWORD', 'TELEGRAM_BOT_TOKEN', 'SMTP_PASS', 'VAULT_PASSWORD')


def _secret_values():
    v = [os.environ.get(k) for k in SECRETS]
    v += [os.environ[k] for k in os.environ if k.startswith('LOGIN_') and k.endswith('_PASS')]
    return [x for x in v if x and len(x) >= 6]


def redact(text):
    for v in _secret_values():
        text = text.replace(v, '***')
    return re.sub(r'x-access-token:[^@\s]+@', 'x-access-token:***@', text)


class Redact(logging.Filter):
    def filter(self, record):
        # сначала подставляем аргументы (иначе %d ломается на строках), потом скрываем секреты
        record.msg = redact(record.getMessage())
        record.args = None
        return True


def upload(files, slug, message='Диагностика робота'):
    """files: {путь: bytes}. Одним коммитом заменяет содержимое ветки diag."""
    tok = os.environ.get('GITHUB_TOKEN')
    if not tok or not files:
        return False
    api = f'https://api.github.com/repos/{slug}'
    h = {'Authorization': 'Bearer ' + tok, 'Accept': 'application/vnd.github+json'}
    s = requests.Session()
    s.headers.update(h)
    tree = []
    for path, data in files.items():
        data = data[:950_000]
        b = s.post(api + '/git/blobs', json={'content': base64.b64encode(data).decode(), 'encoding': 'base64'}, timeout=60)
        b.raise_for_status()
        tree.append({'path': path, 'mode': '100644', 'type': 'blob', 'sha': b.json()['sha']})
    t = s.post(api + '/git/trees', json={'tree': tree}, timeout=60)
    t.raise_for_status()
    c = s.post(api + '/git/commits', json={'message': message, 'tree': t.json()['sha'], 'parents': []}, timeout=60)
    c.raise_for_status()
    sha = c.json()['sha']
    r = s.patch(api + '/git/refs/heads/diag', json={'sha': sha, 'force': True}, timeout=30)
    if r.status_code == 422 or r.status_code == 404:
        r = s.post(api + '/git/refs', json={'ref': 'refs/heads/diag', 'sha': sha}, timeout=30)
    r.raise_for_status()
    return True
