/**
 * Тендерный радар — загрузчик скрипта Google (вставляется в редактор ОДИН раз).
 * Сам код бота лежит на GitHub (bot/apps-script/radar.gs) и загружается отсюда при каждом запуске
 * (с кэшем на 10 минут), поэтому обновления приходят сами — вставлять новый код больше не нужно.
 * Функции для запуска вручную: setup (первый раз и после смены токенов), sheetSync (дописать таблицу сейчас).
 */
var SRC_URL = 'https://raw.githubusercontent.com/baapetroek/tender-radar/main/bot/apps-script/radar.gs';

function load_() {
  var c = CacheService.getScriptCache(), src = c.get('radar_src');
  if (!src) {
    try {
      var r = UrlFetchApp.fetch(SRC_URL + '?t=' + Date.now(), {muteHttpExceptions: true});
      if (r.getResponseCode() !== 200) throw new Error('HTTP ' + r.getResponseCode());
      src = r.getContentText();
      c.put('radar_src', src, 600);        // 10 минут — потом проверяем обновления
      c.put('radar_src_last', src, 21600); // запас на 6 часов, если GitHub недоступен
    } catch (e) {
      src = c.get('radar_src_last');
      if (!src) throw new Error('Не удалось загрузить код бота с GitHub: ' + (e.message || e));
    }
  }
  return new Function(src + '\nreturn {setup: setup, poll: poll, sheetSync: sheetSync, VERSION: VERSION};')();
}

function setup() { var m = load_(); m.setup(); Logger.log('Загрузчик: код бота версии ' + m.VERSION + ' с GitHub, обновляется сам.'); }
function poll() { load_().poll(); }
function sheetSync() { load_().sheetSync(); }

// Не вызывается: по этим строкам Google понимает, какие разрешения нужны коду, загружаемому с GitHub.
function permissions_() {
  UrlFetchApp.fetch(''); DriveApp.getFolderById(''); SpreadsheetApp.openById('');
  ScriptApp.newTrigger(''); PropertiesService.getScriptProperties(); CacheService.getScriptCache(); LockService.getScriptLock();
}
