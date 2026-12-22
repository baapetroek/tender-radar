/**
 * Тендерный радар — Telegram-бот на стороне Google (Google Apps Script).
 * Сервер в России не может обращаться к Telegram, поэтому обмен идёт через ЗАКРЫТЫЙ репозиторий GitHub:
 *   сервер  → out/<время>-<id>.json (+ .bin для файла) → скрипт отправляет в Telegram и удаляет файл;
 *   Telegram → скрипт раз в минуту → in/queue.json (последние сообщения группы) → сервер читает;
 *   status.json — состояние бота (имя, privacy mode, последняя ошибка) для проверки с сервера.
 *
 * Свойства скрипта: TG_TOKEN — токен бота от @BotFather;
 *                   GH_TOKEN — токен GitHub с доступом только к репозиторию GH_REPO (Contents: Read and write);
 *                   GH_REPO  — необязательно, по умолчанию baapetroek/tender-radar-tg;
 *                   FILES_FOLDER — необязательно, ID папки «05_Файлы закупок» на Google Диске.
 * Файлы, присланные в группу с номером закупки в подписи, сохраняются в FILES_FOLDER/<номер>.
 * Google-таблица: раз в день в 17:00 МСК (функция sheetSync) новые закупки из sheet/tenders.json дописываются
 * во вкладку «Claude_Шаблоны» таблицы SHEET_ID; столбцы — как во вкладке-образце SHEET_GID.
 * Один раз запустить функцию setup. Подробно — bot/apps-script/README.md.
 *
 * Ретранслятор записей сайта (doPost, задача #26): сайт не хранит токен GitHub, а шлёт подписанный запрос сюда;
 * скрипт проверяет размер (≤ 256 КБ), поля, путь по белому списку, подпись HMAC (ключ — relay/key.json в закрытом
 * репозитории, его выкладывает сервер) и частоту (10 в минуту, 200 в час), и только тогда кладёт запрос
 * в site/<время>-<id>.json. Сервер проверяет всё ещё раз, пишет файл в tender-radar и итог в relay-status.json.
 * Включить (один раз, после обновления загрузчика Code.gs):
 *   в редакторе скрипта «Развернуть» → «Новое развёртывание» → тип «Веб-приложение»,
 *   «Выполнять от имени»: меня, «У кого есть доступ»: все → «Развернуть» → скопировать URL веб-приложения
 *   (https://script.google.com/macros/s/…/exec) в константу RELAY_URL в index.html.
 *   При обновлении кода развёртывание менять не нужно: загрузчик берёт radar.gs с GitHub.
 *
 * Этот файл НЕ вставляется в редактор: его загружает Code.gs (загрузчик) с GitHub, поэтому
 * обновления приходят сами в течение ~15 минут. Функции здесь — обычные; загрузчик вызывает setup/poll/sheetSync.
 */
var VERSION = '12';
var P = PropertiesService.getScriptProperties();
var KEEP = 300;            // сколько последних сообщений хранить в in/queue.json
var HEARTBEAT_MIN = 60;    // как часто обновлять status.json без событий
var FILES_FOLDER = '1sftW9XUMe8TAqlAN3NzbxFEZcVecspEY'; // Tender-Radar/05_Файлы закупок
var SHEET_ID = '1ly1Ei-Bsdh6wEBAj61RkVxeYwPJkYfL6kADDNXIOqOc'; // «Контур.Закупки — 14 шаблонов за год»
var SHEET_GID = 1721606601;     // вкладка-образец: её строка заголовков копируется
var SHEET_TAB = 'Claude_Шаблоны';
// Быстрый режим: после команды боту (номер, /find, пометка, /status) запуск не завершается, а 3 минуты держит
// «длинный опрос» Telegram и сразу пересылает ответы сервера — ответ приходит за ~5–15 секунд, а не через минуту.
// Google ограничивает работу скриптов по расписанию (90 минут в сутки для обычного аккаунта), поэтому быстрый
// режим — не больше HOT_CAP_MIN минут в сутки; дальше бот отвечает в обычном режиме (раз в минуту).
var HOT_SEC = 180, HOT_CAP_MIN = 30, RUN_MAX_MS = 270000;
var ALLOWED = ['sendMessage', 'editMessageText', 'deleteMessage', 'setMyCommands', 'sendChatAction', 'answerCallbackQuery', 'pinChatMessage'];

function token_() {
  var m = (P.getProperty('TG_TOKEN') || '').match(/[0-9]{6,12}:[A-Za-z0-9_-]{30,}/);
  if (!m) throw new Error('В свойствах скрипта нет TG_TOKEN (или это не токен вида 1234567890:AAH...)');
  return m[0];
}

function ghToken_() {
  var m = (P.getProperty('GH_TOKEN') || '').match(/(github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,})/);
  if (!m) throw new Error('В свойствах скрипта нет GH_TOKEN (вид github_pat_...)');
  return m[0];
}

function repo_() { return (P.getProperty('GH_REPO') || 'baapetroek/tender-radar-tg').trim(); }

function tg_(method, params) {
  var r = UrlFetchApp.fetch('https://api.telegram.org/bot' + token_() + '/' + method, {
    method: 'post', contentType: 'application/json', payload: JSON.stringify(params || {}), muteHttpExceptions: true});
  try { return JSON.parse(r.getContentText()); }
  catch (e) { return {ok: false, error_code: r.getResponseCode(), description: 'HTTP ' + r.getResponseCode()}; }
}

