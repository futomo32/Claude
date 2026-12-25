// ローカル動作確認：GASのサービスを模擬して Code.gs を動かし、Playwright で index.html を操作する。
// 使い方: node test/run.js   （src/Seed.gs があれば実データ、なければ小さな見本データで試す）
const fs = require('fs'), path = require('path'), vm = require('vm');
const { chromium } = require('playwright');
const SRC = path.join(__dirname, '../src'), OUT = path.join(__dirname, 'out');
fs.mkdirSync(OUT, { recursive: true });

// ---- GAS の模擬 ----
function makeGas() {
  const sheets = {};
  const props = { ADMIN_PIN: '1234,5678', APP_URL: 'https://script.google.com/macros/s/PROD/exec' };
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
  code += '\n;this.__api={setup,importData,apiLoad,apiCall,apiVerifyStaff,exportData,readTable_};';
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

  // サーバー側の規則（v1.1：本人の4桁暗証番号）
  const staff0 = seed.staff[0], staff1 = seed.staff[1];
  const tryCall = (a, p, auth) => { try { g.api.apiCall(a, p, auth); return null; } catch (e) { return e.message; } };
  const ADM = { device: 'adm', pin: '1234' };
  ok(tryCall('updateStaff', { id: staff0.id, field: 'pin', value: '1111' }, ADM) === null, '管理者がスタッフの暗証番号を設定できる');
  ok(tryCall('updateStaff', { id: staff1.id, field: 'pin', value: '0222' }, ADM) === null, '0で始まる暗証番号も設定できる');
  ok(/4桁/.test(tryCall('updateStaff', { id: staff1.id, field: 'pin', value: '12' }, ADM) || ''), '4桁以外は止まる');
  const L = g.api.apiLoad({});
  ok(L.staff.every(s => !('pin' in s)) && L.staff.find(s => s.id === staff0.id).hasPin, '暗証番号そのものは画面に送らない');
  ok(L.version === '1.2', 'バージョンが返る');
  g.cache = g.cache || {};
  ok(g.api.apiVerifyStaff(staff1.id, '0222') === true, '本人確認できる（0222）');
  let vt = false; try { g.api.apiVerifyStaff(staff1.id, '0000'); } catch (e) { vt = /違います/.test(e.message); } ok(vt, '暗証番号違いは本人確認できない');
  const S0 = { device: 'd1', self: { id: staff0.id, pin: '1111' } }, S1 = { device: 'd2', self: { id: staff1.id, pin: '0222' } };
  ok(/本人確認/.test(tryCall('addRequest', { staff: staff0.id, date: '2027-02-03', level: 'x' }, { device: 'd1' }) || ''), '本人確認なしでは入れられない');
  ok(/本人確認/.test(tryCall('addRequest', { staff: staff0.id, date: '2027-02-03', level: 'x' }, S1) || ''), '他人の名前では入れられない');
  ok(/火曜/.test(tryCall('addRequest', { staff: staff0.id, date: '2027-02-02', level: 'x' }, S0) || ''), '火曜は入れられない');
  ok(/種類/.test(tryCall('addRequest', { staff: staff0.id, date: '2027-02-03', level: 'a' }, ADM) || ''), '確定の休み（a）はもう入れられない');
  ok(/代わり/.test(tryCall('addRequest', { staff: staff0.id, date: '2027-02-03', level: 'x', help: 'ok' }, S0) || ''), 'OKなのに代わりの人なしは止まる');
  ok(tryCall('addRequest', { staff: staff0.id, date: '2027-02-03', level: 'x', help: 'ok', helper: staff1.id }, S0) === null, '本人が×＋出勤のお願いOKを入れられる');
  ok(/すでに/.test(tryCall('addRequest', { staff: staff0.id, date: '2027-02-03', level: 't' }, S0) || ''), '同じ日・同じ人の2件目は止まる');
  const r0 = g.api.apiLoad({}).requests.find(r => r.date === '2027-02-03');
  ok(r0.help === 'ok' && r0.helper === staff1.id, '出勤のお願いが保存される');
  ok(/本人/.test(tryCall('updateHelp', { id: r0.id, help: 'ng' }, S1) || ''), '他人は出勤のお願いを変えられない');
  ok(tryCall('updateHelp', { id: r0.id, help: 'ng' }, S0) === null, '本人は出勤のお願いを変えられる');
  ok(/本人/.test(tryCall('deleteRequest', { id: r0.id }, S1) || ''), '他人は取消できない');
  ok(/本人/.test(tryCall('deleteRequest', { id: r0.id }, { device: 'd1', self: { id: staff0.id, pin: '9999' } }) || ''), '暗証番号が違うと取消できない');
  ok(tryCall('deleteRequest', { id: r0.id }, S0) === null, '本人は取消できる');
  Object.keys(g.cache).forEach(k => delete g.cache[k]);

  // ---- 画面 ----
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1100, height: 1400 } });
  const errors = [], dialogs = [];
  page.on('pageerror', e => errors.push(e.message));
  page.on('dialog', d => { dialogs.push(d.message()); d.accept(); });
  const bridge = async page => {
  await page.exposeFunction('__gas', (fn, args) => {
    try { return { ok: JSON.parse(JSON.stringify(g.api[fn](...args))) }; } catch (e) { return { err: e.message }; }
  });
  await page.addInitScript(() => {
    const mk = () => { let s = () => {}, f = () => {}; const r = new Proxy({}, { get(_, k) {
      if (k === 'withSuccessHandler') return h => (s = h, r);
      if (k === 'withFailureHandler') return h => (f = h, r);
      return (...a) => window.__gas(k, a).then(x => x.err ? f(new Error(x.err)) : s(x.ok));
    } }); return r; };
    const q = new URLSearchParams(location.search), parameter = {}; q.forEach((v, k) => parameter[k] = v);
    window.google = { script: { get run() { return mk(); }, url: { getLocation: cb => setTimeout(() => cb({ parameter }), 0) } } };
  });
  };
  await bridge(page);
  await page.goto('file://' + path.join(SRC, 'index.html'));
  await page.waitForFunction(() => /^v1\.2/.test(document.querySelector('#ver').textContent));
  ok(true, 'バージョン表示：' + await page.textContent('#ver'));
  ok(/次の締め切り：\d+月分 /.test(await page.textContent('#deadline')), '締め切りの1行：' + await page.textContent('#deadline'));
  ok(await page.$('.legend') === null, '凡例を消した');
  const goto = async label => { for (let i = 0; i < 24 && (await page.textContent('#mon')) !== label; i++) await page.click((await page.textContent('#mon')) < label ? '#next' : '#prev'); };
  await goto('2026年12月');
  ok(await page.$$eval('#cal .chip.ok', a => a.filter(c => /[×△]$/.test(c.textContent)).length) > 0, '確定した休みも×・△のまま塗りつぶし');
  ok(await page.$$eval('#cal .chip:not(.fx)', a => a.every(c => !/休$/.test(c.textContent) || /社長/.test(c.textContent))), '「休」になっているのは以前の確定休み（a）だけ');
  ok(await page.$$eval('.pc.warn', a => a.length) === 0, '赤い背景（社員の重なり）なし');
  await page.screenshot({ path: path.join(OUT, 'staff-dec.png'), fullPage: true });

  // ① 固休は「名前の1文字目＋固」
  ok(await page.$$eval('#cal .chip.fx', a => a.length > 0 && a.every(c => /^.固$/.test(c.textContent))), '固休の札が「三固」の形：' + await page.textContent('#cal .chip.fx'));
  // ② 日付の画面：本人確認していなくても、その日の全員の状況が見られる
  await page.click('.pc.l0[data-d="2026-12-12"]');
  ok(!(await page.isHidden('#sheet')) && await page.isHidden('#idSheet'), '本人確認なしでも日付の画面が開く（見るだけ）');
  ok(!(await page.isHidden('#viewOnly')) && await page.isHidden('#form'), '見るだけのときは入力欄を出さない');
  const rows = await page.$$eval('#sList li.sr', a => a.map(li => li.textContent));
  ok(rows.length === seed.staff.length, `全員の状況が出る（${rows.length}人）：` + rows.join(' | '));
  ok(/出勤予定.*人/.test(await page.textContent('#sList li.hd')), '一番上に出勤予定の人数：' + await page.textContent('#sList li.hd'));
  ok(await page.$$eval('#sList li.sr .sn', a => a.map(x => x.textContent).join(',')) === seed.staff.slice().sort((a, b) => a.order - b.order).map(s => s.name).join(','), 'スタッフ登録の順に並ぶ');
  ok(rows.some(r => /確定/.test(r)), '確定済みかどうかが分かる');
  await page.click('#close');
  await page.click('.pc.l0[data-d="2026-12-06"]');
  ok(/耳つぼ.*パートさん出勤/.test(await page.textContent('#sList')), '会社の予定とコメントが出る');
  await page.click('#close');

  // 本人確認 → 1月に×（出勤のお願いOK）→ 取消
  await goto('2027年1月');
  await page.click('.pc.l0[data-d="2027-01-14"]');
  await page.click('#viewOnly [data-switch]');
  ok(!(await page.isHidden('#idSheet')), '「名前と暗証番号を入れる」で本人確認が出る');
  await page.selectOption('#idName', staff0.id); await page.fill('#idPin', '0000'); await page.click('#idOk');
  await page.waitForFunction(() => document.querySelector('#idMsg').textContent);
  ok(/違います/.test(await page.textContent('#idMsg')), '暗証番号違いは本人確認できない（画面）');
  await page.fill('#idPin', '1111'); await page.click('#idOk');
  await page.waitForFunction(() => document.querySelector('#idSheet').hidden && !document.querySelector('#form').hidden);
  ok(/さんとして入力中/.test(await page.textContent('#nameSelf')) && await page.isHidden('#nameAdmin'), '名前は本人に固定（選ぶ欄なし）');
  ok(!(await page.isHidden('#helpBox')), '×を選ぶと出勤のお願い欄が出る');
  await page.check('input[name=hp][value=ok]');
  await page.selectOption('#fHelper', staff1.id);
  await page.click('#send');
  await page.waitForFunction(() => document.querySelector('#sheet').hidden);
  ok(await page.$('[data-d="2027-01-14"] .hm.ok') !== null, 'カレンダーの×の横に「✓名前」');
  ok(await page.$('[data-d="2027-01-14"] .chip.pd') !== null, '未確定は太い枠線');
  await page.click('.pc.l0[data-d="2027-01-14"]');
  await page.selectOption('#sList [data-help]', 'ng');
  await page.waitForFunction(() => document.querySelector('[data-d="2027-01-14"] .hm.ng'));
  ok(true, 'あとから出勤のお願いを「ダメ」にでき「!」が出る');
  await page.click('#sList [data-del]');
  await page.waitForSelector('#cf:not([hidden])');
  const cfm = await page.textContent('#cfMsg');
  ok(/^1\/14 .+さんの × を取り消しますか？$/.test(cfm), '取消の確認（画面の中）：' + cfm);
  await page.click('#cfNo');
  ok(await page.$('#sList [data-del]') !== null, '「やめる」なら消えない');
  await page.click('#sList [data-del]');
  await page.click('#cfYes');
  await page.waitForFunction(() => !document.querySelector('#sList [data-del]'));
  ok(true, '「取り消す」で消える');
  await page.click('#close');
  // 他人の希望には取消ボタンなし
  g.api.apiCall('addRequest', { staff: staff1.id, date: '2027-01-21', level: 't' }, S1);
  await page.click('#reload'); await page.waitForTimeout(200);
  await page.click('.pc.l0[data-d="2027-01-21"]');
  ok(await page.$('#sList [data-del]') === null, '他人の希望には取消ボタンがない');
  ok(await page.$('input[name=lv][value=a]') === null, '「確定の休みを入れる」がない');
  await page.click('#close');
  // 切り替え
  await page.click('#who [data-switch]');
  ok(!(await page.isHidden('#idSheet')), '「別の人に切り替え」で本人確認が出る');
  await page.click('#idClose');

  // 管理者ログイン
  await page.click('#adminSum');
  await page.fill('#pinIn', '9999'); await page.click('#pinBtn');
  await page.waitForFunction(() => document.querySelector('#pinMsg').textContent);
  ok(/違います/.test(await page.textContent('#pinMsg')), '暗証番号違いはログインできない');
  await page.fill('#pinIn', '5678'); await page.click('#pinBtn');
  await page.waitForFunction(() => !document.querySelector('#staffBox').hidden);
  ok(true, '2つ目の暗証番号でも管理者になれる');
  // 管理者は名前を選べて、他人の希望も取り消せる
  await page.click('.pc.l0[data-d="2027-01-21"]');
  ok(!(await page.isHidden('#nameAdmin')), '管理者は名前を選べる');
  ok(await page.$('#sList [data-del]') !== null, '管理者は他人の希望も取り消せる');
  await page.selectOption('#fName', { index: 3 });
  await page.check('input[name=lv][value=t]');
  await page.click('#send');
  await page.waitForFunction(() => document.querySelector('#sheet').hidden);

  // 予定の追加
  await page.fill('#eTitle', '初売り');
  await page.click('#eStart input.y');
  await page.keyboard.type('20270125');
  ok(await page.evaluate(() => [...document.querySelectorAll('#eEnd input')].map(i => i.value).join('/')) === '2027/1/25', '開始日を入れると終了日が自動で合う');
  await page.click('#eSave');
  await page.waitForFunction(() => document.querySelector('#eMsg').textContent);
  ok(/保存しました/.test(await page.textContent('#eMsg')), '会社の予定を保存できる');

  // 確定：△の片方を出勤に
  await page.click('#lockBtn');
  const nrv = await page.$$eval('#rList [data-rv]', a => a.length);
  ok(nrv === 4, `確定画面に△が2件出る（${nrv / 2}件）`);
  await page.click('#rList [data-v="no"]');
  await page.click('#rOk');
  await page.waitForFunction(() => document.querySelector('#rev').hidden);
  ok(/確定済み/.test(await page.textContent('#lockBar')), '月を確定できる');
  ok(await page.$('.chip.no') !== null, '出勤にした△は「出△」');
  ok(await page.$$eval('#cal .chip.ok', a => a.some(c => /△$/.test(c.textContent))), '休みにした△は塗りつぶしの△');
  await page.screenshot({ path: path.join(OUT, 'admin-jan.png'), fullPage: true });
  await page.click('#lockBtn');
  await page.waitForFunction(() => /まだ確定/.test(document.querySelector('#lockBar').textContent));
  ok(true, '確定を解除できる');

  // スタッフ登録と暗証番号
  await page.fill('#sName', 'テスト'); await page.click('#sAdd');
  await page.waitForFunction(() => /テスト/.test(document.querySelector('#staffList').textContent));
  ok(true, 'スタッフを追加できる');
  await page.fill('#staffList .srow:last-child [data-pin]', '4321');
  await page.press('#staffList .srow:last-child [data-pin]', 'Tab');
  await page.waitForFunction(() => /暗証番号を設定しました/.test(document.querySelector('#status').textContent));
  ok(/設定済み/.test(await page.getAttribute('#staffList .srow:last-child [data-pin]', 'placeholder')), 'スタッフ登録で暗証番号を設定できる（画面には出ない）');
  // ③ 専用URL：作る → コピー → 作り直す
  await page.click('#staffList .srow:last-child [data-mkkey]');
  await page.waitForSelector('#staffList .srow:last-child [data-url]');
  const u1 = await page.inputValue('#staffList .srow:last-child [data-url]');
  ok(/^https:\/\/script\.google\.com\/macros\/s\/PROD\/exec\?k=[0-9a-f]{40}$/.test(u1), '専用URLが作られる：' + u1.slice(0, 60) + '…');
  await page.click('#staffList .srow:last-child [data-copy]');
  await page.waitForFunction(() => /コピー/.test(document.querySelector('#status').textContent));
  ok(true, 'コピーボタン：' + await page.textContent('#status'));
  await page.click('#staffList .srow:last-child [data-again]');
  await page.click('#cfYes');
  await page.waitForFunction(u => document.querySelector('#staffList .srow:last-child [data-url]').value !== u, u1);
  ok(true, 'URLを作り直すと合言葉が変わる');
  await page.click('#staffList .srow:last-child [data-delstaff]');
  await page.click('#cfYes');
  await page.waitForFunction(() => !/テスト/.test(document.querySelector('#staffList').textContent));
  ok(true, 'スタッフを削除できる');

  // スマホ幅
  await page.setViewportSize({ width: 390, height: 844 });
  await goto('2026年12月');
  await page.click('#adminSum');
  await page.click('#pinOut');
  ok(await page.$('#staffBox[hidden]') !== null, '管理者をやめると管理画面が消える');
  ok(/さんとして入力中/.test(await page.textContent('#who')), '管理者ログインの前後で本人の記憶が消えない');
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: path.join(OUT, 'phone-dec.png'), fullPage: false });

  // ③ 専用URLで開くと、その人として自動で入る（名前・暗証番号なし）。作り直すと古いURLは使えない
  g.api.apiCall('makeKey', { id: staff1.id }, ADM);
  const key1 = g.api.readTable_('staff').find(s => s.id === staff1.id).key;
  const p2 = await browser.newPage({ viewport: { width: 390, height: 844 } });
  p2.on('pageerror', e => errors.push(e.message));
  await bridge(p2);
  await p2.goto('file://' + path.join(SRC, 'index.html') + '?k=' + key1);
  await p2.waitForFunction(() => /さんとして入力中/.test(document.querySelector('#who').textContent));
  ok(new RegExp(staff1.name + 'さんとして入力中（専用URL）').test(await p2.textContent('#who')), '専用URLで自動ログイン：' + await p2.textContent('#who'));
  await p2.click('#next'); await p2.click('#next');
  const d2 = await p2.$eval('.pc.l0[data-d$="-10"]', b => b.dataset.d);
  await p2.click(`.pc.l0[data-d="${d2}"]`);
  ok(await p2.isHidden('#viewOnly') && !(await p2.isHidden('#form')), '専用URLならすぐ入力できる');
  await p2.check('input[name=lv][value=t]'); await p2.click('#send');
  await p2.waitForFunction(() => document.querySelector('#sheet').hidden);
  ok(g.api.readTable_('requests').some(r => r.staff === staff1.id && r.date === d2), '専用URLで希望を出せる');
  g.api.apiCall('makeKey', { id: staff1.id }, ADM);
  await p2.reload();
  await p2.waitForFunction(() => /使えなくなっています|やり直して/.test(document.querySelector('#status').textContent));
  ok(!/さんとして入力中/.test(await p2.textContent('#who')), '作り直した後の古いURLでは入れない：' + await p2.textContent('#status'));
  await p2.screenshot({ path: path.join(OUT, 'phone-key.png') });
  // 見るだけの日付画面（スマホ）
  for (let i = 0; i < 24 && (await p2.textContent('#mon')) !== '2026年12月'; i++) await p2.click((await p2.textContent('#mon')) < '2026年12月' ? '#next' : '#prev');
  await p2.click('.pc.l0[data-d="2026-12-12"]');
  await p2.screenshot({ path: path.join(OUT, 'phone-day.png') });
  ok(dialogs.length === 0, 'ブラウザ標準の確認画面（confirm）を使っていない');
  ok(errors.length === 0, 'ページのエラーなし' + (errors.length ? '：' + errors.join(' / ') : ''));
  await browser.close();
  console.log(fails.length ? `\n${fails.length}件 NG` : '\nすべてOK');
  process.exit(fails.length ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
