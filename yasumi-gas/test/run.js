// ローカル動作確認：GASのサービスを模擬して Code.gs を動かし、Playwright で index.html を操作する。
// 使い方: node test/run.js   （src/Seed.gs があれば実データ、なければ小さな見本データで試す）
const fs = require('fs'), path = require('path'), vm = require('vm');
const { chromium } = require('playwright');
const SRC = path.join(__dirname, '../src'), OUT = path.join(__dirname, 'out');
fs.mkdirSync(OUT, { recursive: true });

// ---- GAS の模擬 ----
function makeGas() {
  const sheets = {};
  const props = { ADMIN_PIN: '1234,5678' };
  const cache = {};
  const mkSheet = name => {
    const data = []; // 2次元配列（文字列）
    const sh = {
      name,
      getLastRow: () => { let n = data.length; while (n && data[n - 1].every(v => v === '')) n--; return n; },
      getMaxRows: () => 1000,
      setFrozenRows() {},
      getRange(r, c, nr, nc) {
        const rng = {
          setValues(v) { v.forEach((row, i) => { data[r - 1 + i] = data[r - 1 + i] || []; row.forEach((x, j) => data[r - 1 + i][c - 1 + j] = String(x)); }); return rng; },
          getDisplayValues() { const o = []; for (let i = 0; i < nr; i++) { const row = []; for (let j = 0; j < nc; j++) row.push(((data[r - 1 + i] || [])[c - 1 + j]) ?? ''); o.push(row); } return o; },
          clearContent() { for (let i = 0; i < nr; i++) for (let j = 0; j < nc; j++) if (data[r - 1 + i]) data[r - 1 + i][c - 1 + j] = ''; return rng; },
          setNumberFormat() { return rng; }, setFontWeight() { return rng; },
        };
        return rng;
      },
      _data: data,
    };
    return sh;
  };
  const ss = {
    getSheetByName: n => sheets[n] || null,
    insertSheet: n => (sheets[n] = mkSheet(n)),
    getSheets: () => Object.values(sheets), deleteSheet() {}, getUrl: () => 'mock://ss', getId: () => 'mock',
  };
  const ctx = {
    console, Logger: { log: m => console.log('  [Logger]', String(m).slice(0, 200)) },
    SpreadsheetApp: { getActiveSpreadsheet: () => ss, openById: () => ss, create: () => ss, flush() {} },
    PropertiesService: { getScriptProperties: () => ({ getProperty: k => props[k] ?? null, setProperty: (k, v) => props[k] = v }) },
    CacheService: { getScriptCache: () => ({ get: k => cache[k] ?? null, put: (k, v) => cache[k] = v }) },
    LockService: { getScriptLock: () => ({ tryLock: () => true, waitLock() {}, releaseLock() {} }) },
    Utilities: { getUuid: () => require('crypto').randomUUID(), formatDate: d => d.toISOString().slice(0, 10) },
    HtmlService: {},
  };
  vm.createContext(ctx);
  let code = fs.readFileSync(path.join(SRC, 'Code.gs'), 'utf8');
  const seedPath = path.join(SRC, 'Seed.gs');
  code += '\n' + (fs.existsSync(seedPath) ? fs.readFileSync(seedPath, 'utf8') : `const SEED_DATA=${JSON.stringify(sampleSeed())};`);
  // const はコンテキストに出ないので、関数を明示的に出す
  code += '\n;this.__api={setup,importData,apiLoad,apiCall,exportData,readTable_};';
  vm.runInContext(code, ctx);
  return { api: ctx.__api, sheets, cache };
}
function sampleSeed() {
  return {
    staff: [
      { id: 's1', name: '店長', role: '経営者', order: 1, half: '日曜、10日、月末' },
      { id: 's2', name: '社員A', role: '社員', order: 2 },
      { id: 's3', name: '社員B', role: '社員', order: 3 },
      { id: 's4', name: 'パートA', role: 'パート', order: 4, days: [3, 5, 6], weight: 0.5 },
    ],
    events: [{ id: 'e1', date: '2026-12-23', end: '2026-12-23', kind: 'mtg', title: '全体ミーティング' }],
    requests: [{ id: 'r1', staff: 's2', date: '2026-12-04', level: 'x', status: 'pending', by: 'other', at: 1 }],
    months: [], settings: [{ id: 'main', minStaff: 3.5 }],
  };
}

