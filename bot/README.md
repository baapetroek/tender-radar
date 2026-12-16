# Робот «Тендерный радар»

Программа для сервера в России. В 09:01, 11:01, 13:01, 15:01 и 17:01 по МСК (с 18:00 до 09:00 не работает) обходит площадки (ЕИС, ТЭК-Торг, РАД, B2B-Center, Bidzaar, Tender.Pro, Фабрикант),
отбирает закупки по шаблонам из `templates.enc.json`, шифрует результат паролем сайта в `data.enc.json` и отправляет на GitHub.
Сайт https://baapetroek.github.io/tender-radar/ подхватывает новые данные сам. Claude на сервере не нужен.

## Установка (Ubuntu 22.04 / 24.04)

```
read -rs T; curl -fsSL -H "Authorization: Bearer $T" -H "Accept: application/vnd.github.raw+json" https://api.github.com/repos/baapetroek/tender-radar/contents/bot/install.sh | sudo GITHUB_TOKEN="$T" bash
```

Скрипт спросит пароль сайта и токен GitHub (fine-grained token, репозиторий `tender-radar`, Contents: Read and write).
Секреты хранятся в `/etc/tender-radar.env` с доступом только для root, в репозиторий не попадают.

## Пометки и итоговые протоколы

На сайте в «Пометки ⚙» можно завести свои пометки (например, «Отследить», «Участвуем», «Не интересно») и включить
«следить за итогами». Сайт сохраняет пометки в зашифрованный `state.enc.json` (для этого в тех же настройках вставляется токен GitHub).
Робот читает их, после окончания подачи заявок ищет итоговый протокол (ЕИС — для закупок с реестровым номером, страница процедуры — для остальных),
показывает его во вкладке «Итоги» и присылает в Telegram (и/или на почту: `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `MAIL_TO` в `/etc/tender-radar.env`).
Пробное сообщение: `sudo bash -c 'set -a; . /etc/tender-radar.env; /opt/tender-radar/venv/bin/python /opt/tender-radar/repo/bot/radar_bot.py --test-notify'`.

## Команды

| Что | Команда |
|---|---|
| Запустить сейчас | `sudo systemctl start tender-radar` |
| Журнал | `journalctl -u tender-radar -n 50 --no-pager` |
| Когда следующий запуск | `systemctl list-timers tender-radar` |
| Проверить доступ к площадкам | `sudo -u radar /opt/tender-radar/venv/bin/python /opt/tender-radar/repo/bot/radar_bot.py --probe` |
| Остановить робота | `sudo systemctl disable --now tender-radar.timer` |

Код робота обновляется сам: перед каждым запуском он берёт свежую версию репозитория.
Если площадка не ответила, её прошлые закупки сохраняются до следующего удачного запуска.
