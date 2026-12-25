/**
 * ヤナセ 休み希望（GAS版）サーバー側
 *
 * データはスプレッドシートの5つのシート（staff / events / requests / months / settings）に
 * 1行1件で保存する。画面（index.html）からは google.script.run で
 *   apiLoad(auth)                 … 全データの読み込み
 *   apiCall(action, payload, auth) … 書き込み（LockServiceで排他）→ 全データを返す
 * を呼ぶ。auth = { device: 端末ID, pin: 管理者暗証番号（任意）,
 *                 self: { id: スタッフID, pin: 本人の4桁暗証番号 } または { id, key: 専用URLの合言葉 }（任意）,
 *                 key: 専用URL（…/exec?k=合言葉）で開いたときの合言葉（任意） }
 *
 * 初回は エディタで setup() → importData() を1回ずつ実行する（README参照）。
 */

const APP_TITLE = 'ヤナセ 休み希望';

// バージョンはここ1か所で管理する（大きな変更 1.0→2.0／通常の修正 1.0→1.1／小さな直し 1.1→1.1.1）。
// 更新したら CHANGELOG.md にも書き、デプロイの説明欄にも同じ内容を1行で書く。
const APP_VERSION = '1.2';
const APP_UPDATED = '2026-12-25';

const SHEETS = {
  staff: ['id', 'name', 'role', 'order', 'days', 'weight', 'half', 'showFixed', 'at', 'pin', 'key'],
  events: ['id', 'date', 'end', 'title', 'kind', 'note'],
  requests: ['id', 'staff', 'date', 'level', 'status', 'time', 'note', 'by', 'at', 'help', 'helper'],
  months: ['id', 'locked', 'at'],
  settings: ['id', 'minStaff'],
};
// 文字列以外の列の型（それ以外はすべて文字列）
const TYPES = { order: 'num', weight: 'num', at: 'num', minStaff: 'num', days: 'json', showFixed: 'bool', locked: 'bool' };

const ROLES = ['経営者', '社員', 'パート'];
const LEVELS = ['x', 't', 'p', 'w']; // 'a'（確定の休み）は v1.1 で入力から外した。既存データは表示だけする
const HELPS = ['', 'ok', 'ng'];      // ×のときの出勤のお願い：まだ／OK（helper が代わりに出る）／ダメ（社員に報告済み）
const KINDS = ['event', 'mtg', 'off', 'other'];
const DEFAULT_MIN_STAFF = 3.5;

// ---------------------------------------------------------------- 画面

function doGet() {
  return HtmlService.createHtmlOutputFromFile('index')
    .setTitle(APP_TITLE)
    .addMetaTag('viewport', 'width=device-width, initial-scale=1')
    .setXFrameOptionsMode(HtmlService.XFrameOptionsMode.DEFAULT);
}

// ---------------------------------------------------------------- 初期設定（エディタから実行）

/** シートを用意する。スプレッドシートに紐づいたスクリプトならそのファイルに、そうでなければ新しく作る。 */
function setup() {
  const props = PropertiesService.getScriptProperties();
  let ss = null;
  const id = props.getProperty('SPREADSHEET_ID');
  if (id) ss = SpreadsheetApp.openById(id);
  if (!ss) ss = SpreadsheetApp.getActiveSpreadsheet();
  if (!ss) {
    ss = SpreadsheetApp.create(APP_TITLE + ' データ');
    props.setProperty('SPREADSHEET_ID', ss.getId());
  }
  Object.keys(SHEETS).forEach(name => {
    let sh = ss.getSheetByName(name);
    if (!sh) sh = ss.insertSheet(name);
    const cols = SHEETS[name];
    sh.getRange(1, 1, 1, cols.length).setValues([cols]).setFontWeight('bold');
    // 日付や数字が勝手に変換されないよう、全体を「書式なしテキスト」にする
    sh.getRange(1, 1, sh.getMaxRows(), cols.length).setNumberFormat('@');
    sh.setFrozenRows(1);
  });
  // 最初からある空のシート（シート1 / Sheet1）は消す
  ['シート1', 'Sheet1'].forEach(n => {
    const sh = ss.getSheetByName(n);
    if (sh && ss.getSheets().length > 1 && sh.getLastRow() === 0) ss.deleteSheet(sh);
  });
  if (!readTable_('settings').some(r => r.id === 'main')) {
    writeTable_('settings', [{ id: 'main', minStaff: DEFAULT_MIN_STAFF }]);
  }
  Logger.log('スプレッドシート: ' + ss.getUrl());
  if (!props.getProperty('ADMIN_PIN')) {
    Logger.log('管理者の暗証番号がまだありません。プロジェクトの設定 → スクリプト プロパティ に ADMIN_PIN を追加してください（複数人ならカンマ区切り）。');
  }
}

