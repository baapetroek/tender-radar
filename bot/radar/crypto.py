"""Шифрование файлов радара: AES-256-GCM, ключ PBKDF2-SHA256 (совместимо со страницей сайта)."""
import base64, functools, json, os
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

ITER = 600000  # PBKDF2-SHA256: рекомендация OWASP 2023+ (было 250000; старые файлы читаются по своему iter)


@functools.lru_cache(maxsize=8)  # PBKDF2 600000 — ~0,5 с; файлы протоколов шифруются тем же ключом, что и данные
def _key(pw, salt, it):
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=it).derive(pw.encode())


def decrypt_obj(E, pw):
    b = base64.b64decode
    return json.loads(AESGCM(_key(pw, b(E['salt']), E['iter'])).decrypt(b(E['iv']), b(E['ct']), None))


def decrypt_file(path, pw):
    return decrypt_obj(json.load(open(path)), pw)


def file_salt(path):
    """Соль существующего зашифрованного файла: её надо сохранять, иначе сайт попросит пароль заново."""
    try:
        return base64.b64decode(json.load(open(path))['salt'])
    except Exception:
        return None


def encrypt_obj(obj, pw, salt=None):
    salt, iv = salt or os.urandom(16), os.urandom(12)
    ct = AESGCM(_key(pw, salt, ITER)).encrypt(iv, json.dumps(obj, ensure_ascii=False).encode(), None)
    b = lambda x: base64.b64encode(x).decode()
    return {'v': 1, 'kdf': 'PBKDF2-SHA256', 'iter': ITER, 'salt': b(salt), 'iv': b(iv), 'ct': b(ct)}
