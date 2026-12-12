// data/data.json（Claude版の書き出し）から src/Seed.gs を作る
// 使い方: node tools/make-seed.js
const fs = require('fs'), path = require('path');
const root = path.join(__dirname, '..');
const d = JSON.parse(fs.readFileSync(path.join(root, 'data/data.json'), 'utf8'));
const out = `/**
 * Claude版から移行するデータ（data/data.json から tools/make-seed.js で自動生成）。
 * importData() で1回だけシートに書き込む。移行が終わったらこのファイルは消してもよい。
 */
const SEED_DATA = ${JSON.stringify({ staff: d.staff, events: d.events, requests: d.requests, months: d.months, settings: d.settings }, null, 1)};
`;
fs.writeFileSync(path.join(root, 'src/Seed.gs'), out);
console.log('src/Seed.gs: staff', d.staff.length, 'events', d.events.length, 'requests', d.requests.length);