/** Запрос к GitHub API (contents). raw=true — получить содержимое файла как есть. */
function gh_(method, path, body, raw) {
  var o = {method: method, muteHttpExceptions: true,
    headers: {Authorization: 'Bearer ' + ghToken_(), Accept: raw ? 'application/vnd.github.raw+json' : 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28'}};
  if (body) { o.contentType = 'application/json'; o.payload = JSON.stringify(body); }
  return UrlFetchApp.fetch('https://api.github.com/repos/' + repo_() + '/contents/' + path, o);
}

function ghPut_(path, text, msg) {
  var cur = gh_('get', path);
  var body = {message: msg, content: Utilities.base64Encode(text, Utilities.Charset.UTF_8)};
  if (cur.getResponseCode() === 200) body.sha = JSON.parse(cur.getContentText()).sha;
  var r = gh_('put', path, body);
  if (r.getResponseCode() >= 300) throw new Error('GitHub: запись ' + path + ' — HTTP ' + r.getResponseCode() + ' ' + r.getContentText().slice(0, 200));
}

function ghDelete_(path, sha) {
  var r = gh_('delete', path, {message: 'Отправлено: ' + path, sha: sha});
  return r.getResponseCode() < 300 || r.getResponseCode() === 404;
}

/** Один раз вручную: проверить токены, записать status.json, включить запуск раз в минуту.
 *  opts.kontur — загрузчик знает konturRadarSync (новый Code.gs): ставится и её триггер. */
function setup(opts) {
  var me = tg_('getMe');
  if (!me.ok) throw new Error('Telegram не принял токен: ' + me.description + '. Скопируйте токен из @BotFather ещё раз в TG_TOKEN.');
  var r = gh_('get', '');
  if (r.getResponseCode() === 401) throw new Error('GitHub не принял GH_TOKEN — создайте токен заново.');
  if (r.getResponseCode() === 404) throw new Error('Нет доступа к репозиторию ' + repo_() + ': проверьте, что он создан и выбран в токене (Repository access), права Contents: Read and write.');
  try { DriveApp.getFolderById(P.getProperty('FILES_FOLDER') || FILES_FOLDER).getName(); }
  catch (e) { throw new Error('Нет доступа к папке «05_Файлы закупок» на Google Диске: ' + (e.message || e)); }
  tg_('deleteWebhook', {drop_pending_updates: false});
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === 'poll') ScriptApp.deleteTrigger(t);
  });
  ScriptApp.newTrigger('poll').timeBased().everyMinutes(1).create();
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === 'sheetSync') ScriptApp.deleteTrigger(t);
  });
  ScriptApp.newTrigger('sheetSync').timeBased().everyDays(1).atHour(17).nearMinute(0).inTimezone('Europe/Moscow').create();
  if (opts && opts.kontur) {
    ScriptApp.getProjectTriggers().forEach(function (t) {
      if (t.getHandlerFunction() === 'konturRadarSync') ScriptApp.deleteTrigger(t);
    });
    P.deleteProperty('KONTUR_RETRY_ID');
    ScriptApp.newTrigger('konturRadarSync').timeBased().everyDays(1).atHour(8).nearMinute(20).inTimezone('Europe/Moscow').create();
    Logger.log('Сверка с Контуром: закупки радара будут дописываться во вкладку «' + KONTUR_JOURNAL + '» каждый день около 08:20 МСК.');
  }
  try { SpreadsheetApp.openById(P.getProperty('SHEET_ID') || SHEET_ID).getName(); }
  catch (e) { Logger.log('Внимание: нет доступа к Google-таблице — ' + (e.message || e) + '. Нужен доступ на редактирование для этого аккаунта.'); }
  P.setProperty('BOT', JSON.stringify({username: me.result.username, privacy: !me.result.can_read_all_group_messages}));
  status_(true);
  poll();
  Logger.log('Бот @' + me.result.username + ' подключён, репозиторий ' + repo_() + ' и папка файлов на Диске доступны (версия ' + VERSION + ').');
  if (!me.result.can_read_all_group_messages) {
    Logger.log('Внимание: у бота включён privacy mode. В @BotFather: /setprivacy → @' + me.result.username +
      ' → Disable, потом удалите бота из группы и добавьте снова.');
  }
  Logger.log('Google-таблица: новые закупки будут дописываться во вкладку «' + SHEET_TAB + '» каждый день в 17:00 МСК (сейчас — функция sheetSync).');
  Logger.log('Готово. Скрипт будет работать сам раз в минуту. Дальше — шаг на сервере (install.sh с TG_SETUP=1).');
}

function status_(force, err) {
  var now = Date.now(), changed = false;
  if (err) {
    err = String(err).slice(0, 300);
    changed = err !== P.getProperty('LAST_ERROR');
    P.setProperty('LAST_ERROR', err); P.setProperty('LAST_ERROR_AT', new Date(now).toISOString());
  }
  if (!force && !changed && now - Number(P.getProperty('STATUS_AT') || 0) < HEARTBEAT_MIN * 60000) return;
  var st = {version: VERSION, time: new Date(now).toISOString(), bot: JSON.parse(P.getProperty('BOT') || '{}'),
    lastError: P.getProperty('LAST_ERROR') || '', lastErrorAt: P.getProperty('LAST_ERROR_AT') || '',
    gsWarn: CacheService.getScriptCache().get('gs_warn') || ''}; // предупреждение загрузчика (хеш radar.gs)
  try {
    ghPut_('status.json', JSON.stringify(st, null, 1), 'Состояние бота');
    P.setProperty('STATUS_AT', String(now));
  } catch (e) {
    if (force) throw e;
    Logger.log('status.json не записан: ' + (e.message || e));
  }
}