/** Claude版の data.json（Seed.gs の SEED_DATA）をシートに書き込む。データがすでにある場合は止まる。 */
function importData() {
  importData_(false);
}

/** すでにあるデータを消して data.json の内容で上書きする。 */
function importDataOverwrite() {
  importData_(true);
}

function importData_(overwrite) {
  if (typeof SEED_DATA === 'undefined') throw new Error('Seed.gs がありません。');
  if (!overwrite && (readTable_('staff').length || readTable_('requests').length)) {
    throw new Error('すでにデータがあります。上書きする場合は importDataOverwrite() を実行してください。');
  }
  const lock = LockService.getScriptLock();
  lock.waitLock(30000);
  try {
    writeTable_('staff', SEED_DATA.staff || []);
    writeTable_('events', SEED_DATA.events || []);
    writeTable_('requests', SEED_DATA.requests || []);
    writeTable_('months', SEED_DATA.months || []);
    const st = (SEED_DATA.settings || []).find(s => s.id === 'main');
    writeTable_('settings', [{ id: 'main', minStaff: (st && st.minStaff) || DEFAULT_MIN_STAFF }]);
    SpreadsheetApp.flush();
  } finally {
    lock.releaseLock();
  }
  Logger.log('取り込み完了: staff ' + (SEED_DATA.staff || []).length + '件 / events ' + (SEED_DATA.events || []).length +
    '件 / requests ' + (SEED_DATA.requests || []).length + '件 / months ' + (SEED_DATA.months || []).length + '件');
}

/** 今のデータを data.json と同じ形でログに出す（控え用）。 */
function exportData() {
  const d = {
    exported_at: Utilities.formatDate(new Date(), 'Asia/Tokyo', 'yyyy-MM-dd'),
    source: APP_TITLE + '（GAS版）',
    requests: readTable_('requests'),
    staff: readTable_('staff'),
    events: readTable_('events'),
    months: readTable_('months'),
    settings: readTable_('settings'),
  };
  const json = JSON.stringify(d, null, 1);
  Logger.log(json);
  return json;
}

// ---------------------------------------------------------------- 画面から呼ぶAPI

function apiLoad(auth) {
  auth = auth || {};
  const admin = isAdmin_(auth.pin);
  const d = loadAll_(admin, auth.self);
  // 専用URLで開いたとき：合言葉からその人を探して返す（画面はこれを本人として覚える）
  if (auth.key) {
    const s = readTable_('staff').find(x => x.key && x.key === String(auth.key));
    d.keyStaff = s ? s.id : '';
  }
  return d;
}

/** スタッフの本人確認（初回の名前＋暗証番号）。OKなら true、違えばエラー。 */
function apiVerifyStaff(id, pin) {
  if (!checkStaffPin_(id, pin)) throw new Error('暗証番号が違います。');
  return true;
}

function apiCall(action, payload, auth) {
  auth = auth || {};
  const h = HANDLERS[action];
  if (!h) throw new Error('不明な操作です。');
  const admin = isAdmin_(auth.pin);
  if (h.admin && !admin) throw new Error('管理者の暗証番号が必要です。');
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(15000)) throw new Error('混み合っています。少し待ってからもう一度お試しください。');
  try {
    const self = auth.self && checkSelf_(auth.self) ? String(auth.self.id) : '';
    h.fn(payload || {}, { admin: admin, self: self, device: String(auth.device || '').slice(0, 80) });
    SpreadsheetApp.flush();
  } finally {
    lock.releaseLock();
  }
  return loadAll_(admin, auth.self);
}