(async () => {
  const fails = [];
  const ok = (c, m) => { console.log((c ? '  OK  ' : '  NG  ') + m); if (!c) fails.push(m); };
  const g = makeGas();
  g.api.setup();
  g.api.importData();
  const seed = JSON.parse(JSON.stringify(g.api.apiLoad({})));
  console.log(`取り込み: staff ${seed.staff.length} / events ${seed.events.length} / requests ${seed.requests.length} / months ${seed.months.length} / minStaff ${seed.minStaff}`);
  // 型が戻っているか
  const anyDays = seed.staff.find(s => s.days);
  ok(!anyDays || Array.isArray(anyDays.days), 'days が配列で読める');
  ok(seed.requests.every(r => /^\d{4}-\d{2}-\d{2}$/.test(r.date)), '日付が文字列のまま');
  ok(typeof seed.minStaff === 'number', 'minStaff が数値');
  let threw = false; try { g.api.importData(); } catch (e) { threw = true; } ok(threw, '2回目の importData は止まる');

  // サーバー側の規則
  const staff0 = seed.staff[0];
  const tryCall = (a, p, auth) => { try { g.api.apiCall(a, p, auth); return null; } catch (e) { return e.message; } };
  ok(/火曜/.test(tryCall('addRequest', { staff: staff0.id, date: '2027-02-02', level: 'x' }, { device: 'd1' }) || ''), '火曜は入れられない');
  ok(/管理者/.test(tryCall('addStaff', { name: 'x' }, { device: 'd1', pin: '0000' }) || ''), '暗証番号違いは管理者操作できない');
  ok(/確定の休み/.test(tryCall('addRequest', { staff: staff0.id, date: '2027-02-03', level: 'a' }, { device: 'd1' }) || ''), '確定休みは管理者のみ');
  ok(tryCall('addRequest', { staff: staff0.id, date: '2027-02-03', level: 'x' }, { device: 'd1' }) === null, 'スタッフが×を入れられる');
  ok(/すでに/.test(tryCall('addRequest', { staff: staff0.id, date: '2027-02-03', level: 't' }, { device: 'd1' }) || ''), '同じ日・同じ人の2件目は止まる');
  const rid = g.api.apiLoad({}).requests.find(r => r.date === '2027-02-03').id;
  ok(/本人/.test(tryCall('deleteRequest', { id: rid }, { device: 'd2' }) || ''), '他人の端末からは取消できない');
  ok(tryCall('deleteRequest', { id: rid }, { device: 'd1' }) === null, '本人の端末から取消できる');
  g.cache.pinfail = '0';

  // ---- 画面 ----
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1100, height: 1400 } });
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  page.on('dialog', d => d.accept());
  await page.exposeFunction('__gas', (fn, args) => {
    try { return { ok: JSON.parse(JSON.stringify(g.api[fn](...args))) }; } catch (e) { return { err: e.message }; }
  });
  await page.addInitScript(() => {
    const mk = () => { let s = () => {}, f = () => {}; const r = new Proxy({}, { get(_, k) {
      if (k === 'withSuccessHandler') return h => (s = h, r);
      if (k === 'withFailureHandler') return h => (f = h, r);
      return (...a) => window.__gas(k, a).then(x => x.err ? f(new Error(x.err)) : s(x.ok));
    } }); return r; };
    window.google = { script: { get run() { return mk(); } } };
    Date.now = (n => () => n)(new Date('2026-12-12T10:00:00+09:00').getTime());
  });
  await page.goto('file://' + path.join(SRC, 'index.html'));
  await page.waitForFunction(() => document.querySelector('#status').textContent !== '読み込み中…');
  // 12月へ
  const goto = async label => { for (let i = 0; i < 24 && (await page.textContent('#mon')) !== label; i++) await page.click((await page.textContent('#mon')) < label ? '#next' : '#prev'); };
  await goto('2026年12月');
  const chips = await page.$$eval('#cal .chip', a => a.length);
  ok(chips > 0, `カレンダーに希望が表示される（${chips}個）`);
  await page.screenshot({ path: path.join(OUT, 'staff-dec.png'), fullPage: true });

  // スタッフとして1月に×を入れて取り消す
  await goto('2027年1月');
  await page.click('.pc.l0[data-d="2027-01-14"]');
  await page.selectOption('#fName', { index: 1 });
  await page.click('#send');
  await page.waitForFunction(() => document.querySelector('#sheet').hidden);
  ok(await page.$('.pc.l2[data-d="2027-01-14"] .chip.x, .pc.l3[data-d="2027-01-14"] .chip.x, .pc.l4[data-d="2027-01-14"] .chip.x') !== null, '×を出すとカレンダーに出る');
  await page.click('.pc.l0[data-d="2027-01-14"]');
  ok(await page.$('#sList [data-del]') !== null, '自分の希望には取消ボタンがある');
  await page.click('#sList [data-del]');
  await page.waitForFunction(() => !document.querySelector('#sList [data-del]'));
  await page.click('#close');
  // 部分休み（時間なし）はエラー
  await page.click('.pc.l0[data-d="2027-01-15"]');
  await page.selectOption('#fName', { index: 1 });
  await page.check('input[name=lv][value=p]');
  await page.click('#send');
  ok(/時間/.test(await page.textContent('#msg')), '一部いない＋時間なしは止まる');
  await page.click('#close');

  // 管理者ログイン
  await page.click('#adminSum');
  await page.fill('#pinIn', '9999'); await page.click('#pinBtn');
  await page.waitForFunction(() => document.querySelector('#pinMsg').textContent);
  ok(/違います/.test(await page.textContent('#pinMsg')), '暗証番号違いはログインできない');
  await page.fill('#pinIn', '5678'); await page.click('#pinBtn');
  await page.waitForFunction(() => !document.querySelector('#staffBox').hidden);
  ok(true, '2つ目の暗証番号でも管理者になれる');

  // 予定の追加（自動カーソル移動・終了日の追従）
  await page.fill('#eTitle', '初売り');
  await page.click('#eStart input.y');
  await page.keyboard.type('20270125');
  ok(await page.evaluate(() => [...document.querySelectorAll('#eEnd input')].map(i => i.value).join('/')) === '2027/1/25', '開始日を入れると終了日が自動で合う');
  await page.click('#eSave');
  await page.waitForFunction(() => document.querySelector('#eMsg').textContent);
  ok(/保存しました/.test(await page.textContent('#eMsg')), '会社の予定を保存できる');

  // 1月に△を入れて確定 → 出勤にする
  await page.click('.pc.l0[data-d="2027-01-16"]');
  await page.selectOption('#fName', { index: 3 });
  await page.check('input[name=lv][value=t]');
  await page.click('#send');
  await page.waitForFunction(() => document.querySelector('#sheet').hidden);
  await page.click('#lockBtn');
  ok(await page.$$eval('#rList [data-rv]', a => a.length) === 2, '確定画面に△が1件出る');
  await page.click('#rList [data-v="no"]');
  await page.click('#rOk');
  await page.waitForFunction(() => document.querySelector('#rev').hidden);
  ok(/確定済み/.test(await page.textContent('#lockBar')), '月を確定できる');
  ok(await page.$('.chip.t.no') !== null, '出勤にした△は「出△」');
  await page.screenshot({ path: path.join(OUT, 'admin-jan.png'), fullPage: true });
  // 解除
  await page.click('#lockBtn');
  await page.waitForFunction(() => /まだ確定/.test(document.querySelector('#lockBar').textContent));
  ok(true, '確定を解除できる');

  // スタッフ登録
  await page.fill('#sName', 'テスト'); await page.click('#sAdd');
  await page.waitForFunction(() => /テスト/.test(document.querySelector('#staffList').textContent));
  ok(true, 'スタッフを追加できる');
  await page.click('#staffList .srow:last-child [data-wk][data-i="3"]');
  await page.waitForFunction(() => document.querySelector('#staffList .srow:last-child [data-i="3"]').classList.contains('on') === false);
  ok(true, '出勤曜日を切り替えられる');
  await page.click('#staffList .srow:last-child [data-delstaff]');
  await page.waitForFunction(() => !/テスト/.test(document.querySelector('#staffList').textContent));
  ok(true, 'スタッフを削除できる');

  // スマホ幅
  await page.setViewportSize({ width: 390, height: 844 });
  await goto('2026年12月');
  await page.click('#adminSum');
  await page.click('#pinOut');
  ok(await page.$('#staffBox[hidden]') !== null, '管理者をやめると管理画面が消える');
  await page.screenshot({ path: path.join(OUT, 'phone-dec.png'), fullPage: false });

  ok(errors.length === 0, 'ページのエラーなし' + (errors.length ? '：' + errors.join(' / ') : ''));
  await browser.close();
  console.log(fails.length ? `\n${fails.length}件 NG` : '\nすべてOK');
  process.exit(fails.length ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