function short_(u) {
  var m = u.message || u.edited_message || u.channel_post || u.my_chat_member || u.callback_query || {};
  var msg = u.callback_query ? (u.callback_query.message || {}) : m;
  var chat = msg.chat || m.chat || {};
  var from = m.from || {};
  var x = {id: u.update_id, chat: {id: m.migrate_to_chat_id || chat.id, type: chat.type, title: chat.title || ''},
    from: [from.first_name, from.last_name].filter(Boolean).join(' ') || from.username || '',
    date: m.date || msg.date || 0, text: (m.text || m.caption || (u.callback_query && u.callback_query.data) || '').slice(0, 1000)};
  if (from.id) x.uid = from.id;
  if (m.message_id) x.mid = m.message_id;
  if (m.reply_to_message) x.reply = (m.reply_to_message.text || m.reply_to_message.caption || '').slice(0, 300);
  if (m.document) x.file = {id: m.document.file_id, name: m.document.file_name || 'file', size: m.document.file_size || 0};
  else if (m.photo && m.photo.length) {
    var ph = m.photo[m.photo.length - 1];
    x.file = {id: ph.file_id, name: 'photo_' + u.update_id + '.jpg', size: ph.file_size || 0};
  }
  if (u.my_chat_member) x.event = 'member:' + ((u.my_chat_member.new_chat_member || {}).status || '');
  if (u.callback_query) x.callback = u.callback_query.id;
  return x;
}

/** Новые сообщения из Telegram → in/queue.json. */
function inbound_(wait) {
  var offset = Number(P.getProperty('OFFSET') || 0);
  var r = tg_('getUpdates', {offset: offset, timeout: wait || 0,
    allowed_updates: ['message', 'edited_message', 'channel_post', 'my_chat_member', 'callback_query']});
  if (!r.ok) throw new Error('Telegram getUpdates: ' + r.description);
  if (!r.result.length) return [];
  var q = [], cur = gh_('get', 'in/queue.json', null, true);
  if (cur.getResponseCode() === 200) { try { q = JSON.parse(cur.getContentText()); } catch (e) { q = []; } }
  var fresh = r.result.map(short_);
  if (!P.getProperty('GROUP_ID')) { // группа уже есть в прежних сообщениях очереди
    for (var i = q.length - 1; i >= 0; i--) {
      if (q[i].chat && (q[i].chat.type === 'group' || q[i].chat.type === 'supergroup')) { P.setProperty('GROUP_ID', String(q[i].chat.id)); break; }
    }
  }
  fresh.forEach(function (x) { try { vouch_(x); } catch (e) { status_(false, 'проверка участника: ' + (e.message || e)); } });
  fresh.forEach(function (x) { q.push(x); offset = x.id + 1; });
  ghPut_('in/queue.json', JSON.stringify(q.slice(-KEEP)), 'Сообщения из Telegram');
  P.setProperty('OFFSET', String(offset));
  fresh.forEach(function (x) {
    if (x.file || !x.chat || !x.chat.id || !/^\/(start|help)(@\w+)?\b/i.test(x.text || '')) return;
    try { tg_('sendMessage', {chat_id: x.chat.id, text: help_(x.chat.type), reply_to_message_id: x.mid, allow_sending_without_reply: true, disable_web_page_preview: true}); }
    catch (e) { status_(false, '/start: ' + (e.message || e)); }
  });
  fresh.forEach(function (x) {
    if (!x.file) return;
    var m = (x.text || '').match(/[0-9A-Za-zА-Яа-я][0-9A-Za-zА-Яа-я_.\-]*\d{4,}[0-9A-Za-zА-Яа-я_.\-]*/);
    if (!m) return; // без номера в подписи файл не сохраняем
    try { saveFile_(x, m[0]); } catch (e) { status_(false, 'файл ' + x.file.name + ': ' + (e.message || e)); }
  });
  return fresh;
}

/** Рабочая группа — первая группа, из которой пришло сообщение (запоминается). Личные сообщения боту принимаются
 *  только от участников этой группы: скрипт проверяет членство (getChatMember) и ставит x.ok = 1.
 *  Другие группы: бот работает в любой группе, куда его добавил участник рабочей группы (или где команду пишет
 *  участник рабочей группы). Такие группы запоминаются в свойстве GROUPS — id вводить не нужно. */
function member_(uid) {
  var gid = P.getProperty('GROUP_ID');
  if (!gid || !uid) return false;
  var r = tg_('getChatMember', {chat_id: gid, user_id: uid});
  return !!(r.ok && ['creator', 'administrator', 'member', 'restricted'].indexOf(r.result.status) >= 0);
}
function vouch_(x) {
  if (!x.chat || !x.chat.id) return;
  if (x.chat.type === 'group' || x.chat.type === 'supergroup') {
    var id = String(x.chat.id);
    if (!P.getProperty('GROUP_ID')) P.setProperty('GROUP_ID', id);
    var groups = (P.getProperty('GROUPS') || '').split(',').filter(String);
    if (id === P.getProperty('GROUP_ID') || groups.indexOf(id) >= 0) { x.ok = 1; return; }
    if (!(isCmd_(x) || /^member:(member|administrator)$/.test(x.event || ''))) return;
    if (member_(x.uid)) {
      groups.push(id);
      P.setProperty('GROUPS', groups.join(','));
      x.ok = 1;
    }
    return;
  }
  if (x.chat.type !== 'private' || !x.uid) return;
  if (member_(x.uid)) x.ok = 1;
}

/** Сообщение, на которое ответит сервер (а не сам скрипт): номер закупки, /find, /tag, /status, «найти …». */
function isCmd_(x) {
  var s = (x && !x.file && x.text) || '';
  if (!s || /^\/(start|help)(@\w+)?\b/i.test(s)) return false;
  return /^tag:/.test(s) || /^\s*\//.test(s) || /^\s*(найти|найди|поиск|статус|состояние)/i.test(s) || /\d{4,}/.test(s);
}

