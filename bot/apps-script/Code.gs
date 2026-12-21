/**
 * Тендерный радар — загрузчик скрипта Google (вставляется в редактор при первой установке и при изменении Code.gs).
 * Сам код бота лежит на GitHub (bot/apps-script/radar.gs) и загружается отсюда при каждом запуске
 * (с кэшем на 10 минут), поэтому изменения radar.gs приходят сами — вставлять заново нужно только новый Code.gs.
 * Функции для запуска вручную: setup (первый раз и после смены токенов), sheetSync (дописать таблицу сейчас),
 * konturRadarSync (закупки радара во вкладку «Журнал выгрузки» для сверки с Контуром).
 * Проверка кода: свойство скрипта RADAR_GS_SHA256 — SHA-256 утверждённого radar.gs (см. README, «Обновления скрипта»).
 */
var SRC_URL = 'https://raw.githubusercontent.com/baapetroek/tender-radar/main/bot/apps-script/radar.gs';

/** SHA-256 строки (UTF-8) в hex — как `sha256sum radar.gs`. */
function sha256Hex_(s) {
  var d = Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, s, Utilities.Charset.UTF_8), h = '';
  for (var i = 0; i < d.length; i++) { var b = (d[i] + 256) % 256; h += (b < 16 ? '0' : '') + b.toString(16); }
  return h;
}

/** Код бота с GitHub. Если в свойствах скрипта задан RADAR_GS_SHA256, выполняется только код с этим хешем:
 *  иначе — прежняя утверждённая версия из кэша (до 6 часов) и предупреждение в status.json. */
function load_() {
  var c = CacheService.getScriptCache();
  var want = (PropertiesService.getScriptProperties().getProperty('RADAR_GS_SHA256') || '').trim().toLowerCase();
  var ok = function (s) { return !!s && (!want || sha256Hex_(s) === want); };
  var src = c.get('radar_src'), warn = '';
  if (!ok(src)) {
    var fresh = null, err = '';
    try {
      var r = UrlFetchApp.fetch(SRC_URL + '?t=' + Date.now(), {muteHttpExceptions: true});
      if (r.getResponseCode() !== 200) throw new Error('HTTP ' + r.getResponseCode());
      fresh = r.getContentText();
    } catch (e) { err = String(e.message || e); }
    if (ok(fresh)) {
      src = fresh;
      c.put('radar_src', src, 600);        // 10 минут — потом проверяем обновления
      c.put('radar_src_last', src, 21600); // запас на 6 часов, если GitHub недоступен
    } else {
      var last = c.get('radar_src_last');
      if (!ok(last)) throw new Error(fresh ? 'Код radar.gs с GitHub не совпадает с утверждённым (RADAR_GS_SHA256), прежней версии в кэше нет — бот остановлен'
                                           : 'Не удалось загрузить код бота с GitHub: ' + err);
      src = last;
      if (fresh) {
        warn = 'код radar.gs с GitHub не совпадает с утверждённым (RADAR_GS_SHA256) — работает прежняя версия';
        c.put('radar_src', src, 600);          // GitHub не спрашиваем каждую минуту
        c.put('radar_src_last', src, 21600);   // и держим утверждённую версию
      }
    }
  }
  if (!want) warn = 'RADAR_GS_SHA256 не задан — код radar.gs выполняется без проверки хеша (переходный режим)';
  var m = new Function(src + '\nreturn {setup: setup, poll: poll, sheetSync: sheetSync, VERSION: VERSION,' +
    ' doPost: typeof doPost === "function" ? doPost : null, status: typeof status_ === "function" ? status_ : null,' +
    ' konturRadarSync: typeof konturRadarRun_ === "function" ? konturRadarRun_ : null};')();
  // Предупреждение — отдельным полем gsWarn в status.json (не LAST_ERROR), не чаще раза в час, без записи в свойства.
  if (warn) {
    if (!c.get('gs_warn_flag')) {
      c.put('gs_warn_flag', '1', 3600);
      c.put('gs_warn', warn, 21600);
      Logger.log('Загрузчик: ' + warn);
      try { if (m.status) m.status(true); } catch (e) { Logger.log('status.json: ' + (e.message || e)); }
    }
  } else if (c.get('gs_warn')) {
    c.remove('gs_warn');
    c.remove('gs_warn_flag');
  }
  return m;
}

function setup() {
  var m = load_();
  if (!m.konturRadarSync) Logger.log('Внимание: radar.gs без сверки — обновите RADAR_GS_SHA256 и повторите setup');
  m.setup({kontur: !!m.konturRadarSync});
  Logger.log('Загрузчик: код бота версии ' + m.VERSION + ' с GitHub, обновляется сам.');
}
function poll() { load_().poll(); }
function sheetSync() { load_().sheetSync(); }
// Сверка с Контур.Закупками: закупки радара во вкладку «Журнал выгрузки» (триггер 08:20 МСК ставит setup)
function konturRadarSync() {
  var m = load_();
  if (!m.konturRadarSync) throw new Error('Код radar.gs на GitHub ещё без сверки с Контуром');
  return m.konturRadarSync();
}
// Ретранслятор записей сайта (веб-приложение: «Развернуть» → «Новое развёртывание» → «Веб-приложение»,
// выполнять от имени: меня, доступ: все). Подробно — в шапке radar.gs.
function doPost(e) {
  var m = load_();
  if (!m.doPost) return ContentService.createTextOutput('{"ok":false,"error":"old"}').setMimeType(ContentService.MimeType.JSON);
  return m.doPost(e);
}

// Не вызывается: по этим строкам Google понимает, какие разрешения нужны коду, загружаемому с GitHub.
function permissions_() {
  UrlFetchApp.fetch(''); DriveApp.getFolderById(''); SpreadsheetApp.openById('');
  ScriptApp.newTrigger(''); PropertiesService.getScriptProperties(); CacheService.getScriptCache(); LockService.getScriptLock();
  ContentService.createTextOutput('');
}
