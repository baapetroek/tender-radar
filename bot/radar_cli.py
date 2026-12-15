#!/usr/bin/env python3
"""Вспомогательные команды для обновления радара вручную или из запланированной задачи.

  RADAR_PASSWORD=... radar_cli.py decrypt data.enc.json data.json
  RADAR_PASSWORD=... radar_cli.py encrypt data.json data.enc.json        # соль берётся из существующего data.enc.json
  radar_cli.py carry old.json new.json                                    # переносит итоги и закреплённые закупки
"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from radar.crypto import decrypt_file, encrypt_obj, file_salt


def main():
    if len(sys.argv) != 4 or sys.argv[1] not in ('decrypt', 'encrypt', 'carry'):
        sys.exit(__doc__)
    cmd, a, b = sys.argv[1:]
    if cmd == 'decrypt':
        json.dump(decrypt_file(a, os.environ['RADAR_PASSWORD']), open(b, 'w'), ensure_ascii=False)
    elif cmd == 'encrypt':
        json.dump(encrypt_obj(json.load(open(a)), os.environ['RADAR_PASSWORD'], file_salt(b)), open(b, 'w'))
    else:
        old, new = json.load(open(a)), json.load(open(b))
        ob = {t['id']: t for t in old.get('tenders', [])}
        ids = set()
        for t in new.get('tenders', []):
            ids.add(t['id'])
            p = ob.get(t['id'])
            if p:
                for k in ('result', 'pinned'):
                    if p.get(k):
                        t[k] = p[k]
        new['tenders'] += [t for t in old.get('tenders', []) if t.get('pinned') and t['id'] not in ids]
        json.dump(new, open(b, 'w'), ensure_ascii=False)
    print('ok')


if __name__ == '__main__':
    main()