function today_() { return Utilities.formatDate(new Date(), 'Europe/Moscow', 'yyyy-MM-dd'); }
function hotUsed_() { var u = (P.getProperty('HOT_USED') || '').split('|'); return u[0] === today_() ? Number(u[1] || 0) : 0; }
function hotSpend_(ms) { P.setProperty('HOT_USED', today_() + '|' + (hotUsed_() + ms)); }
function hotOn_() {
  var sec = Number(P.getProperty('HOT_SEC') || HOT_SEC);
  P.setProperty('HOT_UNTIL', String(Date.now() + sec * 1000));
  P.setProperty('LAST_CMD', String(Date.now()));
}
function hotLeft_() {
  var cap = Number(P.getProperty('HOT_CAP_MIN') || HOT_CAP_MIN) * 60000;
  return Math.min(Number(P.getProperty('HOT_UNTIL') || 0) - Date.now(), cap - hotUsed_());
}

/** Файл из группы → Google Диск, папка FILES_FOLDER/<номер закупки>; ответ в группу со ссылкой. */
function saveFile_(x, number) {
  var root = DriveApp.getFolderById(P.getProperty('FILES_FOLDER') || FILES_FOLDER);
  var name = number.replace(/[\\/:*?"<>|]/g, '_');
  var it = root.getFoldersByName(name);
  var folder = it.hasNext() ? it.next() : root.createFolder(name);
  var reply = {chat_id: x.chat.id, reply_to_message_id: x.mid, allow_sending_without_reply: true, disable_web_page_preview: true};
  if (x.file.size > 20 * 1024 * 1024) {
    reply.text = 'Файл больше 20 МБ — Telegram не даёт боту его скачать. Положите его вручную в папку закупки: ' + folder.getUrl();
    tg_('sendMessage', reply);
    return;
  }
  var f = tg_('getFile', {file_id: x.file.id});
  if (!f.ok) throw new Error('getFile: ' + f.description);
  var blob = UrlFetchApp.fetch('https://api.telegram.org/file/bot' + token_() + '/' + f.result.file_path).getBlob().setName(x.file.name);
  folder.createFile(blob);
  reply.text = 'Файл «' + x.file.name + '» сохранён на Google Диск, папка закупки ' + name + ': ' + folder.getUrl();
  tg_('sendMessage', reply);
}

/** Запросы сервера из out/ → Telegram. */
function outbound_() {
  var r = gh_('get', 'out');
  if (r.getResponseCode() === 404) return;
  if (r.getResponseCode() !== 200) throw new Error('GitHub: чтение out — HTTP ' + r.getResponseCode());
  var list = JSON.parse(r.getContentText());
  var bins = {};
  list.forEach(function (f) { if (/\.bin$/.test(f.name)) bins[f.name] = f; });
  list.filter(function (f) { return /\.json$/.test(f.name); })
    .sort(function (a, b) { return a.name < b.name ? -1 : 1; })
    .forEach(function (f) {
      var req, res;
      try { req = JSON.parse(gh_('get', f.path, null, true).getContentText()); }
      catch (e) { ghDelete_(f.path, f.sha); status_(false, 'испорчен запрос ' + f.name); return; }
      var binName = f.name.replace(/\.json$/, '.bin');
      if (req.op === 'sendDocument') {
        if (!bins[binName]) return; // файл ещё загружается — в следующую минуту
        var blob = gh_('get', bins[binName].path, null, true).getBlob().setName(req.filename || 'file');
        var form = {document: blob};
        Object.keys(req.params || {}).forEach(function (k) { form[k] = String(req.params[k]); });
        var tr = UrlFetchApp.fetch('https://api.telegram.org/bot' + token_() + '/sendDocument', {method: 'post', payload: form, muteHttpExceptions: true});
        try { res = JSON.parse(tr.getContentText()); } catch (e) { res = {ok: false, error_code: tr.getResponseCode(), description: 'HTTP ' + tr.getResponseCode()}; }
      } else if (ALLOWED.indexOf(req.method) >= 0) {
        res = tg_(req.method, req.params);
      } else {
        res = {ok: false, description: 'метод не разрешён: ' + req.method};
      }
      if (!res.ok && (res.error_code === 429 || res.error_code >= 500)) return; // временная ошибка — повторим
      if (!res.ok) status_(false, (req.method || req.op) + ': ' + res.description);
      ghDelete_(f.path, f.sha);
      if (bins[binName]) ghDelete_(bins[binName].path, bins[binName].sha);
    });
}

/* ---------------------------------------------------------------- ретранслятор записей сайта (doPost) */
// Скрипт проверяет подпись запроса ключом из relay/key.json закрытого репозитория (его кладёт сервер, ключ выводится
// из пароля сайта) и только тогда кладёт запрос в очередь site/. Сервер проверяет всё ещё раз и пишет файл.
var RELAY_MAX = 256 * 1024, RELAY_PER_MIN = 10, RELAY_PER_HOUR = 200;

/*relay-verify*/
// Чистые функции (без сервисов Google): тест прогоняет их в Chrome на том же векторе, что сайт и сервер.
var RELAY_SKEW = 1800;
var RELAY_FIELDS = ['baseSha', 'content', 'id', 'message', 'path', 'sig', 'ts', 'v'];
var RELAY_PATH = /^(?:state\.enc\.json|templates\.enc\.json|requests\/(?:run|find)\.json)$/;

/** Канонический JSON без sig: ключи по алфавиту, всё вне ASCII — \uXXXX (как на сайте и на сервере). */
function relayCanon_(q) {
  var keys = Object.keys(q).filter(function (k) { return k !== 'sig'; }).sort(), o = {};
  for (var i = 0; i < keys.length; i++) o[keys[i]] = q[keys[i]];
  return JSON.stringify(o).replace(/[\u007f-\uffff]/g, function (c) { return '\\u' + ('000' + c.charCodeAt(0).toString(16)).slice(-4); });
}

/** Формат запроса: '' — годится, иначе 'bad'. nowSec — текущее время, с. */
function relayCheck_(q, nowSec) {
  if (!q || typeof q !== 'object' || Array.isArray(q)) return 'bad';
  if (Object.keys(q).sort().join(',') !== RELAY_FIELDS.join(',')) return 'bad';
  if (q.v !== 1 || typeof q.id !== 'string' || !/^[A-Za-z0-9_-]{8,64}$/.test(q.id)) return 'bad';
  if (typeof q.ts !== 'number' || Math.floor(q.ts) !== q.ts || Math.abs(nowSec - q.ts) > RELAY_SKEW) return 'bad';
  if (typeof q.path !== 'string' || !RELAY_PATH.test(q.path)) return 'bad';
  if (typeof q.content !== 'string' || !/^[A-Za-z0-9+\/]*={0,2}$/.test(q.content)) return 'bad';
  if (q.baseSha !== null && (typeof q.baseSha !== 'string' || !/^[0-9a-f]{40}$/.test(q.baseSha))) return 'bad';
  if (typeof q.message !== 'string' || q.message.length > 300) return 'bad';
  if (typeof q.sig !== 'string' || !/^[A-Za-z0-9+\/]{43}=$/.test(q.sig)) return 'bad';
  return '';
}

/** Подпись HMAC-SHA256. U: {bytes(строка)→байты, hmac(байты, ключ)→байты, b64(байты)→строка}. */
function relayVerify_(q, keyBytes, U) {
  if (typeof q.sig !== 'string') return false;
  var sig = U.b64(U.hmac(U.bytes(relayCanon_(q)), keyBytes));
  if (sig.length !== q.sig.length) return false;
  var d = 0;
  for (var i = 0; i < sig.length; i++) d |= sig.charCodeAt(i) ^ q.sig.charCodeAt(i);
  return d === 0;
}
/*/relay-verify*/

var RELAY_U = {
  bytes: function (s) { return Utilities.newBlob(s).getBytes(); },
  hmac: function (v, k) { return Utilities.computeHmacSha256Signature(v, k); },
  b64: function (b) { return Utilities.base64Encode(b); }
};

function relayOut_(o) { return ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON); }

/** Ключ проверки подписи из relay/key.json (кэш 10 минут). refresh — перечитать, не чаще раза в минуту; иначе null. */
function relayKey_(refresh) {
  var c = CacheService.getScriptCache(), k = refresh ? null : c.get('relay_key');
  if (refresh) {
    if (c.get('relay_key_re')) return null;
    c.put('relay_key_re', '1', 60);
  }
  if (!k) {
    var r = gh_('get', 'relay/key.json', null, true);
    if (r.getResponseCode() !== 200) throw new Error('relay/key.json: HTTP ' + r.getResponseCode() + ' (сервер ещё не выложил ключ)');
    k = JSON.parse(r.getContentText()).key_b64 || '';
    if (!/^[A-Za-z0-9+\/]{43}=$/.test(k)) throw new Error('relay/key.json: нет ключа');
    c.put('relay_key', k, 600);
  }
  return Utilities.base64Decode(k);
}

/** Не больше RELAY_PER_MIN в минуту и RELAY_PER_HOUR в час (счётчики в CacheService). */
function relayRate_() {
  var c = CacheService.getScriptCache(), now = Date.now();
  var km = 'relay_m_' + Math.floor(now / 60000), kh = 'relay_h_' + Math.floor(now / 3600000);
  var lock = LockService.getUserLock(), locked = lock.tryLock(3000);
  try {
    var m = Number(c.get(km) || 0), h = Number(c.get(kh) || 0);
    if (m >= RELAY_PER_MIN || h >= RELAY_PER_HOUR) return false;
    c.put(km, String(m + 1), 120);
    c.put(kh, String(h + 1), 7200);
    return true;
  } finally { if (locked) lock.releaseLock(); }
}

/** Новый файл (имя уникальное) — без предварительного чтения. */
function ghPutNew_(path, text, msg) {
  var r = gh_('put', path, {message: msg, content: Utilities.base64Encode(text, Utilities.Charset.UTF_8)});
  if (r.getResponseCode() >= 300) throw new Error('GitHub: запись ' + path + ' — HTTP ' + r.getResponseCode());
}

/** Веб-приложение: POST с сайта (text/plain, без preflight). Отправителю — только {ok, queued} или общий код ошибки. */
function doPost(e) {
  var bad = {ok: false, error: 'bad'};
  try {
    var body = (e && e.postData && e.postData.contents) || '';
    if (!body || body.length > RELAY_MAX) return relayOut_(bad);
    var q;
    try { q = JSON.parse(body); } catch (x) { return relayOut_(bad); }
    if (relayCheck_(q, Date.now() / 1000)) return relayOut_(bad);
    var ok = relayVerify_(q, relayKey_(false), RELAY_U);
    if (!ok) { var k2 = relayKey_(true); ok = !!k2 && relayVerify_(q, k2, RELAY_U); } // ключ мог смениться (новый пароль сайта)
    if (!ok) return relayOut_(bad);
    if (!relayRate_()) return relayOut_({ok: false, error: 'rate'});
    ghPutNew_('site/' + Date.now() + '-' + q.id + '.json', body, 'Сайт: запрос ' + q.id);
    return relayOut_({ok: true, queued: q.id});
  } catch (err) {
    Logger.log('doPost: ' + ((err && err.message) || err));
    return relayOut_({ok: false, error: 'internal'});
  }
}

/** Раз в минуту (триггер). После команды — быстрый режим (см. HOT_SEC). */
function poll() {
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(1000)) return; // идёт быстрый режим в предыдущем запуске — он всё и сделает
  var t0 = Date.now();
  try {
    try { if ((inbound_(0) || []).some(isCmd_)) hotOn_(); } catch (e) { status_(false, e.message || e); }
    try { outbound_(); } catch (e) { status_(false, e.message || e); }
    while (hotLeft_() > 0 && Date.now() - t0 < RUN_MAX_MS) {
      var t1 = Date.now();
      var waiting = Date.now() - Number(P.getProperty('LAST_CMD') || 0) < 40000; // ждём ответ сервера — проверяем чаще
      try { if ((inbound_(waiting ? 1 : 5) || []).some(isCmd_)) hotOn_(); }
      catch (e) { status_(false, e.message || e); Utilities.sleep(2000); }
      try { outbound_(); } catch (e) { status_(false, e.message || e); }
      if (waiting) Utilities.sleep(1000);
      hotSpend_(Date.now() - t1);
    }
    status_(false);
  } finally { lock.releaseLock(); }
}