function loadAll_(admin, self) {
  const settings = readTable_('settings').find(s => s.id === 'main') || {};
  const staff = readTable_('staff');
  let selfOk = null; // 本人情報が送られてこなかったときは null（判定しない）
  if (self && self.id) { selfOk = false; try { selfOk = checkSelf_(self, staff); } catch (e) { selfOk = false; } }
  return {
    // 暗証番号そのものは送らず、設定済みかどうかだけ送る
    // 暗証番号・合言葉は送らない（合言葉は管理者にだけ、専用URLの一覧用に送る）
    staff: staff.map(s => {
      const o = Object.assign({}, s); o.hasPin = !!s.pin; o.hasKey = !!s.key;
      delete o.pin; if (!admin) delete o.key;
      return o;
    }),
    appUrl: admin ? appUrl_() : '',
    selfOk: selfOk,
    version: APP_VERSION,
    updated: APP_UPDATED,
    events: readTable_('events'),
    requests: readTable_('requests'),
    months: readTable_('months'),
    minStaff: settings.minStaff || DEFAULT_MIN_STAFF,
    admin: !!admin,
    now: Date.now(),
  };
}

/** 管理者の判定。スクリプト プロパティ ADMIN_PIN（カンマ区切りで複数可）と一致すれば管理者。 */
function isAdmin_(pin) {
  pin = String(pin || '').trim();
  if (!pin) return false;
  const cache = CacheService.getScriptCache();
  const fails = +(cache.get('pinfail') || 0);
  if (fails >= 10) throw new Error('暗証番号の間違いが続いたため、10分ほど管理者ログインを止めています。');
  const pins = String(PropertiesService.getScriptProperties().getProperty('ADMIN_PIN') || '')
    .split(',').map(s => s.trim()).filter(Boolean);
  if (pins.indexOf(pin) >= 0) return true;
  cache.put('pinfail', String(fails + 1), 600);
  return false;
}

/** 本人の確認：専用URLの合言葉か、4桁の暗証番号のどちらかが合えばOK。 */
function checkSelf_(self, staff) {
  if (!self || !self.id) return false;
  if (self.key) {
    const s = (staff || readTable_('staff')).find(x => x.id === String(self.id));
    return !!(s && s.key && s.key === String(self.key));
  }
  return checkStaffPin_(self.id, self.pin, staff);
}

/** 専用URLの元になる本番のURL。スクリプト プロパティ APP_URL があればそれ（…/exec）を使う。 */
function appUrl_() {
  const p = PropertiesService.getScriptProperties().getProperty('APP_URL');
  if (p) return p;
  try { return ScriptApp.getService().getUrl() || ''; } catch (e) { return ''; }
}

function newKey_() {
  return (Utilities.getUuid() + Utilities.getUuid()).replace(/-/g, '').slice(0, 40);
}

/** スタッフ本人の暗証番号（4桁）を照合する。10回続けて間違えるとそのスタッフは10分止める。 */
function checkStaffPin_(id, pin, staff) {
  id = String(id || ''); pin = String(pin || '').trim();
  if (!id || !pin) return false;
  const cache = CacheService.getScriptCache();
  const key = 'sfail_' + id;
  const fails = +(cache.get(key) || 0);
  if (fails >= 10) throw new Error('暗証番号の間違いが続いたため、10分ほど止めています。');
  const s = (staff || readTable_('staff')).find(x => x.id === id);
  if (s && s.pin && String(s.pin) === pin) return true;
  cache.put(key, String(fails + 1), 600);
  return false;
}

// ---------------------------------------------------------------- 操作

const HANDLERS = {
  addRequest: { fn: addRequest_ },
  deleteRequest: { fn: deleteRequest_ },
  updateHelp: { fn: updateHelp_ },
  flipRequest: { admin: true, fn: flipRequest_ },
  saveEvent: { admin: true, fn: saveEvent_ },
  deleteEvent: { admin: true, fn: deleteEvent_ },
  lockMonth: { admin: true, fn: lockMonth_ },
  unlockMonth: { admin: true, fn: unlockMonth_ },
  setMinStaff: { admin: true, fn: setMinStaff_ },
  addStaff: { admin: true, fn: addStaff_ },
  updateStaff: { admin: true, fn: updateStaff_ },
  deleteStaff: { admin: true, fn: deleteStaff_ },
  makeKey: { admin: true, fn: makeKey_ },
};

