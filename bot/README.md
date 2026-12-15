# Робот «Тендерный радар»

Программа для сервера в России. В 11:01, 13:01, 15:01 и 17:01 по времени Казахстана (с 18:00 до 11:00 не работает) обходит площадки (ЕИС, ТЭК-Торг, РАД, B2B-Center, Bidzaar, Tender.Pro, Фабрикант),
отбирает закупки по шаблонам из `templates.enc.json`, шифрует результат паролем сайта в `data.enc.json` и отправляет на GitHub.
Сайт https://baapetroek.github.io/tender-radar/ подхватывает новые данные сам. Claude на сервере не нужен.

## Установка (Ubuntu 22.04 / 24.04)

```
curl -fsSL https://raw.githubusercontent.com/baapetroek/tender-radar/main/bot/install.sh | sudo bash
```

Скрипт спросит пароль сайта и токен GitHub (fine-grained token, репозиторий `tender-radar`, Contents: Read and write).
Секреты хранятся в `/etc/tender-radar.env` с доступом только для root, в репозиторий не попадают.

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