/* ---------------------------------------------------------------- Google-таблица (вкладка Claude_Шаблоны) */
var FIELDS = [ // поле выгрузки ← слова в заголовке столбца (проверяются по порядку; первое совпадение)
  ['inn', ['инн']],
  ['customer', ['заказчик', 'организатор', 'покупател']],
  ['published', ['публикац', 'размещ', 'объявлен', 'опубликов']],
  ['deadline', ['окончан', 'срок подач', 'прием заяв', 'приём заяв', 'подача заяв']],
  ['found', ['добавлен', 'найден', 'дата поиска']],
  ['number', ['номер', '№', 'реестр']],
  ['templates', ['шаблон']],
  ['title', ['наименован', 'название', 'предмет', 'объект закуп']],
  ['price', ['нмц', 'начальн', 'цена', 'сумма', 'стоимост']],
  ['currency', ['валют']],
  ['law', ['закон', 'фз', 'тип торг']],
  ['method', ['способ', 'процедур', 'форма торг']],
  ['platform', ['площадк', 'этп', 'источник']],
  ['address', ['адрес']],
  ['region', ['регион', 'субъект', 'место постав', 'город']],
  ['url', ['ссылк', 'url', 'адрес страниц']],
  ['prequal', ['отбор']]]; // столбец «Отбор»: «по отбору» / «предварительный отбор»