function addRequest_(p, ctx) {
  const staff = readTable_('staff');
  const s = staff.find(x => x.id === p.staff);
  if (!s) throw new Error('名前を選んでください。');
  if (!ctx.admin && ctx.self !== s.id) throw new Error('本人確認ができていません。名前と暗証番号を入れ直してください。');
  const date = String(p.date || '');
  if (!isDate_(date)) throw new Error('日付が正しくありません。');
  const level = String(p.level || '');
  if (LEVELS.indexOf(level) < 0) throw new Error('希望の種類が正しくありません。');
  const mk = date.slice(0, 7);
  const lk = isLocked_(mk);
  if (lk && !ctx.admin) throw new Error('この月のシフトは確定済みです。変更は管理者に相談してください。');
  const wd = weekday_(date);
  if (wd === 2) throw new Error('火曜日は定休日です。');
  const off = readTable_('events').find(e => e.kind === 'off' && e.date <= date && date <= (e.end || e.date));
  if (off) throw new Error('この日は臨時休業（' + off.title + '）です。');
  const time = String(p.time || '').trim().slice(0, 12);
  if (level === 'w' && baseDays_(s).indexOf(wd) >= 0) throw new Error('この日はもともと出勤日です。');
  if (level === 'p' && !time) throw new Error('いない時間を入れてください（例：17時〜外出）。');
  const reqs = readTable_('requests');
  if (reqs.some(r => r.date === date && r.staff === s.id)) throw new Error('この日はすでに入っています。');
  const status = ctx.admin && lk && level !== 'p' && level !== 'w' ? 'ok' : 'pending';
  const help = level === 'x' ? cleanHelp_(p.help, p.helper, s.id, staff) : { help: '', helper: '' };
  reqs.push({
    id: Utilities.getUuid(),
    staff: s.id,
    date: date,
    level: level,
    status: status,
    time: level === 'p' || level === 'w' ? time : '',
    note: String(p.note || '').trim().slice(0, 80),
    by: ctx.admin && ctx.self !== s.id ? 'admin' : s.id,
    at: Date.now(),
    help: help.help,
    helper: help.helper,
  });
  writeTable_('requests', reqs);
}

function deleteRequest_(p, ctx) {
  const reqs = readTable_('requests');
  const r = reqs.find(x => x.id === p.id);
  if (!r) return; // すでに消えている
  if (!ctx.admin) {
    if (isLocked_(r.date.slice(0, 7))) throw new Error('この月のシフトは確定済みです。取消は管理者に相談してください。');
    if (!ctx.self || r.staff !== ctx.self) throw new Error('取消できるのは本人か管理者だけです。');
  }
  writeTable_('requests', reqs.filter(x => x.id !== r.id));
}

/** ×の「出勤のお願い」の状態を変える（本人か管理者）。確定済みの月でも変えられる。 */
function updateHelp_(p, ctx) {
  const reqs = readTable_('requests');
  const r = reqs.find(x => x.id === p.id);
  if (!r) throw new Error('希望が見つかりません。');
  if (r.level !== 'x') throw new Error('出勤のお願いは×のときだけです。');
  if (!ctx.admin && (!ctx.self || r.staff !== ctx.self)) throw new Error('変更できるのは本人か管理者だけです。');
  const h = cleanHelp_(p.help, p.helper, r.staff, readTable_('staff'));
  r.help = h.help; r.helper = h.helper;
  writeTable_('requests', reqs);
}

function cleanHelp_(help, helper, staffId, staff) {
  help = String(help || '');
  if (HELPS.indexOf(help) < 0) help = '';
  helper = String(helper || '');
  if (help !== 'ok') return { help: help, helper: '' };
  if (!helper || helper === staffId || !staff.some(x => x.id === helper)) throw new Error('代わりに出る人を選んでください。');
  return { help: 'ok', helper: helper };
}

