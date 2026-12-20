"""Где робот хранит свои рабочие файлы (одна точка для всех модулей).

RADAR_BASE (/opt/tender-radar) принадлежит root: там код, окружение Python и служебные файлы автообновления,
которые использует root. Робот (пользователь radar) пишет только в RADAR_VAR (по умолчанию RADAR_BASE/var,
владелец radar, права 700) и в рабочую копию репозитория RADAR_DIR.

До переноса (apply.sh переносит файлы один раз) файл может лежать по-старому — прямо в RADAR_BASE.
Поэтому читаем с запасом: read_path() вернёт старый путь, если нового файла ещё нет; пишем всегда в новое место.
"""
import fcntl, os

DEFAULT_BASE = '/opt/tender-radar'


def base():
    return os.environ.get('RADAR_BASE') or DEFAULT_BASE


def var_dir():
    d = os.environ.get('RADAR_VAR') or os.path.join(base(), 'var')
    if not os.path.isdir(d) and os.path.isdir(os.path.dirname(os.path.abspath(d))):
        try:  # на сервере папку создаёт apply.sh; здесь — для разработки и тестов
            os.mkdir(d, 0o700)
        except OSError:
            pass
    return d


def path(name):
    """Куда писать рабочий файл name."""
    return os.path.join(var_dir(), name)


def legacy(name):
    """Прежнее место файла (до переноса в var)."""
    return os.path.join(base(), name)


def read_path(name):
    """Откуда читать: новое место, а если там файла ещё нет, но есть старый — старый (запасное чтение)."""
    new, old = path(name), legacy(name)
    if os.path.exists(new) or os.path.abspath(new) == os.path.abspath(old) or not os.path.exists(old):
        return new
    return old


def lock(name):
    """Неблокирующая блокировка var/name. В переходный период (прогон прежней версии кода держит старый файл
    RADAR_BASE/name) учитываем и его. Возвращает объект блокировки (держать, пока нужно; close() — снять)
    или None, если занято. OSError — если файл блокировки не открыть."""
    files = []
    try:
        files.append(open(path(name), 'w'))
        old = legacy(name)
        if os.path.abspath(old) != os.path.abspath(path(name)) and os.path.isfile(old) and not os.path.islink(old):
            try:
                files.append(open(old, 'r'))  # без создания: новый код старый файл не заводит
            except OSError:
                pass
        for f in files:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        for f in files:
            f.close()
        return None
    except OSError:
        for f in files:
            f.close()
        raise
    return _Lock(files)


class _Lock:
    def __init__(self, files):
        self.files = files

    def close(self):
        for f in self.files:
            f.close()
        self.files = []