var DEFAULT_HEADERS = ['Номер закупки', 'Наименование закупки', 'Заказчик', 'ИНН заказчика', 'НМЦ', 'Валюта', 'Тип торгов', 'Способ',
  'Площадка', 'Регион', 'Дата публикации', 'Окончание подачи заявок', 'Ссылка', 'Шаблоны', 'Добавлено радаром'];

function fieldFor_(header) {
  var h = String(header || '').toLowerCase().replace(/ё/g, 'е');
  if (!h) return '';
  for (var i = 0; i < FIELDS.length; i++)
    for (var j = 0; j < FIELDS[i][1].length; j++)
      if (h.indexOf(FIELDS[i][1][j]) >= 0) return FIELDS[i][0];
  return '';
}

/** Дописать новые закупки во вкладку Claude_Шаблоны. Запускается триггером в 17:00 МСК или вручную. */
function sheetSync() {
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(60000)) return;
  try {
    var r = gh_('get', 'sheet/tenders.json', null, true);
    if (r.getResponseCode() === 404) throw new Error('Робот ещё не выгрузил закупки (sheet/tenders.json). На сервере: radar_bot.py --sheet-export');
    if (r.getResponseCode() !== 200) throw new Error('GitHub: чтение sheet/tenders.json — HTTP ' + r.getResponseCode());
    var exp = JSON.parse(r.getContentText()), rows = exp.rows || [];
    var ss = SpreadsheetApp.openById(P.getProperty('SHEET_ID') || SHEET_ID);
    var sh = ss.getSheetByName(SHEET_TAB), created = false;
    if (!sh) {
      var gid = Number(P.getProperty('SHEET_GID') || SHEET_GID), tpl = null;
      ss.getSheets().forEach(function (s) { if (s.getSheetId() === gid) tpl = s; });
      var hdr = DEFAULT_HEADERS;
      if (tpl && tpl.getLastColumn() > 0) {
        hdr = tpl.getRange(1, 1, 1, tpl.getLastColumn()).getDisplayValues()[0];
        while (hdr.length && !hdr[hdr.length - 1]) hdr.pop();
      }
      sh = ss.insertSheet(SHEET_TAB);
      sh.getRange(1, 1, 1, hdr.length).setValues([hdr]).setFontWeight('bold');
      if (tpl) {
        try { tpl.getRange(1, 1, 1, hdr.length).copyTo(sh.getRange(1, 1, 1, hdr.length), SpreadsheetApp.CopyPasteType.PASTE_FORMAT, false); } catch (e) {}
        for (var c = 1; c <= hdr.length; c++) { try { sh.setColumnWidth(c, tpl.getColumnWidth(c)); } catch (e) {} }
      }
      sh.setFrozenRows(1);
      created = true;
    }
    var headers = sh.getRange(1, 1, 1, Math.max(1, sh.getLastColumn())).getDisplayValues()[0];
    var map = headers.map(fieldFor_);
    var keyCol = map.indexOf('number'), urlCol = map.indexOf('url');
    // уже внесённые закупки: по номеру (или ссылке, если столбца номера нет)
    var have = {}, last = sh.getLastRow();
    if (last > 1) {
      var col = keyCol >= 0 ? keyCol : urlCol;
      if (col >= 0) sh.getRange(2, col + 1, last - 1, 1).getDisplayValues().forEach(function (v) { if (v[0]) have[String(v[0]).trim()] = 1; });
    }
    var add = [];
    rows.forEach(function (x) {
      var key = keyCol >= 0 ? x.number : x.url;
      if (!key || have[key]) return;
      have[key] = 1;
      add.push(map.map(function (f) {
        if (!f) return '';
        if (f === 'price') return x.price == null || x.price === '' ? '' : Number(x.price);
        if (f === 'region') return [x.region, x.city].filter(String).join(', ');
        if (f === 'number') return x.number ? "'" + x.number : ''; // как текст, чтобы длинные номера не превращались в 3,26E+10
        return x[f] == null ? '' : String(x[f]);
      }));
    });
    if (add.length) sh.getRange(sh.getLastRow() + 1, 1, add.length, headers.length).setValues(add);
    var unmapped = headers.filter(function (h, i) { return h && !map[i]; });
    var msg = 'Вкладка «' + SHEET_TAB + '»' + (created ? ' создана' : '') + ': добавлено ' + add.length + ' новых закупок из ' + rows.length +
      ' актуальных (выгрузка робота от ' + (exp.updated || '?') + ').' + (unmapped.length ? ' Не заполняются столбцы: ' + unmapped.join(', ') + '.' : '');
    Logger.log(msg);
    P.setProperty('SHEET_LAST', msg);
    return msg;
  } catch (e) {
    status_(false, 'Таблица: ' + (e.message || e));
    throw e;
  } finally { lock.releaseLock(); }
}


