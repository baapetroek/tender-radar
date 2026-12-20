"""Ключ сервера для передачи мастер-пароля логинов с сайта без захода на сервер.

Сервер хранит закрытый RSA-ключ только у себя (RADAR_VAR/server-key.pem, права 600; по умолчанию RADAR_BASE/var) и выкладывает открытый
в репозиторий (server-pub.json). Сайт шифрует мастер-пароль этим ключом (RSA-OAEP-SHA256) и кладёт
vault-access.json — расшифровать его может только сервер.
"""
import base64, datetime, hashlib, json, logging, os
import requests
from . import paths
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

log = logging.getLogger('radar')


def _paths():
    return paths.path('server-key.pem'), paths.path('server-pub.published')


def private_key():
    path, _ = _paths()
    # ключ, созданный до переноса в var, — тот же ключ (иначе vault-access.json не расшифруется): читаем его, новый не создаём
    cur = paths.read_path('server-key.pem')
    if os.path.exists(cur):
        return serialization.load_pem_private_key(open(cur, 'rb').read(), password=None)
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    log.info('Создан ключ сервера для передачи мастер-пароля')
    return key


def public_info():
    spki = private_key().public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return {'alg': 'RSA-OAEP-256', 'spki': base64.b64encode(spki).decode(), 'fp': hashlib.sha256(spki).hexdigest()}


def _api(slug, path):
    return f'https://api.github.com/repos/{slug}/contents/{path}'


def _hdr(raw=False):
    return {'Authorization': 'Bearer ' + os.environ.get('GITHUB_TOKEN', ''),
            'Accept': 'application/vnd.github.raw+json' if raw else 'application/vnd.github+json'}


def publish(slug):
    """Выложить открытый ключ в server-pub.json (если ещё не выложен или изменился)."""
    info = public_info()
    _, mark = _paths()
    rmark = paths.read_path('server-pub.published')
    if os.path.exists(rmark) and open(rmark).read().strip() == info['fp']:
        return
    r = requests.get(_api(slug, 'server-pub.json'), headers=_hdr(), params={'ref': 'main'}, timeout=30)
    sha = None
    if r.status_code == 200:
        sha = r.json()['sha']
        cur = json.loads(base64.b64decode(r.json()['content']))
        if cur.get('fp') == info['fp']:
            open(mark, 'w').write(info['fp'])
            return
    body = dict(info, created=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'))
    req = {'message': 'Открытый ключ сервера (для передачи мастер-пароля с сайта)',
           'content': base64.b64encode(json.dumps(body).encode()).decode(), 'branch': 'main'}
    if sha:
        req['sha'] = sha
    r = requests.put(_api(slug, 'server-pub.json'), headers=_hdr(), json=req, timeout=30)
    if r.status_code < 300:
        open(mark, 'w').write(info['fp'])
        log.info('Открытый ключ сервера выложен, отпечаток %s', info['fp'][:16])


def vault_password(slug, repo_dir=None):
    """Мастер-пароль из vault-access.json (зашифрован сайтом ключом сервера) или None."""
    E = None
    try:
        r = requests.get(_api(slug, 'vault-access.json'), headers=_hdr(raw=True), params={'ref': 'main'}, timeout=30)
        if r.status_code == 200:
            E = r.json()
    except (requests.RequestException, ValueError):
        pass
    if E is None and repo_dir and os.path.exists(os.path.join(repo_dir, 'vault-access.json')):
        E = json.load(open(os.path.join(repo_dir, 'vault-access.json')))
    if not E:
        return None
    key = private_key()
    if E.get('fp') != public_info()['fp']:
        raise ValueError('vault-access.json зашифрован другим ключом сервера — передайте доступ с сайта заново')
    pt = key.decrypt(base64.b64decode(E['ct']), padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    return pt.decode()
