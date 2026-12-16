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
 * Один раз запустить функцию setup. Подробно — bot/apps-script/README.md.
 */
var VERSION = '3';
var P = PropertiesService.getScriptProperties();
var KEEP = 300;            // сколько последних сообщений хранить в in/queue.json
var HEARTBEAT_MIN = 60;    // как часто обновлять status.json без событий
var FILES_FOLDER = '1sftW9XUMe8TAqlAN3NzbxFEZcVecspEY'; // Tender-Radar/05_Файлы закупок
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

/** Один раз вручную: проверить токены, записать status.json, включить запуск раз в минуту. */
function setup() {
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
  P.setProperty('BOT', JSON.stringify({username: me.result.username, privacy: !me.result.can_read_all_group_messages}));
  status_(true);
  poll();
  Logger.log('Бот @' + me.result.username + ' подключён, репозиторий ' + repo_() + ' и папка файлов на Диске доступны (версия ' + VERSION + ').');
  if (!me.result.can_read_all_group_messages) {
    Logger.log('Внимание: у бота включён privacy mode. В @BotFather: /setprivacy → @' + me.result.username +
      ' → Disable, потом удалите бота из группы и добавьте снова.');
  }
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
    lastError: P.getProperty('LAST_ERROR') || '', lastErrorAt: P.getProperty('LAST_ERROR_AT') || ''};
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
function inbound_() {
  var offset = Number(P.getProperty('OFFSET') || 0);
  var r = tg_('getUpdates', {offset: offset, timeout: 0,
    allowed_updates: ['message', 'edited_message', 'channel_post', 'my_chat_member', 'callback_query']});
  if (!r.ok) throw new Error('Telegram getUpdates: ' + r.description);
  if (!r.result.length) return;
  var q = [], cur = gh_('get', 'in/queue.json', null, true);
  if (cur.getResponseCode() === 200) { try { q = JSON.parse(cur.getContentText()); } catch (e) { q = []; } }
  var fresh = r.result.map(short_);
  fresh.forEach(function (x) { q.push(x); offset = x.id + 1; });
  ghPut_('in/queue.json', JSON.stringify(q.slice(-KEEP)), 'Сообщения из Telegram');
  P.setProperty('OFFSET', String(offset));
  fresh.forEach(function (x) {
    if (!x.file) return;
    var m = (x.text || '').match(/[0-9A-Za-zА-Яа-я][0-9A-Za-zА-Яа-я_.\-]*\d{4,}[0-9A-Za-zА-Яа-я_.\-]*/);
    if (!m) return; // без номера в подписи файл не сохраняем
    try { saveFile_(x, m[0]); } catch (e) { status_(false, 'файл ' + x.file.name + ': ' + (e.message || e)); }
  });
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

/** Раз в минуту (триггер). */
function poll() {
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(30000)) return;
  try {
    try { inbound_(); } catch (e) { status_(false, e.message || e); }
    try { outbound_(); } catch (e) { status_(false, e.message || e); }
    status_(false);
  } finally { lock.releaseLock(); }
}