/* ------------------------------------------------------------------ сверка с Контур.Закупками (задача Контура)
 * Сервер кладёт sheet/kontur-radar.json (закупки радара за 2 суток) в закрытый репозиторий; здесь (у этого проекта
 * уже есть токен к нему и доступ к таблице) закупки дописываются во вкладку «Журнал выгрузки» без дублей по номеру.
 * Сравнение и цвета считает скрипт, привязанный к таблице (scripts/kontur/sheet.gs в штабе), — без GitHub.
 * Ошибки (нет файла, файл старше 36 ч, неверный формат) — строкой во вкладку «Журнал запусков». */
var KONTUR_RADAR_FILE = 'sheet/kontur-radar.json', KONTUR_JOURNAL = 'Журнал выгрузки', KONTUR_RUNS = 'Журнал запусков';
var KONTUR_JOURNAL_HEAD = ['Дата выгрузки', 'Номер', 'Наименование', 'Заказчик', 'ЭТП', 'Дата публикации', 'Шаблон радара', 'Ссылка', 'Номер ЕИС'];
var KONTUR_RUNS_HEAD = ['Дата запуска', 'Шаблон', 'Окно с', 'Окно по', 'В Контуре за окно', 'Добавлено', 'Уже были',
                        'Только в Контуре', 'Только в радаре', 'Статус', 'Комментарий'];
var KONTUR_MAX_AGE_H = 36;

/** Триггер 08:20 МСК: Code.gs → konturRadarSync → сюда. Своё имя (не konturRadarSync): загрузчик ищет функцию в этом
 *  коде через typeof, а одноимённая функция Code.gs видна глобально — старый radar.gs вызвал бы сам себя. */
function konturRadarRun_() {
  var lock = LockService.getScriptLock(), ss = SpreadsheetApp.openById(P.getProperty('SHEET_ID') || SHEET_ID);
  if (!lock.tryLock(60000)) {  // не теряем молча: строка в «Журнал запусков» и разовый повтор через 20 минут
    konturRetry_(true);
    konturRun_(ss, [new Date(), 'Тендерный радар', '', '', '', '', '', '', '', 'занято', 'занято, повтор через 20 минут']);
    return 'занято';
  }
  try {
    konturRetry_(false);
    var msg = konturRadarSync_(ss, new Date());
    Logger.log('Сверка с Контуром: ' + msg);
    return msg;
  } catch (e) {
    status_(false, 'Сверка с Контуром: ' + (e.message || e));
    throw e;
  } finally { lock.releaseLock(); }
}

var KONTUR_RETRY_MIN = 20;

/** Разовый триггер повтора konturRadarSync: прежний (по id в свойствах) удаляется; again — поставить новый. */
function konturRetry_(again) {
  var id = P.getProperty('KONTUR_RETRY_ID');
  if (id) {
    ScriptApp.getProjectTriggers().forEach(function (t) { if (t.getUniqueId() === id) ScriptApp.deleteTrigger(t); });
    P.deleteProperty('KONTUR_RETRY_ID');
  }
  if (again) {
    var t = ScriptApp.newTrigger('konturRadarSync').timeBased().after(KONTUR_RETRY_MIN * 60000).create();
    P.setProperty('KONTUR_RETRY_ID', t.getUniqueId());
  }
}

