/**
 * Тендерный радар — связь сервера с Telegram через Google Apps Script.
 * Сервер в России не может обращаться к api.telegram.org, а Google может.
 * Сервер отправляет сюда запросы (с ключом), скрипт пересылает их в Telegram;
 * сообщения из группы скрипт собирает раз в минуту, сервер забирает их отсюда.
 *
 * Настройка (подробно — в bot/apps-script/README.md):
 *  1) Свойства скрипта: TG_TOKEN = токен бота от @BotFather.
 *  2) Запустить функцию setup — в журнале появится ключ для сервера.
 *  3) Развернуть как веб-приложение: «Выполнять от моего имени», доступ «Все».
 */
var VERSION = '1';
var P = PropertiesService.getScriptProperties();
var KEEP = 300; // сколько последних сообщений хранить для сервера
var ALLOWED = ['getMe', 'sendMessage', 'editMessageText', 'deleteMessage', 'getChat', 'getChatMember',
  'setMyCommands', 'getFile', 'sendChatAction', 'answerCallbackQuery'];

function token_() {
  var raw = P.getProperty('TG_TOKEN') || '';
  var m = raw.match(/[0-9]{6,12}:[A-Za-z0-9_-]{30,}/);
  if (!m) throw new Error('В свойствах скрипта нет TG_TOKEN (или это не токен вида 1234567890:AAH...)');
  return m[0];
}

function tg_(method, params) {
  var r = UrlFetchApp.fetch('https://api.telegram.org/bot' + token_() + '/' + method, {
    method: 'post', contentType: 'application/json', payload: JSON.stringify(params || {}), muteHttpExceptions: true
  });
  try { return JSON.parse(r.getContentText()); }
  catch (e) { return {ok: false, description: 'HTTP ' + r.getResponseCode()}; }
}

/** Один раз вручную: проверка токена, ключ для сервера, ежеминутный сбор сообщений. */
function setup() {
  var me = tg_('getMe');
  if (!me.ok) throw new Error('Telegram не принял токен: ' + me.description + '. Скопируйте токен из @BotFather ещё раз в TG_TOKEN.');
  tg_('deleteWebhook', {drop_pending_updates: false});
  if (!P.getProperty('RELAY_KEY')) {
    P.setProperty('RELAY_KEY', (Utilities.getUuid() + Utilities.getUuid()).replace(/-/g, ''));
  }
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === 'poll') ScriptApp.deleteTrigger(t);
  });
  ScriptApp.newTrigger('poll').timeBased().everyMinutes(1).create();
  poll();
  Logger.log('Бот @' + me.result.username + ' подключён.');
  if (!me.result.can_read_all_group_messages) {
    Logger.log('Внимание: у бота включён privacy mode. В @BotFather: /setprivacy → @' + me.result.username +
      ' → Disable, потом удалите бота из группы и добавьте снова.');
  }
  Logger.log('Ключ для сервера (скопируйте целиком): ' + P.getProperty('RELAY_KEY'));
  Logger.log('Теперь: «Развертывание» → «Новое развертывание» → «Веб-приложение».');
}

function short_(u) {
  var m = u.message || u.edited_message || u.channel_post || u.my_chat_member || u.callback_query || {};
  var msg = u.callback_query ? (u.callback_query.message || {}) : m;
  var chat = msg.chat || m.chat || {};
  var from = m.from || {};
  var x = {id: u.update_id, chat: {id: m.migrate_to_chat_id || chat.id, type: chat.type, title: chat.title || ''},
    from: [from.first_name, from.last_name].filter(Boolean).join(' ') || from.username || '',
    date: m.date || msg.date || 0, text: (m.text || m.caption || (u.callback_query && u.callback_query.data) || '').slice(0, 1000)};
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

function queue_() {
  return JSON.parse(CacheService.getScriptCache().get('queue') || P.getProperty('QUEUE') || '[]');
}

function saveQueue_(q) {
  q = q.slice(-KEEP);
  var s = JSON.stringify(q);
  while (s.length > 90000 && q.length) { q = q.slice(Math.ceil(q.length / 4)); s = JSON.stringify(q); }
  CacheService.getScriptCache().put('queue', s, 21600);
  // в свойствах — короткая копия (лимит 9 КБ) на случай очистки кеша
  while (s.length > 8500 && q.length) { q = q.slice(Math.ceil(q.length / 4)); s = JSON.stringify(q); }
  P.setProperty('QUEUE', s);
}

/** Раз в минуту (триггер): забрать новые сообщения из Telegram. */
function poll() {
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(20000)) return;
  try {
    var offset = Number(P.getProperty('OFFSET') || 0);
    var r = tg_('getUpdates', {offset: offset, timeout: 0, allowed_updates: ['message', 'edited_message', 'channel_post', 'my_chat_member', 'callback_query']});
    if (!r.ok || !r.result.length) return;
    var q = queue_();
    r.result.forEach(function (u) { q.push(short_(u)); offset = u.update_id + 1; });
    saveQueue_(q);
    P.setProperty('OFFSET', String(offset));
  } finally { lock.releaseLock(); }
}

function out_(o) {
  return ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON);
}

function doGet() {
  return ContentService.createTextOutput('Тендерный радар: связь с Telegram работает (версия ' + VERSION + ')');
}

/** Запросы сервера: {key, op, ...}. */
function doPost(e) {
  var b;
  try { b = JSON.parse(e.postData.contents); } catch (x) { return out_({ok: false, description: 'bad json'}); }
  var key = P.getProperty('RELAY_KEY');
  if (!key || b.key !== key) return out_({ok: false, description: 'неверный ключ'});
  try {
    if (b.op === 'ping') return out_({ok: true, version: VERSION, me: tg_('getMe')});
    if (b.op === 'updates') {
      poll();
      var after = Number(b.after || 0);
      return out_({ok: true, result: queue_().filter(function (x) { return x.id > after; })});
    }
    if (b.op === 'call') {
      if (ALLOWED.indexOf(b.method) < 0) return out_({ok: false, description: 'метод не разрешён: ' + b.method});
      return out_(tg_(b.method, b.params));
    }
    if (b.op === 'sendDocument') {
      var blob = Utilities.newBlob(Utilities.base64Decode(b.b64), b.mime || 'application/octet-stream', b.filename || 'file');
      var form = {document: blob};
      Object.keys(b.params || {}).forEach(function (k) { form[k] = String(b.params[k]); });
      var r = UrlFetchApp.fetch('https://api.telegram.org/bot' + token_() + '/sendDocument', {method: 'post', payload: form, muteHttpExceptions: true});
      return out_(JSON.parse(r.getContentText()));
    }
    if (b.op === 'getFileContent') {
      var f = tg_('getFile', {file_id: b.file_id});
      if (!f.ok) return out_(f);
      var data = UrlFetchApp.fetch('https://api.telegram.org/file/bot' + token_() + '/' + f.result.file_path).getContent();
      return out_({ok: true, path: f.result.file_path, b64: Utilities.base64Encode(data)});
    }
    return out_({ok: false, description: 'неизвестная операция'});
  } catch (x) {
    return out_({ok: false, description: String(x.message || x)});
  }
}