function flipRequest_(p) {
  const reqs = readTable_('requests');
  const r = reqs.find(x => x.id === p.id);
  if (!r || r.level !== 't') return;
  r.status = r.status === 'no' ? 'ok' : 'no';
  writeTable_('requests', reqs);
}

function saveEvent_(p) {
  const title = String(p.title || '').trim().slice(0, 20);
  const date = String(p.date || '');
  const end = String(p.end || date);
  if (!title) throw new Error('予定の名前を入れてください。');
  if (!isDate_(date)) throw new Error('開始日を正しく入れてください。');
  if (!isDate_(end)) throw new Error('終了日を正しく入れてください。');
  if (end < date) throw new Error('終了日は開始日より後にしてください。');
  const data = {
    title: title,
    kind: KINDS.indexOf(p.kind) >= 0 ? p.kind : 'event',
    date: date,
    end: end,
    note: String(p.note || '').trim().slice(0, 60),
  };
  const events = readTable_('events');
  const e = p.id && events.find(x => x.id === p.id);
  if (e) Object.assign(e, data);
  else events.push(Object.assign({ id: newId_() }, data));
  writeTable_('events', events);
}

function deleteEvent_(p) {
  writeTable_('events', readTable_('events').filter(x => x.id !== p.id));
}

/** 月の確定。decisions = { △のid: 'ok'(休み) | 'no'(出勤) }。×はすべて確定休み。 */
function lockMonth_(p) {
  const mk = String(p.mk || '');
  if (!/^\d{4}-\d{2}$/.test(mk)) throw new Error('月が正しくありません。');
  const dec = p.decisions || {};
  const reqs = readTable_('requests');
  reqs.forEach(r => {
    if (r.date.slice(0, 7) !== mk) return;
    if (r.level === 'x') r.status = 'ok';
    if (r.level === 't') r.status = dec[r.id] === 'no' ? 'no' : 'ok';
  });
  writeTable_('requests', reqs);
  setMonth_(mk, true);
}

function unlockMonth_(p) {
  const mk = String(p.mk || '');
  if (!/^\d{4}-\d{2}$/.test(mk)) throw new Error('月が正しくありません。');
  const reqs = readTable_('requests');
  reqs.forEach(r => {
    if (r.date.slice(0, 7) === mk && (r.level === 'x' || r.level === 't')) r.status = 'pending';
  });
  writeTable_('requests', reqs);
  setMonth_(mk, false);
}

function setMonth_(mk, locked) {
  const months = readTable_('months');
  const m = months.find(x => x.id === mk);
  if (m) { m.locked = locked; m.at = Date.now(); }
  else months.push({ id: mk, locked: locked, at: Date.now() });
  writeTable_('months', months);
}

function setMinStaff_(p) {
  const v = Math.max(1, Math.min(20, Math.round((+p.v || 3) * 2) / 2));
  const rows = readTable_('settings').filter(x => x.id !== 'main');
  rows.push({ id: 'main', minStaff: v });
  writeTable_('settings', rows);
}

function addStaff_(p) {
  const name = String(p.name || '').trim().slice(0, 12);
  if (!name) throw new Error('名前を入れてください。');
  const staff = readTable_('staff');
  const order = staff.reduce((m, x) => Math.max(m, x.order || 0), 0) + 1;
  staff.push({ id: newId_(), name: name, role: ROLES.indexOf(p.role) >= 0 ? p.role : '社員', order: order, at: Date.now() });
  writeTable_('staff', staff);
}

function updateStaff_(p) {
  const staff = readTable_('staff');
  const s = staff.find(x => x.id === p.id);
  if (!s) throw new Error('スタッフが見つかりません。');
  const v = p.value;
  switch (p.field) {
    case 'role': if (ROLES.indexOf(v) < 0) throw new Error('区分が正しくありません。'); s.role = v; break;
    case 'weight': s.weight = +v === 0.5 ? 0.5 : 1; break;
    case 'showFixed': s.showFixed = !!v; break;
    case 'half': s.half = String(v || '').trim().slice(0, 40); break;
    case 'pin':
      if (v !== '' && !/^\d{4}$/.test(String(v))) throw new Error('暗証番号は4桁の数字にしてください。');
      s.pin = String(v);
      break;
    case 'days':
      if (!Array.isArray(v)) throw new Error('曜日が正しくありません。');
      s.days = v.map(Number).filter(n => n >= 0 && n <= 6).filter((n, i, a) => a.indexOf(n) === i).sort();
      break;
    default: throw new Error('変更できない項目です。');
  }
  writeTable_('staff', staff);
}