function konturNorm_(v) {  // как normNum_ в sheet.gs
  if (typeof v === 'number') v = Number.isInteger(v) ? v.toFixed(0) : String(v);
  var s = String(v === null || v === undefined ? '' : v).replace(/\u00a0/g, ' ').toUpperCase().replace(/№/g, '');
  s = s.replace(/\s+/g, '').replace(/^'+/, '');
  if (/^[\d\-.\/]+$/.test(s)) {
    var d = s.replace(/\D/g, '');
    if (d.length === 11 || d.length === 19) return d;
  }
  return s;
}

function konturEsc_(v) { return typeof v === 'string' && /^[=+\-@]/.test(v) ? "'" + v : v; }

function konturWrite_(sh, row, values, textCols) {
  if (!values.length) return;
  var w = values[0].length, mr = sh.getMaxRows(), mc = sh.getMaxColumns(), end = row + values.length - 1;
  if (end > mr) sh.insertRowsAfter(mr, end - mr);
  if (w > mc) sh.insertColumnsAfter(mc, w - mc);
  textCols.forEach(function (c) { sh.getRange(row, c + 1, values.length, 1).setNumberFormat('@'); });
  sh.getRange(row, 1, values.length, w).setValues(values.map(function (r) {
    return r.map(function (v, i) { v = v === null || v === undefined ? '' : v; return textCols.indexOf(i) >= 0 ? String(v) : konturEsc_(v); });
  }));
}

function konturRun_(ss, row) {
  var r = ss.getSheetByName(KONTUR_RUNS);
  if (!r) { r = ss.insertSheet(KONTUR_RUNS); konturWrite_(r, 1, [KONTUR_RUNS_HEAD], []); }
  konturWrite_(r, r.getLastRow() + 1, [row], []);
}

function konturRadarSync_(ss, now) {
  var fail = function (why) {
    konturRun_(ss, [now, 'Тендерный радар', '', '', '', '', '', '', '', 'ошибка', why]);
    return 'ошибка: ' + why;
  };
  var r = gh_('get', KONTUR_RADAR_FILE, null, true);
  if (r.getResponseCode() === 404) return fail('нет файла радара ' + KONTUR_RADAR_FILE + ' (сервер ещё не выложил)');
  if (r.getResponseCode() !== 200) return fail('GitHub: чтение файла радара — HTTP ' + r.getResponseCode());
  var f;
  try { f = JSON.parse(r.getContentText()); } catch (e) { f = null; }
  if (!f || f.v !== 1 || !Array.isArray(f.radar)) return fail('неверный формат файла радара');
  var upd = new Date(f.updated);
  if (isNaN(upd.getTime()) || now - upd > KONTUR_MAX_AGE_H * 3600000) return fail('файл радара старше ' + KONTUR_MAX_AGE_H + ' ч (от ' + f.updated + ')');
  var j = ss.getSheetByName(KONTUR_JOURNAL);
  if (!j || String(j.getRange(1, 1).getValue()) !== KONTUR_JOURNAL_HEAD[0] || String(j.getRange(1, 2).getValue()) !== KONTUR_JOURNAL_HEAD[1]) {
    return fail('вкладка «' + KONTUR_JOURNAL + '» ещё не переведена в список закупок радара — выполните setup в скрипте таблицы');
  }
  var last = j.getLastRow(), have = {};
  if (last >= 2) {
    j.getRange(2, 2, last - 1, 8).getValues().forEach(function (x) {
      [x[0], x[7]].forEach(function (v) { var n = konturNorm_(v); if (n) have[n] = 1; });
    });
  }
  var out = [];
  f.radar.forEach(function (t) {
    var keys = [konturNorm_(t.number), konturNorm_(t.eis)].filter(String);
    if (!keys.length || keys.some(function (k) { return have[k]; })) return;
    keys.forEach(function (k) { have[k] = 1; });
    out.push([now, String(t.number), t.title || '', t.customer || '', t.etp || '', t.published || '', t.template || '',
              t.url || '', String(t.eis || '')]);
  });
  konturWrite_(j, last + 1, out, [1, 8]);
  var tz = 'Europe/Moscow', from = new Date(upd.getTime() - (Number(f.hours) || 48) * 3600000);
  konturRun_(ss, [now, 'Тендерный радар', Utilities.formatDate(from, tz, 'dd.MM.yyyy'), Utilities.formatDate(upd, tz, 'dd.MM.yyyy'),
                  '', out.length, f.radar.length - out.length, '', '', 'ok', 'закупки радара с сервера в «' + KONTUR_JOURNAL + '»']);
  return 'добавлено ' + out.length + ' из ' + f.radar.length;
}


function help_(chatType) {
  return 'Бот Тендерного радара.\n\n' +
    'Поиск (любые закупки: новые и завершённые, даже если их нет в радаре):\n' +
    '• /find <номер> — найти закупку по номеру, например: /find 32616562992\n' +
    '• /find <слова> — поиск по названию и заказчику, например: /find реклоузер Россети\n' +
    '• просто номер закупки — то же, что /find\n' +
    '  Ищу в радаре, в архиве завершённых и на площадках (ЕИС и остальные).\n\n' +
    'Пометки:\n' +
    '• <номер> <пометка> — например: 0373100000126000001 участвуем (то же: /tag <номер> <пометка>).\n' +
    '  Работает и для закупок, которых нет в радаре: найду на площадке и добавлю на сайт.\n' +
    '  Пометки: интересно, готовим заявку, отследить, участвуем, не подходит; «снять» — убрать.\n\n' +
    'Прочее:\n' +
    '• /status — когда был прогон, сколько закупок, какие площадки не ответили.\n' +
    '• Файл с номером закупки в подписи — сохраняется на Google Диск в папку закупки.\n' +
    '• Сам присылаю: протоколы по «Отследить» и «Участвуем», напоминания о сроке подачи, сообщения о сбоях.\n\n' +
    'Ответ обычно за 5–15 секунд (первая команда — до минуты). Работает в рабочей группе и в личных сообщениях участников группы.\n' +
    'Сайт: https://baapetroek.github.io/tender-radar/';
}