/** 専用URLの合言葉を作る（作り直すと古いURLは使えなくなる）。 */
function makeKey_(p) {
  const staff = readTable_('staff');
  const s = staff.find(x => x.id === p.id);
  if (!s) throw new Error('スタッフが見つかりません。');
  s.key = newKey_();
  writeTable_('staff', staff);
}

function deleteStaff_(p) {
  writeTable_('staff', readTable_('staff').filter(x => x.id !== p.id));
}

// ---------------------------------------------------------------- ヘルパー

function isLocked_(mk) {
  const m = readTable_('months').find(x => x.id === mk);
  return !!(m && m.locked);
}

function baseDays_(s) {
  return Array.isArray(s.days) ? s.days : (s.role === 'パート' ? [] : [0, 1, 3, 4, 5, 6]);
}

function isDate_(k) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(k)) return false;
  const d = new Date(+k.slice(0, 4), +k.slice(5, 7) - 1, +k.slice(8, 10));
  return d.getMonth() + 1 === +k.slice(5, 7) && d.getDate() === +k.slice(8, 10);
}

function weekday_(k) {
  return new Date(+k.slice(0, 4), +k.slice(5, 7) - 1, +k.slice(8, 10)).getDay();
}

function newId_() {
  return Date.now() + '-' + Math.random().toString(36).slice(2);
}

function sheet_(name) {
  const props = PropertiesService.getScriptProperties();
  const id = props.getProperty('SPREADSHEET_ID');
  const ss = id ? SpreadsheetApp.openById(id) : SpreadsheetApp.getActiveSpreadsheet();
  if (!ss) throw new Error('スプレッドシートが未設定です。エディタで setup() を実行してください。');
  const sh = ss.getSheetByName(name);
  if (!sh) throw new Error('シート「' + name + '」がありません。エディタで setup() を実行してください。');
  return sh;
}

/** シートを読み、1行を1オブジェクトにする。空欄の項目は入れない（既定値は画面側で補う）。 */
function readTable_(name) {
  const cols = SHEETS[name];
  const sh = sheet_(name);
  const last = sh.getLastRow();
  if (last < 2) return [];
  return sh.getRange(2, 1, last - 1, cols.length).getDisplayValues()
    .filter(row => row[0] !== '')
    .map(row => {
      const o = {};
      cols.forEach((c, i) => {
        const v = row[i];
        if (v === '') return;
        const t = TYPES[c];
        if (t === 'num') o[c] = Number(v);
        else if (t === 'bool') o[c] = String(v).toUpperCase() === 'TRUE';
        else if (t === 'json') { try { o[c] = JSON.parse(v); } catch (e) { o[c] = String(v).split(',').map(Number); } }
        else o[c] = v;
      });
      return o;
    });
}

/** テーブル全体を書き直す（件数が少ないので、これが一番単純で確実）。 */
function writeTable_(name, rows) {
  const cols = SHEETS[name];
  const sh = sheet_(name);
  // 列を増やしたとき（v1.1 で pin・help・helper を追加）も見出しがそろうように、毎回1行目を書く
  sh.getRange(1, 1, 1, cols.length).setNumberFormat('@').setValues([cols]);
  const last = sh.getLastRow();
  if (last >= 2) sh.getRange(2, 1, last - 1, cols.length).clearContent();
  if (!rows.length) return;
  const values = rows.map(o => cols.map(c => {
    const v = o[c];
    if (v === undefined || v === null) return '';
    if (TYPES[c] === 'json') return JSON.stringify(v);
    if (TYPES[c] === 'bool') return v ? 'TRUE' : 'FALSE';
    return String(v);
  }));
  sh.getRange(2, 1, values.length, cols.length).setNumberFormat('@').setValues(values);
}
