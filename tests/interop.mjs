// PC(Python) ↔ 휴대폰(WebCrypto) 상호 운용 테스트. 가상 자료만 사용한다.
// 실행: npm test   (Python 3 + cryptography + qrcode 필요)
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';
import * as P from '../web/proto.js';
import { BUILTIN_FEES } from '../web/fees-data.js';
import * as F from '../web/field.js';
import { countedFrom, deriveStop, labelsUnchecked, needsFeeNotice, feeExtra, applyReduction } from '../web/fees.js';
import { loadedSince } from '../web/final-unload.js';
import { tilesForBbox, isAllowedMapUrl, bboxAround, prefetchTiles, DONGGU_BBOX } from '../web/map.js';
import * as NAV from '../web/nav.js';
import * as J from '../web/juso.js';

const require = createRequire(import.meta.url);
const jsQR = require('jsqr');
const { PNG } = require('pngjs');

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const WORK = process.env.DG_TEST_DIR || mkdtempSync(join(tmpdir(), 'dg-'));
const env = { ...process.env, DG_STATE: join(WORK, 'state'), DG_OUT: join(WORK, 'out'), DG_DB_KEY: process.env.DG_DB_KEY || 'test-db-key-not-for-production' };
const py = (...args) => execFileSync('python3', [join(ROOT, 'pc', 'pc_tool.py'), ...args], { env, encoding: 'utf8' });
const pyExpectFail = (...args) => {
  try { py(...args); } catch (e) { return (e.stdout || '') + (e.stderr || ''); }
  throw new Error('실패해야 하는 명령이 성공함: ' + args.join(' '));
};
const pyEval = (code) => execFileSync('python3', ['-c', code], { env, cwd: join(ROOT, 'pc'), encoding: 'utf8' }).trim();

let passed = 0;
const isGenStr = (x) => typeof x === 'string' && /^[0-9a-f]{8}$/.test(x);
const ok = (cond, name) => { if (!cond) throw new Error('실패: ' + name); passed++; console.log('  ✓', name); };
const throwsCode = async (fn, code, name) => {
  try { await fn(); } catch (e) { return ok(e.code === code, `${name} → ${code} (받은 값 ${e.code})`); }
  throw new Error('실패: ' + name + ' 에서 오류가 나지 않음');
};

console.log('작업 폴더:', WORK);

// 1) PC 초기화와 기기 등록 --------------------------------------------------
py('init');
const reg = P.parseRegistration(pyEval('import pc_tool; print(pc_tool.registration_text())'));
const dev = await P.generateDeviceKeys();
const deviceId = P.randomBytes(16);
const kexRaw = await P.exportRaw(dev.kex.publicKey);
const signRaw = await P.exportRaw(dev.sign.publicKey);
const code = await P.deviceCode(deviceId, kexRaw, signRaw);
const regOut0 = py('register-device', code);
const fp = await P.fingerprint(reg.pcSignPub, reg.pcKexPub, deviceId, kexRaw, signRaw);
ok(regOut0.includes(fp) && fp.length === 9 && regOut0.includes('--confirm'), `기기 등록: 양쪽 9자리 지문 일치, 확인 전에는 사용 대기 (${fp})`);
const fakeKex = (await P.generateDeviceKeys()).kex;
ok((await P.fingerprint(reg.pcSignPub, await P.exportRaw(fakeKex.publicKey), deviceId, kexRaw, signRaw)) !== fp, '등록 QR의 키 합의 키만 바꿔치기해도 지문이 달라짐');
const regOut = execFileSync('python3', [join(ROOT, 'tests', 'approve_fixture_phone.py'), WORK, code], { env, encoding: 'utf8' });
ok(regOut.includes('사용 시작'), '지문 대조와 관리자 2단계 승인 뒤 사용 시작');
const pcSignPub = await P.importEcdsaPub(reg.pcSignPub);
const pcKexPub = await P.importEcdhPub(reg.pcKexPub);

// 2) 목록 묶음 수신 ----------------------------------------------------------
const devShort = P.uuidStr(deviceId).slice(0, 8);
const mk = py('make-bundle', '--device', devShort, '--count', '20', '--date', '2026-11-03');
const short = mk.match(/묶음 ([0-9a-f]{8})/)[1];
const frames = JSON.parse(readFileSync(join(WORK, 'out', `bundle_${short}.frames.json`), 'utf8'));
console.log('  ·', mk.split('\n')[0]);

// 섞기 + 중복 + 다른 묶음 조각 혼입
const col = new P.Collector();
const foreign = P.splitFrames(P.randomBytes(900), P.randomBytes(16), 700);
const order = [...frames, frames[0], frames[1], foreign[0]].sort(() => Math.random() - 0.5);
let key;
for (const f of order) { const r = col.add(f); if (r.total === frames.length) key = r.key; }
ok(Object.keys(col.bundles).length === 2, '다른 묶음 조각은 별도 수집함으로 분리');
ok(col.complete(key), '중복 조각을 무시하고 전체 조각 수집 완료');

const envBytes = col.assemble(key);
const opened = await P.openEnvelope(envBytes, pcSignPub, dev.kex.privateKey, deviceId);
ok(opened.payload.schema === 'dg.daylist/2', '압축 형식 v2로 전송');
opened.payload = P.expandDaylist(opened.payload, BUILTIN_FEES);
const s0 = opened.payload.stops[0];
ok(opened.payload.stops.length === 20, '접수 20건 복원');
ok(/^010/.test(s0.phone) && s0.name.length >= 2 && s0.address.includes('동구'), `이름·연락처(앞자리 0)·주소 복원 (${s0.name}, ${s0.phone})`);
const longAddr = opened.payload.stops.find((s) => s.address.length > 40);
ok(!!longAddr, `긴 한글 주소 복원 (${longAddr.address.length}자)`);
py('confirm-receipt', short, opened.receipt);
ok(py('status').includes('수신 확인'), `수신 확인 코드 대조 성공 (${opened.receipt})`);
ok(pyExpectFail('confirm-receipt', short, 'AAAAAAAA').includes('맞지 않습니다'), '틀린 수신 확인 코드는 거부');

// 3) 실패 처리 --------------------------------------------------------------
const c2 = new P.Collector();
frames.slice(1).forEach((f) => c2.add(f));
const k2 = Object.keys(c2.bundles)[0];
ok(c2.missing(k2).join() === '0', '누락 조각 번호 표시 (0번)');
await throwsCode(() => c2.assemble(k2), 'QR_INCOMPLETE', '조각 누락 시 조합 거부');

const tampered = envBytes.slice(); tampered[200] ^= 1;
await throwsCode(() => P.openEnvelope(tampered, pcSignPub, dev.kex.privateKey, deviceId), 'AUTH_FAIL', '암호문 1바이트 변조');
const badHead = envBytes.slice(); badHead[40] ^= 1;
await throwsCode(() => P.openEnvelope(badHead, pcSignPub, dev.kex.privateKey, deviceId), 'AUTH_FAIL', '헤더(배정 버전) 변조');
await throwsCode(() => P.openEnvelope(envBytes, pcSignPub, dev.kex.privateKey, P.randomBytes(16)), 'WRONG_DEVICE', '다른 기기용 목록');
const other = await P.generateDeviceKeys();
const notPc = await P.importEcdsaPub(signRaw);
await throwsCode(() => P.openEnvelope(envBytes, notPc, dev.kex.privateKey, deviceId), 'AUTH_FAIL', 'PC가 아닌 서명자');
await throwsCode(() => P.openEnvelope(envBytes, pcSignPub, other.kex.privateKey, deviceId), 'AUTH_FAIL', '다른 기기 키로 복호화 시도');
const brokenFrame = frames[2].slice(0, 60) + (frames[2][60] === 'A' ? 'B' : 'A') + frames[2].slice(61);
let rejected = false; try { new P.Collector().add(brokenFrame); } catch (e) { rejected = ['QR_CORRUPT', 'QR_BAD_ENCODING'].includes(e.code); }
ok(rejected, '손상 조각 CRC로 즉시 폐기');

// 4) 결과 파일 → PC 가져오기 -------------------------------------------------
const st = opened.payload.stops[0], line = st.items[0];
let seq = 0;
const ev = (kind, body) => ({ event_id: crypto.randomUUID(), seq: ++seq, request_id: st.request_id, assign_ver: opened.payload.assign_ver, kind, body });
const result = {
  schema: 'dg.result/1', work_date: opened.payload.work_date,
  events: [
    ev('CONTACT', { result: 'REACHED' }),
    ev('ITEM_RESULT', { line_id: line.line_id, line_kind: 'RECEIVED', qty_confirmed: line.qty, qty_collected: line.qty - 1, reason: 'NOT_PUT_OUT' }),
  ],
  photos: [],
};
const rhead = { btype: P.TYPE_RESULT, bundleId: P.randomBytes(16), deviceId, assignVer: opened.payload.assign_ver, dataVer: 1, signerKeyId: await P.keyId(signRaw) };
const sealed = await P.seal(result, rhead, pcKexPub, dev.sign.privateKey);
const file = join(WORK, 'result.dgr');
writeFileSync(file, sealed.bytes);
const imp1 = py('import-result', file);
ok(imp1.includes('"applied": 2') && imp1.includes(sealed.receipt), `결과 2건 반영, 보관 종료 확인 코드 일치 (${sealed.receipt})`);
ok(py('import-result', file).includes('이미 가져온 파일'), '같은 파일 재가져오기 → 변경 없음');
// 같은 이벤트를 새 파일로 다시 보낸 경우
const resend = await P.seal(result, { ...rhead, bundleId: P.randomBytes(16) }, pcKexPub, dev.sign.privateKey);
writeFileSync(file + '2', resend.bytes);
ok(py('import-result', file + '2').includes('"skipped_duplicate": 2'), '같은 이벤트 재전송 → 중복 건너뜀');
const badRes = sealed.bytes.slice(); badRes[120] ^= 1;
writeFileSync(file + '3', badRes);
ok(pyExpectFail('import-result', file + '3').includes('검증 실패'), '변조된 결과 파일 거부');

// 5) QR 이미지 인식 (Python qrcode → jsQR) ----------------------------------
const pngPath = join(WORK, 'f0.png');
pyEval(`import pc_tool,base64,json;u,_=pc_tool.qr_png_data_uri(json.load(open(${JSON.stringify(join(WORK, 'out', `bundle_${short}.frames.json`))}))[0],'M');open(${JSON.stringify(pngPath)},'wb').write(base64.b64decode(u.split(',')[1]))`);
const png = PNG.sync.read(readFileSync(pngPath));
const qr = jsQR(new Uint8ClampedArray(png.data), png.width, png.height);
ok(qr && qr.data === frames[0], `QR 이미지 인식 결과가 원래 조각과 일치 (${frames[0].length}자)`);

// 개정 수수료표 전달: PC가 승인한 확정 단가가 휴대폰 목록에 실려 온다
const marble = BUILTIN_FEES.rows.find((r) => r.status === 'REVIEW');
const ex = P.expandDaylist({ schema: 'dg.daylist/2', work_date: '2026-11-03', crew: 'x', assign_ver: 1, fee: BUILTIN_FEES.version_id + '-r1', fb: BUILTIN_FEES.version_id,
  fo: { [marble.id]: 15000 }, fe: '2026-11-02', s: [{ q: 1, i: 'AAAAAAAAAAAAAAAAAAAAAA', r: 'R', v: 1, n: 'n', p: '010', a: 'a', it: [['AAAAAAAAAAAAAAAAAAAAAA', marble.id, 1, { ps: 'C', pp: 15000 }]] }] }, BUILTIN_FEES);
ok(ex.fee_table.base_version === BUILTIN_FEES.version_id && ex.fee_table.overrides[marble.id] === 15000 && ex.stops[0].items[0].price_status === 'CONFIRMED' && ex.stops[0].items[0].amount === 15000,
  '개정 버전 목록: 내장 원문 표 + 확정 단가로 확장');


// 6) v0.10: 지점의 행정동 "d" (선택, 하위 호환) -----------------------------
const dongJson = pyEval(`import json, dgproto as P, sample_data as SD
from dgpc import service as S
p = SD.make_daylist(3, '2026-11-03', 1)
p['stops'][0]['dong'] = '충장동'; p['stops'][1]['dong'] = '계림동'; p['stops'][2].pop('dong', None)
c = P.compact_daylist(p, S.FEE_ROWS)
o = SD.make_daylist(2, '2026-11-03', 1)
for x in o['stops']: x.pop('dong', None)  # v0.9 이전 PC가 만든 목록(동 없음)
old = P.compact_daylist(o, S.FEE_ROWS)
print(json.dumps({'c': c, 'old': old, 'py': [s.get('dong') for s in P.expand_daylist(c, S.FEE_ROWS)['stops']], 'pyold': [s.get('dong') for s in P.expand_daylist(old, S.FEE_ROWS)['stops']]}, ensure_ascii=False))`);
const dj = JSON.parse(dongJson);
ok(dj.c.schema === 'dg.daylist/2' && dj.c.s[0].d === '충장동' && !('d' in dj.c.s[2]), 'PC 압축 형식 v2에 동 "d" 선택 항목 (없으면 생략, 형식 번호 그대로)');
const exD = P.expandDaylist(dj.c, BUILTIN_FEES), exOld = P.expandDaylist(dj.old, BUILTIN_FEES);
ok(exD.stops.map((x) => x.dong).join() === '충장동,계림동,' && exOld.stops.every((x) => x.dong === ''), '휴대폰: 동 있는 목록·이전 목록(동 없음) 모두 풀림');
ok(dj.py.join() === '충장동,계림동,' && dj.pyold.every((x) => x === ''), 'PC(Python) expand_daylist도 같은 규칙');

// 7) 하루 중 목록 갱신 비교 --------------------------------------------------
const base = exD.stops.map((x) => ({ ...x }));
const old7 = { work_date: '2026-11-03', stops: base };
const new7 = { work_date: '2026-11-03', stops: [{ ...base[1], seq: 1 }, { ...base[0], seq: 2 }, { ...base[2], seq: 3, memo: '바뀐 메모' }, { ...base[2], request_id: 'new-1', seq: 4 }] };
const df = F.diffDaylist(old7, new7);
ok(df.added === 1 && df.changes['new-1'][0] === 'NEW' && df.changes[base[2].request_id].includes('INFO'), '새 목록 비교: 새로 추가·정보 변경');
ok(df.changed === 2 && Object.values(df.changes).filter((f) => f.includes('ORDER')).length === 1, '두 곳 자리 바꿈 → 순서 변경은 1곳만(나머지는 그대로)');
const df2 = F.diffDaylist(old7, { work_date: '2026-11-03', stops: [{ ...base[0], seq: 1 }, { ...base[1], seq: 2 }] });
ok(df2.removed === 1 && df2.summary === '빠짐 1곳' && F.diffDaylist(old7, { ...new7, work_date: '2026-11-04' }).summary === '', "요약 '빠짐 1곳', 다른 날짜 목록은 비교하지 않음");
const purgedOld = { work_date: '2026-11-03', stops: [{ ...base[0] }] }; F.purgeStopPII(purgedOld.stops[0]);
ok(!F.diffDaylist(purgedOld, { work_date: '2026-11-03', stops: [{ ...base[0] }] }).changed, '개인정보를 지운 곳을 다시 받아도 "정보 변경"으로 보지 않음');

// 8) 문자 문구: 다른 주민 정보 금지, 자리표시는 그 주민 것만 ----------------
const st8 = [{ name: '가상하나', phone: '01000001234', address: '가상시 동구 예시로 12, 101동' }];
ok(F.SMS_DEFAULTS.every((t) => F.checkSmsTemplate(t.text, st8) === ''), '기본 문구 3종 통과');
ok(F.checkSmsTemplate('가상하나님 곧 갑니다', st8).includes('이름') && F.checkSmsTemplate('010-0000-1234로 연락', st8).includes('연락처')
  && F.checkSmsTemplate('가상시 동구 예시로 12 앞', st8).includes('주소') && F.checkSmsTemplate('{이름}님', st8).includes('자리표시'), '문구에 주민 이름·연락처·주소·모르는 자리표시 거부');
const filled = F.fillSms('접수 {접수번호} {시각} {재방문}', { receipt_no: 'DG-1', eta: '10:30' }, { date: '2026-11-05', start: '14:00' });
ok(filled === '접수 DG-1 10:30 2026-11-05 14:00' && F.smsHref('010-0000-1234', '가 나') === 'sms:01000001234?body=%EA%B0%80%20%EB%82%98', '자리표시 채우기·sms: 주소(번호·본문만)');

// 9) 개인정보 지우기·미전송 나이·보관 기간 -----------------------------------
const pst = { name: 'n', phone: 'p', address: 'a', spot_note: 's', memo: 'm', lat: 1, lon: 2, receipt_no: 'R', items: [], versions: [{ req_ver: 1, at: 't', reason: 'r', snapshot: { name: 'n' } }] };
F.purgeStopPII(pst, '2026-11-03T00:00:00Z');
ok(!pst.name && !pst.phone && !pst.address && pst.lat === null && pst.receipt_no === 'R' && pst.versions[0].snapshot === null && pst.pii_purged, '지점 개인정보 지우기 (접수번호·기록 유지, 이전 버전 사본도)');
const ev9 = { body: { text: '메모', lat: 1, lon: 2, acc: 5, qty: 3 } }; F.purgeEventPII(ev9);
ok(ev9.body.qty === 3 && !('text' in ev9.body) && !('lat' in ev9.body), '기록에서 메모 글·좌표만 지움');
const fi = { kind: 'FIELD_INTAKE', body: { temp_no: '현장-1104-1', name: '가상', phone: '01000000000', address: '가상로 1', spot_note: '옆', memo: 'm', dong: '충장동', planned_date: '2026-11-04', items: [{ qty: 1 }] } };
F.purgeEventPII(fi);
const fc = { kind: 'CORRECTION', body: { fields: { phone: '01011112222', planned_date: '2026-11-05' }, reason: '번호 바뀜' } };
F.purgeEventPII(fc);
ok(!fi.body.name && !fi.body.phone && !fi.body.address && !fi.body.dong && fi.body.items.length === 1 && fi.body.temp_no && JSON.stringify(fc.body.fields) === '["phone","planned_date"]' && !JSON.stringify(fc).includes('01011112222'),
  '현장 접수·정정 요청 기록: 이름·연락처·주소 값은 지우고 품목·칸 이름만 남김');
const now = Date.parse('2026-11-03T12:00:00Z');
const u9 = F.unsentInfo([{ seq: 1, ts: '2026-11-03T08:00:00Z' }, { seq: 2, ts: '2026-11-03T11:00:00Z' }, { seq: 3, ts: '2026-11-03T11:30:00Z' }], 1, now);
ok(u9.count === 2 && Math.abs(u9.ageH - 1) < 1e-9, '미전송 기록 수·가장 오래된 나이(시간)');
const reqs = [{ request_id: 'a', status: 'ACTIVE', updated_at: '2026-07-01T00:00:00Z' }, { request_id: 'b', status: 'ACTIVE', updated_at: '2026-10-30T00:00:00Z' }];
const rc = F.retentionCandidates(reqs, [{ request_id: 'a', ts: '2026-07-02T00:00:00Z' }], 90, () => true, now);
ok(rc.length === 1 && rc[0].r.request_id === 'a', '단독 보관 기간 90일 지난 처리 끝난 접수만 후보');

// 10) 현장 기록: 도착·스티커·금액 고지·문자는 진행으로 세지 않음 ------------
const s10 = { request_id: 'r', items: [{ line_id: 'l1', name: '의자', spec: '', unit: 'EA', unit_label: '개', qty: 1, unit_price: 2000, amount: 2000, price_status: 'CONFIRMED' }] };
const e10 = [{ request_id: 'r', kind: 'SMS_INTENT', body: { template: 'SOON' } }];
ok(deriveStop(s10, e10).progress === 'TODO', '문자 안내만으로는 "처리 중"이 되지 않음');
e10.push({ request_id: 'r', kind: 'ITEM_RESULT', body: { line_id: 'l1', qty_confirmed: 3, qty_collected: 0, reason: '' } },
  { request_id: 'r', kind: 'STICKER_CHECK', body: { line_id: 'l1', result: 'MISMATCH', number: '12', decision: 'COLLECT' } },
  { request_id: 'r', kind: 'ARRIVE', ts: '2026-11-03T01:00:00Z', body: { lat: 1, lon: 2, acc: 9 } });
const d10 = deriveStop(s10, e10);
ok(feeExtra(d10) === 4000 && needsFeeNotice(d10) && d10.stickers.l1.decision === 'COLLECT' && d10.arrive.acc === 9, '수량 증가 → 추가 금액 4,000원 고지 필요, 스티커·도착 기록 반영');
e10.push({ request_id: 'r', kind: 'FEE_NOTICE', ts: 't', body: { extra: 4000, response: 'AGREED' } });
ok(!needsFeeNotice(deriveStop(s10, e10)), '같은 금액 이상 안내했으면 다시 묻지 않음');

// 11) 지도 미리 받기: 줌 14 이하 조각만, 동구 범위 ---------------------------
const tl = tilesForBbox(DONGGU_BBOX);
ok(tl.length > 0 && tl.length < 200 && Math.max(...tl.map((t) => t.z)) === 14 && tilesForBbox(DONGGU_BBOX, 15, 16).length === 0, `동구 범위 조각 ${tl.length}개 (줌 10~14, 15 이상 없음)`);
const bb = bboxAround([{ lat: 35.15, lon: 126.92 }]);
ok(bb[0] < 126.92 && bb[2] > 126.92 && isAllowedMapUrl('https://tiles.openfreemap.org/planet/x/14/1/1.pbf') && !isAllowedMapUrl('https://tiles.openfreemap.org/planet/x/15/1/1.pbf'), '범위 여유·줌 15 이상 차단');
// 가상 양식: 음영 그림은 줌 6까지만 있다. 없는 줌을 부르면 404라 '실패'로 세던 것을, 있는 줌의 조각만 받는다
const map11 = 'https://tiles.openfreemap.org/', asked11 = [], realFetch = globalThis.fetch;
globalThis.fetch = async (url) => {
  asked11.push(url);
  const z = Number(/\/shade\/(\d+)\//.exec(url)?.[1] ?? 0);
  const body = url.endsWith('styles/liberty') ? { sources: { shade: { type: 'raster', maxzoom: 6, tiles: [map11 + 'shade/{z}/{x}/{y}.png'] }, base: { type: 'vector', url: map11 + 'planet' } }, layers: [] }
    : url.endsWith('/planet') ? { tiles: [map11 + 'planet/v/{z}/{x}/{y}.pbf'], maxzoom: 14 } : {};
  return { ok: z <= 6, status: z <= 6 ? 200 : 404, json: async () => body, arrayBuffer: async () => new ArrayBuffer(0) };
};
const got11 = await prefetchTiles(DONGGU_BBOX).finally(() => { globalThis.fetch = realFetch; });
const shade11 = asked11.filter((u) => u.includes('/shade/')), base11 = asked11.filter((u) => u.endsWith('.pbf'));
ok(got11.fail === 0 && shade11.length > 0 && shade11.every((u) => u.includes('/shade/6/')) && base11.length === tl.length && asked11.every(isAllowedMapUrl),
  `자료원이 주는 줌까지만 받는다: 실패 ${got11.fail}, 음영 줌 6 조각 ${shade11.length}개 · 바탕 ${base11.length}개, 다른 서버 없음`);

// 12) 길안내 주소: 좌표와 "N번 수거지"만 ------------------------------------
const P12 = { lat: 35.146213, lon: 126.923301, label: NAV.navLabel(3) };
const PII12 = ['가상하나', '01000001234', '예시로', 'DG-2026'];
const u12 = Object.fromEntries(Object.keys(NAV.NAV_APPS).map((a) => [a, NAV.navUrls(a, P12, { appname: 'https://app.example' })]));
ok(u12.kakao.url === 'kakaomap://route?ep=35.146213,126.923301&by=CAR' && u12.kakao.fallback === `https://map.kakao.com/link/to/${encodeURIComponent('3번 수거지')},35.146213,126.923301`, '카카오맵: kakaomap://route?ep=위도,경도&by=CAR, 없으면 map.kakao.com/link/to');
ok(u12.tmap.url === `tmap://route?goalx=126.923301&goaly=35.146213&goalname=${encodeURIComponent('3번 수거지')}` && u12.tmap.fallback.startsWith('geo:35.146213,126.923301'), 'T맵: goalx=경도·goaly=위도, 웹 길안내가 없어 geo:로');
ok(u12.naver.url.startsWith('nmap://route/car?dlat=35.146213&dlng=126.923301&dname=') && u12.naver.url.includes('appname=https%3A%2F%2Fapp.example') && u12.naver.fallback.startsWith('https://m.map.naver.com/route.nhn?'), '네이버지도: nmap://route/car?dlat·dlng·dname·appname, 없으면 모바일 웹');
ok(u12.geo.url === `geo:35.146213,126.923301?q=35.146213,126.923301(${encodeURIComponent('3번 수거지')})` && u12.geo.fallback === null
  && NAV.navUrls('geo', P12, { ios: true }).url === 'maps://?daddr=35.146213,126.923301&dirflg=d' && NAV.navUrls('geo', P12, { ios: true }).app === 'apple-maps', '기본 지도 앱: Android geo:, iOS Apple 지도');
const all12 = Object.values(u12).flatMap((x) => [x.url, x.fallback]).filter(Boolean).map(decodeURIComponent);
ok(all12.every((u) => !PII12.some((x) => u.includes(x)) && (u.match(/[가-힣]+/g) || []).every((w) => ['번', '수거지'].includes(w))), '모든 길안내 주소에 좌표·"3번 수거지" 외 글자(이름·연락처·주소·접수번호) 없음');
ok(NAV.safeLabel('가상하나 집') === '수거지' && NAV.navLabel('UNLOAD') === '반입지' && NAV.navUrls('kakao', { lat: 35.1, lon: 126.9, label: '가상하나' }).fallback.includes(encodeURIComponent('수거지')), '정해진 표시 이름 외에는 "수거지"로 바꿈 (이름이 들어갈 수 없음)');
let threw = false; try { NAV.navUrls('kakao', { lat: null, lon: null, label: '1번 수거지' }); } catch { threw = true; }
ok(threw && !NAV.hasCoord({ lat: null, lon: 1 }) && NAV.hasCoord({ lat: 35.1, lon: 126.9 }), '좌표 없는 곳은 길안내 주소를 만들지 않음');

// 13) UTM-K(EPSG:5179) → WGS84: 원점·Python(pc/dgpc/geo.py)과 비교 -----------
const [ox, oy] = J.wgs84ToUtmk(38, 127.5);
ok(Math.abs(ox - 1e6) < 1e-6 && Math.abs(oy - 2e6) < 1e-6, 'UTM-K 원점 (38°N, 127.5°E) = (1,000,000, 2,000,000)');
const pts13 = [[35.1462, 126.9233], [37.5665, 126.978], [33.25, 126.56], [38.6, 128.4]];
const pyPts = JSON.parse(pyEval(`import json; from dgpc import geo; print(json.dumps([geo.wgs84_to_utmk(a, b) for a, b in ${JSON.stringify(pts13)}]))`));
const pyBack = JSON.parse(pyEval(`import json; from dgpc import geo; print(json.dumps([geo.utmk_to_wgs84(x, y) for x, y in ${JSON.stringify(pyPts)}]))`));
ok(pts13.every(([a, b], i) => { const [x, y] = J.wgs84ToUtmk(a, b); return Math.abs(x - pyPts[i][0]) < 1e-3 && Math.abs(y - pyPts[i][1]) < 1e-3; }), 'WGS84→UTM-K: 휴대폰(JS)과 PC(Python) 1mm 이내 일치 (광주 동구청·서울시청·제주·강원)');
ok(pyPts.every(([x, y], i) => { const [a, b] = J.utmkToWgs84(x, y); return Math.abs(a - pyBack[i][0]) < 1e-9 && Math.abs(b - pyBack[i][1]) < 1e-9 && Math.abs(a - pts13[i][0]) < 1e-8 && Math.abs(b - pts13[i][1]) < 1e-8; }), 'UTM-K→WGS84: Python과 일치, 왕복 오차 1mm 미만');
const [sx, sy] = J.wgs84ToUtmk(37.5665, 126.978);
ok(Math.abs(sx - 953901) < 50 && Math.abs(sy - 1952032) < 50, `서울시청 부근 UTM-K (${sx.toFixed(0)}, ${sy.toFixed(0)}) 알려진 값 범위`);

// 14) 도로명주소 API: 요청에는 검색어·승인키만, 좌표 변환·동 제안 -----------
const jusoCalls = [];
const fakeFetch = async (url, o) => {
  jusoCalls.push({ url, o });
  const u = new URL(url);
  const body = u.pathname.endsWith('addrLinkApi.do')
    ? { results: { common: { errorCode: '0', errorMessage: '정상', totalCount: '1', currentPage: '1', countPerPage: '10' }, juso: [{ roadAddr: '광주광역시 동구 서남로 1 (계림동)', roadAddrPart1: '광주광역시 동구 서남로 1', jibunAddr: '광주광역시 동구 계림동 1-1', bdNm: '가상빌딩', zipNo: '61400', emdNm: '계림동', hemdNm: '', admCd: '2911010800', rnMgtSn: '291103166047', udrtYn: '0', buldMnnm: '1', buldSlno: '0' }] } }
    : { results: { common: { errorCode: '0', errorMessage: '정상', totalCount: '1' }, juso: [{ entX: String(pyPts[0][0]), entY: String(pyPts[0][1]) }] } };
  return { ok: true, status: 200, json: async () => body };
};
const sr = await J.searchAddress({ key: 'TESTKEY', keyword: '서남로 1', fetchFn: fakeFetch });
const q14 = new URL(jusoCalls[0].url);
ok(q14.origin === 'https://business.juso.go.kr' && q14.pathname === '/addrlink/addrLinkApi.do' && [...q14.searchParams.keys()].sort().join() === 'addInfoYn,confmKey,countPerPage,currentPage,keyword,resultType'
  && q14.searchParams.get('addInfoYn') === 'Y' && q14.searchParams.get('keyword') === '서남로 1' && q14.searchParams.get('resultType') === 'json' && jusoCalls[0].o.credentials === 'omit' && jusoCalls[0].o.referrerPolicy === 'no-referrer', '행안부 검색 요청의 허용 필드·행정동 추가정보 요청·개인정보 보호');
ok(sr.total === 1 && sr.items[0].zip === '61400' && sr.items[0].bdNm === '가상빌딩', '검색 결과: 도로명·지번·건물명·우편번호');
const co = await J.coordOf({ key: 'COORDKEY', item: sr.items[0], fetchFn: fakeFetch });
const q14b = new URL(jusoCalls[1].url);
ok(q14b.pathname === '/addrlink/addrCoordApi.do' && [...q14b.searchParams.keys()].sort().join() === 'admCd,buldMnnm,buldSlno,confmKey,resultType,rnMgtSn,udrtYn' && q14b.searchParams.get('confmKey') === 'COORDKEY', '좌표 요청: addrCoordApi.do, 건물 식별 번호와 좌표 승인키만');
ok(Math.abs(co.lat - 35.1462) < 1e-6 && Math.abs(co.lon - 126.9233) < 1e-6, `좌표(UTM-K 출입구) → 위도·경도 ${co.lat}, ${co.lon}`);
const dg = J.suggestDong(sr.items[0], []);
ok(dg.dong === '' && dg.candidates.join() === '계림1동,계림2동' && J.suggestDong({ hemdNm: '계림2동', emdNm: '계림동' }).dong === '계림2동' && J.suggestDong({ emdNm: '가상1동' }, ['가상1동']).dong === '가상1동', '동 제안: 행정동이 있으면 그대로, 법정동 "계림동" → 계림1동·계림2동 후보, 접수에 쓴 동과도 맞춤');
await throwsCode(() => J.searchAddress({ key: 'BAD', keyword: '서남로', fetchFn: async () => ({ ok: true, json: async () => ({ results: { common: { errorCode: 'E0001', errorMessage: '승인되지 않은 KEY 입니다.' } } }) }) }), 'E0001', '틀린 승인키');
await throwsCode(() => J.searchAddress({ key: 'K', keyword: '서남로', fetchFn: async () => { throw new TypeError('Failed to fetch'); } }), 'NETWORK', 'CORS 차단·인터넷 끊김');
ok(J.cleanKeyword(" 서남로 1 <script>% = [x]") === '서남로 1 script x', '검색어의 특수문자(서버가 거부하는 것) 제거');
{
  const split = ['010/1234/5678', '010,1234,5678', '010_1234_5678', '010·1234·5678', '010 / 1234 / 5678'];
  const addr = ['서남로 12-3', '동구 계림동 1234-5', '필문대로 309 101동 1203호'];
  ok(split.every((q) => J.phoneLike(J.cleanKeyword(q))) && !addr.some((q) => J.phoneLike(J.cleanKeyword(q))),
    '검색어 가드: 숫자 사이를 / , _ · 로 나눈 전화번호도 차단, 주소 번지·동호수는 보냄 (PC keyword_guard와 같은 규칙)');
  const pyGuard = JSON.parse(pyEval(`import json; from dgpc import external as X; print(json.dumps([X.keyword_guard(X.clean_keyword(q)) is not None for q in ${JSON.stringify([...split, ...addr])}]))`));
  ok(JSON.stringify(pyGuard) === JSON.stringify([...split, ...addr].map((q) => J.phoneLike(J.cleanKeyword(q)))), '검색어 가드: 휴대폰(JS)과 PC(Python) 판정이 같음');
}
{
  // 휴대폰 저장소: 요청 오류(쿼터 초과)는 요청 → 트랜잭션 onerror 로 올라오는데 그때 t.error 는 아직 null 이다(중단 뒤에 채워짐).
  // 가짜 IndexedDB 로 그 순서를 재현해, 저장 실패가 null 이 아니라 원래 오류로 전달되는지 본다(사진 대기열 유지 판단 isQuota).
  const quota = Object.assign(new Error('quota'), { name: 'QuotaExceededError' });
  const prevIdb = globalThis.indexedDB;
  globalThis.indexedDB = {
    open() {
      const r = {};
      queueMicrotask(() => {
        r.result = {
          createObjectStore() {},
          transaction() {
            const t = { error: null };
            t.objectStore = () => ({ put() {
              const req = { error: quota };
              queueMicrotask(() => { t.onerror && t.onerror({ target: req }); t.error = quota; t.onabort && t.onabort({ target: t }); });
              return req;
            } });
            return t;
          },
        };
        r.onsuccess();
      });
      return r;
    },
  };
  const ST = await import('../web/store.js');
  let got = 'none';
  try { await ST.putRaw('k', new Uint8Array(1)); } catch (e) { got = e; }
  globalThis.indexedDB = prevIdb;
  ok(got && got.name === 'QuotaExceededError', `휴대폰 저장소: 쿼터 초과 오류를 그대로 전달(null 아님) → 사진 대기열 유지 판단 가능 (${got && got.name})`);
}
{
  // 안전용 백업의 사진: [오늘 자료 정리] 뒤 기록(events)에서 빠졌지만 PC가 아직 회수하지 않은 사진(keptPhotos)도 담는다
  const stB = { events: [{ kind: 'PHOTO_META', body: { photo_id: 'p1' } }, { kind: 'CONTACT', body: {} }, { kind: 'PHOTO_META', body: { photo_id: 'p2' } }],
    keptPhotos: [{ photo_id: 'k1' }, { photo_id: 'p2' }] };
  ok(typeof F.backupPhotoIds === 'function' && JSON.stringify(F.backupPhotoIds(stB)) === '["p1","p2","k1"]' && F.backupPhotoIds({}).length === 0,
    '휴대폰 백업 사진 목록: 기록의 사진 + 정리 뒤 남긴 미회수 사진, 중복 없이');
}

// 15) 반입지 좌표 (목록 묶음 "u"의 선택 5·6번째 값) -----------------------------
const u15 = { ...dj.c, s: dj.c.s.map((x, i) => (i === 0 ? { ...x, u: ['11:00', '가상 반입지', 20, 5.5, 35.13, 126.95] } : i === 1 ? { ...x, u: ['12:00', '반입지', 20, 3] } : x)) };
const e15 = P.expandDaylist(u15, BUILTIN_FEES);
ok(e15.stops[0].unload_after.lat === 35.13 && e15.stops[0].unload_after.lon === 126.95 && e15.stops[1].unload_after.lat === null, '반입지 좌표가 있으면 받고(길안내), 없는 이전 형식도 그대로');

// 16) PC가 만든 목록 묶음에 반입지 좌표가 실리고(5·6번째 값), 휴대폰이 읽는다 -----------------------
const pc16 = JSON.parse(pyEval(`import json, dgproto as P
from dgpc import service as S
p = {"schema": "dg.daylist/1", "work_date": "2026-11-05", "crew": "가상", "assign_ver": 1, "fee_table": {"version_id": S.FEE_TABLE["version_id"]},
     "stops": [{"seq": 1, "request_id": "00000000-0000-0000-0000-000000000001", "receipt_no": "DG-1", "req_ver": 1, "name": "가", "phone": "01000000000", "address": "가상로 1",
                "items": [], "unload_after": {"eta": "11:00", "label": "가상 반입지", "minutes": 20, "volume_m3": 5.5, "lat": 35.13, "lon": 126.95}},
               {"seq": 2, "request_id": "00000000-0000-0000-0000-000000000002", "receipt_no": "DG-2", "req_ver": 1, "name": "나", "phone": "01000000001", "address": "가상로 2",
                "items": [], "unload_after": {"eta": "12:00", "label": "반입지", "minutes": 20, "volume_m3": 3}}]}
print(json.dumps(P.compact_daylist(p, S.FEE_ROWS), ensure_ascii=False))`));
const e16 = P.expandDaylist(pc16, BUILTIN_FEES);
ok(pc16.s[0].u.length === 6 && pc16.s[1].u.length === 4 && e16.stops[0].unload_after.lat === 35.13 && e16.stops[0].unload_after.lon === 126.95 && e16.stops[1].unload_after.lat === null,
  'PC 목록 묶음: 반입지 좌표가 있으면 "u" 5·6번째 값으로 싣고 휴대폰이 읽음(없으면 이전 형식)');

const returnFixture = { ...pc16, s: [{ ...pc16.s[1], f: [35.149123, 126.924321, 2] }] };
const returnVisit = P.expandDaylist(returnFixture, BUILTIN_FEES).stops[0].unload_after;
ok(returnVisit.final === true && returnVisit.stop_count === 2 &&
  returnVisit.depot.lat === 35.149123 && returnVisit.depot.lon === 126.924321 && returnVisit.lat === null && !('final' in e16.stops[1].unload_after),
  '차고지 복귀: 최종 하차 안내만 선택 필드 f에 있으며, 한 건씩 읽어도 팀 전체 방문 수를 보존');
const badFinal = [undefined, [35, 126], ['35', 126, 1], [35, 181, 1], [0, 0, 1], [35, 126, 0], [35, 126, 1.25], [35, 126, true]];
ok(badFinal.every(f => {
  const unload = P.expandDaylist({ ...returnFixture, s: [{ ...returnFixture.s[0], f }] }, BUILTIN_FEES).stops[0].unload_after;
  return unload.eta === '12:00' && !('final' in unload) && !('depot' in unload);
}), '구형·잘못된 차고지 정보는 하차 기록을 그대로 읽고 복귀 안내만 생략');

// 17) 감면율 "rd"·부과번호 "lv" (v0.11 선택 키) — PC → 휴대폰 ---------------------------------
ok(/^\d{4}-/.test(s0.levy_no) && s0.reduction === null, `실제 PC 목록 묶음: 부과번호 "lv" 받음(${s0.levy_no}), 감면 없는 건은 reduction 없음`);
const pc17 = JSON.parse(pyEval(`import json, dgproto as P
from dgpc import service as S
row = next(r for r in S.FEE_TABLE["rows"] if r["status"] == "CONFIRMED" and r["unit"] == "EA")
it = {"line_id": "00000000-0000-0000-0000-0000000000a1", "fee_rate_id": row["id"], "name": row["name"], "spec": row["spec"], "unit": row["unit"], "unit_label": row["unit_label"],
      "qty": 3, "unit_price": row["price"], "amount": row["price"] * 3, "price_status": "CONFIRMED"}
base = {"req_ver": 1, "name": "가", "phone": "01000000000", "address": "가상로 1", "items": [it]}
p = {"schema": "dg.daylist/1", "work_date": "2026-11-05", "crew": "가상", "assign_ver": 1, "fee_table": {"version_id": S.FEE_TABLE["version_id"]},
     "stops": [{**base, "seq": 1, "request_id": "00000000-0000-0000-0000-000000000011", "receipt_no": "DG-1", "levy_no": "2026-01-00007", "reduction": {"rate": 50, "label": "차상위계층"}},
               {**base, "seq": 2, "request_id": "00000000-0000-0000-0000-000000000012", "receipt_no": "DG-2", "levy_no": "2026-01-00008"},
               {**base, "seq": 3, "request_id": "00000000-0000-0000-0000-000000000013", "receipt_no": "DG-3"}]}
print(json.dumps({"c": P.compact_daylist(p, S.FEE_ROWS), "price": row["price"]}, ensure_ascii=False))`));
const c17 = pc17.c, e17 = P.expandDaylist(c17, BUILTIN_FEES);
ok(c17.s[0].rd === 50 && c17.s[0].lv === '2026-01-00007' && !('rd' in c17.s[1]) && c17.s[1].lv === '2026-01-00008' && !('lv' in c17.s[2]) && !JSON.stringify(c17).includes('차상위'),
  'PC 압축: 감면 건만 "rd"(정수 %), 부과번호 있으면 "lv", 감면 사유 이름은 싣지 않음');
ok(e17.stops[0].reduction.rate === 50 && e17.stops[0].levy_no === '2026-01-00007' && e17.stops[1].reduction === null && e17.stops[2].levy_no === '', '휴대폰이 "rd"·"lv"를 읽음 (없으면 감면 없음·부과번호 빈 값)');
const old17 = { ...c17, s: c17.s.map(({ rd, lv, ...x }) => x) };
ok(P.expandDaylist(old17, BUILTIN_FEES).stops.every((x) => x.reduction === null && x.levy_no === ''), '이전 형식(rd·lv 없음)도 그대로 읽음');
// 휴대폰 쪽 v2 자료(rd·lv 포함)를 PC(Python) expand_daylist 가 같은 뜻으로 읽음 — 반대 방향
const jsSide = { ...c17, s: c17.s.map((x, i) => (i === 2 ? { ...x, rd: 30, lv: '2026-01-00009' } : x)) };
const py17 = JSON.parse(pyEval(`import json, dgproto as P
from dgpc import service as S
c = json.loads(${JSON.stringify(JSON.stringify(jsSide))})
o = json.loads(${JSON.stringify(JSON.stringify(old17))})
e, eo = P.expand_daylist(c, S.FEE_ROWS), P.expand_daylist(o, S.FEE_ROWS)
print(json.dumps({"red": [s.get("reduction") for s in e["stops"]], "lv": [s["levy_no"] for s in e["stops"]], "oldred": [s.get("reduction") for s in eo["stops"]], "oldlv": [s["levy_no"] for s in eo["stops"]],
                  "rt": P.compact_daylist(e | {"fee_table": {"version_id": e["fee_table"]["version_id"]}}, S.FEE_ROWS)["s"][2]}))`));
ok(JSON.stringify(py17.red) === JSON.stringify([{ rate: 50 }, null, { rate: 30 }]) && py17.lv.join() === '2026-01-00007,2026-01-00008,2026-01-00009'
  && py17.oldred.every((x) => x === null) && py17.oldlv.every((x) => x === ''), 'PC(Python) expand_daylist 도 "rd"·"lv"를 같은 뜻으로 읽음 (이전 형식 포함)');
ok(py17.rt.rd === 30 && py17.rt.lv === '2026-01-00009', 'PC 풀기 → 다시 압축해도 "rd"·"lv" 유지 (왕복)');
// 금액: 계산 금액 → 감면(원 단위 버림) → 부과 금액, PC finance.fee_summary 와 같은 결과
const pairs = [[1001, 50], [3333, 30], [12345, 100], [999, 0], [7, 33], [45670, 50]];
const pyRed = JSON.parse(pyEval(`import json
from dgpc import finance as FN
print(json.dumps([[FN.fee_summary({"reduction_code": "X", "reduction_rate": r}, a)["reduction"], FN.fee_summary({"reduction_code": "X", "reduction_rate": r}, a)["levied"]] for a, r in ${JSON.stringify(pairs)}]))`));
ok(pairs.every(([a, r], i) => { const x = applyReduction(a, r); return x.reduction === pyRed[i][0] && x.levied === pyRed[i][1]; }), `감면 계산이 PC와 같음 (1,001원 50% → 감면 ${applyReduction(1001, 50).reduction}원, 부과 ${applyReduction(1001, 50).levied}원)`);
const st17 = e17.stops[0];
const d17 = deriveStop(st17, []);
const price = pc17.price;
ok(d17.fee.final === price * 3 && d17.fee.reductionRate === 50 && d17.fee.reduction === Math.floor((price * 3) / 2) && d17.fee.levied === price * 3 - Math.floor((price * 3) / 2),
  `휴대폰 금액: 계산 ${price * 3} → 감면 50% → 부과 ${d17.fee.levied}`);
const fieldRow = BUILTIN_FEES.rows.find((r) => r.status === 'CONFIRMED' && r.unit === 'EA' && r.price % 200 === 100) || BUILTIN_FEES.rows.find((r) => r.status === 'CONFIRMED');
const d17b = deriveStop(st17, [{ request_id: st17.request_id, kind: 'FIELD_ITEM_ADD', body: { line_id: 'f1', name: fieldRow.name, spec: fieldRow.spec, unit: fieldRow.unit, unit_label: fieldRow.unit_label, fee_rate_id: fieldRow.id, qty: 1, unit_price: fieldRow.price, price_status: 'CONFIRMED' } }]);
const tot = price * 3 + fieldRow.price;
ok(d17b.fee.final === tot && d17b.fee.reduction === Math.floor((tot * 50) / 100) && d17b.fee.levied === tot - Math.floor((tot * 50) / 100) && d17b.fee.fieldAdded === fieldRow.price,
  `현장 추가 품목에도 감면 적용: 계산 ${tot} → 부과 ${d17b.fee.levied}`);
ok(deriveStop(e17.stops[1], []).fee.levied === price * 3 && deriveStop(e17.stops[1], []).fee.reductionRate === 0, '감면 없는 건: 부과 금액 = 계산 금액');
const pend = deriveStop({ ...st17, items: [{ ...st17.items[0], price_status: 'PENDING', unit_price: null, amount: null }] }, []);
ok(pend.fee.final === null && pend.fee.levied === null && pend.fee.reduction === null, '금액 확인 대기가 있으면 감면·부과 금액도 미확정');
// 17b) 감면액 끝수 단위 "ru" (v0.13 선택 키) — PC → 휴대폰, 휴대폰 → PC, 이전 형식 -----------------------
const pc17b = JSON.parse(pyEval(`import json, dgproto as P
from dgpc import service as S
row = next(r for r in S.FEE_TABLE["rows"] if r["status"] == "CONFIRMED" and r["unit"] == "EA")
it = {"line_id": "00000000-0000-0000-0000-0000000000b1", "fee_rate_id": None, "name": "가상", "spec": "", "unit": "EA", "unit_label": "개",
      "qty": 1, "unit_price": 3015, "amount": 3015, "price_status": "CONFIRMED"}
base = {"req_ver": 1, "name": "가", "phone": "01000000000", "address": "가상로 1", "items": [it]}
p = {"schema": "dg.daylist/1", "work_date": "2026-11-05", "crew": "가상", "assign_ver": 1, "fee_table": {"version_id": S.FEE_TABLE["version_id"]},
     "stops": [{**base, "seq": 1, "request_id": "00000000-0000-0000-0000-000000000021", "receipt_no": "DG-1", "reduction": {"rate": 50, "label": "가상", "round_unit": 10}},
               {**base, "seq": 2, "request_id": "00000000-0000-0000-0000-000000000022", "receipt_no": "DG-2", "reduction": {"rate": 50, "label": "가상"}},
               {**base, "seq": 3, "request_id": "00000000-0000-0000-0000-000000000023", "receipt_no": "DG-3"}]}
print(json.dumps({"c": P.compact_daylist(p, S.FEE_ROWS)}, ensure_ascii=False))`));
const c17b = pc17b.c, e17b = P.expandDaylist(c17b, BUILTIN_FEES);
ok(c17b.s[0].ru === 10 && !('ru' in c17b.s[1]) && !('ru' in c17b.s[2]), 'PC 압축: 끝수 10원 감면 건만 "ru": 10 (1원·감면 없음은 싣지 않음 — 이전 형식 그대로)');
const f17b = e17b.stops.map((x) => deriveStop(x, []).fee);
ok(e17b.stops[0].reduction.round_unit === 10 && !('round_unit' in e17b.stops[1].reduction) && f17b[0].reduction === 1500 && f17b[0].levied === 1515
  && f17b[1].reduction === 1507 && f17b[1].levied === 1508 && f17b[2].levied === 3015,
  '휴대폰이 "ru"를 읽어 10원 미만 버림(3,015원 50% → 감면 1,500·부과 1,515), 없으면 1원(감면 1,507)');
const old17b = { ...c17b, s: c17b.s.map(({ ru, ...x }) => x) };
ok(P.expandDaylist(old17b, BUILTIN_FEES).stops.every((x) => !x.reduction || !('round_unit' in x.reduction)) && deriveStop(P.expandDaylist(old17b, BUILTIN_FEES).stops[0], []).fee.reduction === 1507,
  '이전 형식("ru" 없음)은 1원 단위 그대로');
const js17b = { ...c17b, s: c17b.s.map((x, i) => (i === 1 ? { ...x, ru: 10 } : i === 2 ? { ...x, ru: 10 } : x)) };
const py17b = JSON.parse(pyEval(`import json, dgproto as P
from dgpc import service as S
c = json.loads(${JSON.stringify(JSON.stringify(js17b))})
o = json.loads(${JSON.stringify(JSON.stringify(old17b))})
e, eo = P.expand_daylist(c, S.FEE_ROWS), P.expand_daylist(o, S.FEE_ROWS)
print(json.dumps({"red": [s.get("reduction") for s in e["stops"]], "old": [s.get("reduction") for s in eo["stops"]],
                  "rt": [x.get("ru") for x in P.compact_daylist(e | {"fee_table": {"version_id": e["fee_table"]["version_id"]}}, S.FEE_ROWS)["s"]]}))`));
ok(JSON.stringify(py17b.red) === JSON.stringify([{ rate: 50, round_unit: 10 }, { rate: 50, round_unit: 10 }, null]) && JSON.stringify(py17b.old) === JSON.stringify([{ rate: 50 }, { rate: 50 }, null])
  && JSON.stringify(py17b.rt) === JSON.stringify([10, 10, null]),
  'PC(Python) expand_daylist 도 "ru"를 같은 뜻으로 읽음(감면 없는 지점의 "ru"는 무시), 이전 형식 포함, 다시 압축해도 유지(왕복)');
const pyRu = JSON.parse(pyEval(`import json
from dgpc import finance as FN
print(json.dumps([FN.fee_summary({"reduction_code": "X", "reduction_rate": r, "reduction_round_unit": 10}, a)["levied"] for a, r in ${JSON.stringify(pairs)}]))`));
ok(pairs.every(([a, r], i) => applyReduction(a, r, 10).levied === pyRu[i]), '끝수 10원 감면 계산이 PC와 같음');

// 18) 지문·얼굴 등록: 등록 응답에 PRF가 없어도(Samsung Pass) 다음 인증에서 PRF가 나오면 등록, 끝내 없으면 거부 ---------
{
  const BIO = await import('../web/bio.js');
  const prfVal = new Uint8Array(32).fill(7);
  const mock = (createExt, getExt) => ({
    create: async () => ({ rawId: new Uint8Array([1, 2, 3]).buffer, getClientExtensionResults: () => createExt }),
    get: async () => ({ getClientExtensionResults: () => getExt }),
  });
  const setCred = (c) => Object.defineProperty(globalThis, 'navigator', { value: { credentials: c }, configurable: true, writable: true });
  setCred(mock({}, { prf: { results: { first: prfVal.buffer } } }));  // Samsung Pass: 등록 응답에 PRF 없음, 인증 때 줌
  const r1 = await BIO.bioRegister();
  setCred(mock({ prf: { enabled: true, results: { first: prfVal.buffer } } }, {}));  // Google 비밀번호 관리자·iCloud: 등록 때 바로 줌
  const r2 = await BIO.bioRegister();
  setCred(mock({ prf: { enabled: false } }, {}));  // 지원 안 함
  let code = null;
  try { await BIO.bioRegister(); } catch (e) { code = e.code; }
  ok(r1.prfOut.length === 32 && r1.prfOut[0] === 7 && r2.prfOut[0] === 7 && code === 'NO_PRF',
    '지문·얼굴 등록: 등록 응답에 PRF가 없어도(Samsung Pass) 인증에서 나오면 등록, 끝내 없으면 PIN 안내');
}

// 19) 배출 주소 확인·행정동 추천(휴대폰 안 자료로만) ---------------------------------------------
{
  const J = await import('../web/juso.js');
  const w = (a) => J.checkAddress(a).warnings.join('|');
  ok(w('광주 동구 예시로 12') === '' && w('동구 대인동 34-5') === '' && /건물번호/.test(w('예시아파트 앞')) && /형식/.test(w('동구 12번지 근처'))
     && /관할/.test(w('광주 서구 상무대로 1')) && /서울특별시/.test(w('서울특별시 강남구 테헤란로 1')) && /전화번호/.test(w('충장로 5 010-1234-5678'))
     && J.checkAddress('충장로1가 12').kind === 'JIBUN' && J.jibunDongOf('금남로5가 4') === '금남로5가' && J.roadOf('충장로1가 12') === '',
     '주소 확인: 건물번호 없음·형식·관할(구) 밖·다른 시도·전화번호 섞임');
  const hist = [{ address: '광주 동구 예시로 3', dong: '충장동' }, { address: '예시로 9', dong: '충장동' }, { address: '대인동 1', dong: '충장동' }];
  ok(J.guessDong('동구 계림1동 12').dong === '계림1동' && J.guessDong('광주 동구 학동로 12').dong === '' && J.guessDong('예시로 15', hist).dong === '충장동'
     && J.guessDong('대인동 7', hist).dong === '충장동' && J.guessDong('계림동 123').candidates.join() === '계림1동,계림2동' && J.guessDong('계림동 123').dong === '',
     '동 추천: 주소의 행정동 이름(낱말 단위), 같은 도로·법정동의 이전 접수, 법정동 줄기 후보(계림동 → 계림1·2동)');
  ok(J.isKnownDong('충장동') && !J.isKnownDong('충정동') && J.isKnownDong('가상1동', ['가상1동']) && J.isKnownDong(''), '동 이름 오타 확인(동구 행정동·PC 목록의 동)');
}

// 20) v0.13 목록 묶음의 결과 반영 정보 "rel" (선택 키) — 양방향·이전 형식·서명된 봉투 ------------------------
{
  const PH1 = '0a0a0a0a-0000-4000-8000-000000000001', PH2 = '0a0a0a0a-0000-4000-8000-000000000002';
  const pc20 = JSON.parse(pyEval(`import json, dgproto as P
from dgpc import service as S
row = next(r for r in S.FEE_TABLE["rows"] if r["status"] == "CONFIRMED" and r["unit"] == "EA")
it = {"line_id": "00000000-0000-0000-0000-0000000000b1", "fee_rate_id": row["id"], "name": row["name"], "spec": row["spec"], "unit": row["unit"], "unit_label": row["unit_label"],
      "qty": 1, "unit_price": row["price"], "amount": row["price"], "price_status": "CONFIRMED"}
p = {"schema": "dg.daylist/1", "work_date": "2026-11-05", "crew": "가상", "assign_ver": 1, "fee_table": {"version_id": S.FEE_TABLE["version_id"]},
     "stops": [{"seq": 1, "request_id": "00000000-0000-0000-0000-000000000021", "receipt_no": "DG-1", "req_ver": 1, "name": "가", "phone": "01000000000", "address": "가상로 1", "items": [it]}]}
out = {"with": P.compact_daylist({**p, "rel": {"seq": 12, "ph": ["${PH1}", "${PH2.toUpperCase()}", "${PH1}"]}}, S.FEE_ROWS),
       "without": P.compact_daylist(p, S.FEE_ROWS),
       "bad": [("rel" in P.compact_daylist({**p, "rel": r}, S.FEE_ROWS)) for r in ({"seq": -1}, {"seq": "3"}, {"seq": True}, {"seq": 2, "ph": ["x"]}, {"seq": 2, "ph": "abc"}, None, [])],
       "zero": P.compact_daylist({**p, "rel": {"seq": 0}}, S.FEE_ROWS).get("rel")}
print(json.dumps(out, ensure_ascii=False))`));
  ok(JSON.stringify(pc20.with.rel) === JSON.stringify({ seq: 12, ph: [PH1, PH2] }) && !('rel' in pc20.without) && pc20.bad.every((x) => x === false)
     && JSON.stringify(pc20.zero) === JSON.stringify({ seq: 0, ph: [] }),
     'PC 압축: "rel" {seq, ph[]} 실음(사진 ID 소문자·중복 제거), 없거나 형식이 틀리면 키 없음(이전 형식)');
  const e20 = P.expandDaylist(pc20.with, BUILTIN_FEES), e20old = P.expandDaylist(pc20.without, BUILTIN_FEES);
  ok(e20.rel.seq === 12 && e20.rel.ph.join() === `${PH1},${PH2}` && !('rel' in e20old) && e20old.stops.length === 1,
     '휴대폰이 "rel"을 읽음, 이전 형식(rel 없음)은 rel 없이 그대로');
  ok([{ seq: -1 }, { seq: 1.5 }, { seq: '3' }, { seq: 2, ph: ['x'] }, { seq: 2, ph: 'a' }, [], null].every((r) => !('rel' in P.expandDaylist({ ...pc20.without, rel: r }, BUILTIN_FEES))),
     '휴대폰: 형식이 틀린 rel은 없는 것으로 봄(손으로 코드 입력하던 이전 동작)');
  // 반대 방향: 휴대폰 쪽 v2(rel 포함)를 PC(Python)가 같은 뜻으로 읽고, 다시 압축해도 유지
  const js20 = { ...pc20.without, rel: { seq: 7, ph: [PH2] } };
  const py20 = JSON.parse(pyEval(`import json, dgproto as P
from dgpc import service as S
c = json.loads(${JSON.stringify(JSON.stringify(js20))})
o = json.loads(${JSON.stringify(JSON.stringify(pc20.without))})
e, eo = P.expand_daylist(c, S.FEE_ROWS), P.expand_daylist(o, S.FEE_ROWS)
print(json.dumps({"rel": e.get("rel"), "old": "rel" in eo, "rt": P.compact_daylist(e, S.FEE_ROWS).get("rel")}))`));
  ok(py20.rel.seq === 7 && py20.rel.ph.join() === PH2 && py20.old === false && py20.rt.seq === 7 && py20.rt.ph.join() === PH2,
     'PC(Python) expand_daylist 도 "rel"을 같은 뜻으로 읽음, 왕복 유지, 이전 형식은 rel 없음');
  // 실제 봉투: PC가 rel을 넣어 서명·암호화한 목록을 휴대폰이 열면 rel이 그대로 (서명 안에 있음)
  const frames20 = JSON.parse(pyEval(`import json, dgproto as P
from dgpc import store, service as S
c = store.connect()
d = [x for x in S.list_devices(c) if x["id"].startswith("${devShort}")][0]["id"]
b = [x for x in S.list_batches(c, "2026-11-03") if x["status"] == "ACTIVE"][0]
pl, _ = S.build_daylist(c, b["id"])
pl["rel"] = {"seq": 2, "ph": ["${PH1}"]}
print(json.dumps(S.make_bundle(c, payload=pl, device_id=d)["frames"]))`));
  const col20 = new P.Collector();
  let k20; for (const f of frames20) k20 = col20.add(f).key;
  const env20 = col20.assemble(k20);
  const o20 = await P.openEnvelope(env20, pcSignPub, dev.kex.privateKey, deviceId);
  ok(o20.payload.rel && o20.payload.rel.seq === 2 && P.expandDaylist(o20.payload, BUILTIN_FEES).rel.ph[0] === PH1, 'PC가 서명한 목록 봉투 안의 rel을 휴대폰이 그대로 받음');
  const bad20 = env20.slice(); bad20[bad20.length - 70] ^= 1;
  await throwsCode(() => P.openEnvelope(bad20, pcSignPub, dev.kex.privateKey, deviceId), 'AUTH_FAIL', 'rel이 든 봉투를 바꾸면 서명 검증 실패');
}

// 21) rel 적용: 결과 반영 코드·사진 회수 코드를 넣은 것과 같은 효과, rel이 말한 번호를 넘지 않음 ---------------------
{
  const evs = [1, 2, 3, 4, 5].map((n) => ({ event_id: 'e' + n, seq: n, request_id: 'r', kind: n === 2 ? 'PHOTO_META' : 'CONTACT', body: n === 2 ? { photo_id: 'p-known' } : { result: 'REACHED' } }));
  const st21 = { seq: 5, releasedSeq: 0, events: evs, exports: [{ from: 1, to: 3, code: 'AAAA2222', confirmed: false }, { from: 4, to: 5, code: 'BBBB3333', confirmed: false }], recoveredPhotos: [], keptPhotos: [{ photo_id: 'p-kept' }] };
  const r1 = F.applyRelease(st21, { seq: 3, ph: ['p-known', 'p-unknown'] });
  ok(r1.events === 3 && r1.photos === 1 && st21.releasedSeq === 3 && st21.exports[0].confirmed && !st21.exports[1].confirmed && F.unsentInfo(st21.events, st21.releasedSeq).count === 2
     && st21.recoveredPhotos.join() === 'p-known', 'rel.seq=3: 1~3번 반영됨(결과 파일 1 확인), 4·5번은 미전송 그대로, 아는 사진만 회수 확인');
  F.applyRelease(st21, { seq: 2, ph: [] });
  ok(st21.releasedSeq === 3 && F.applyRelease(st21, null) === null, '더 작은 rel은 되돌리지 않음, rel 없으면 아무것도 안 함');
  const r3 = F.applyRelease(st21, { seq: 9, ph: ['p-kept'] });
  ok(st21.releasedSeq === 9 && st21.seq === 9 && r3.events === 2 && st21.exports[1].confirmed && st21.recoveredPhotos.includes('p-kept'),
     'PC가 아는 번호가 휴대폰 번호보다 크면(오래된 백업 복원 등) 다음 기록 번호도 그 뒤로 — PC에 있는 번호를 다시 쓰지 않음');
}

// 22) 백업 복원: seq = max(지금, 백업), PC 연결 방식은 반영 상태 유지·기록 합침 → 복원 뒤 새 기록을 PC가 충돌 없이 받음 ---------
{
  const sid = opened.payload.stops[1].request_id;
  const mkEv = (n) => ({ event_id: crypto.randomUUID(), seq: n, request_id: sid, assign_ver: opened.payload.assign_ver, base_req_ver: 1, kind: 'CONTACT', body: { result: 'REACHED' }, ts: new Date().toISOString() });
  const send = async (events, tag) => {
    const head = { btype: P.TYPE_RESULT, bundleId: P.randomBytes(16), deviceId, assignVer: opened.payload.assign_ver, dataVer: 1, signerKeyId: await P.keyId(signRaw) };
    const s = await P.seal({ schema: 'dg.result/1', work_date: opened.payload.work_date, events: events.map(({ ts, ...e }) => ({ ...e, device_ts: ts })), photos: [] }, head, pcKexPub, dev.sign.privateKey);
    const f = join(WORK, `restore-${tag}.dgr`); writeFileSync(f, s.bytes); return f;
  };
  // 이 기기는 4) 에서 1·2번을 보냈다. 백업은 2번까지(모두 반영), 그 뒤 3·4번을 보내 PC가 가져감(반영 코드는 아직)
  const e1 = { ...mkEv(1), event_id: result.events[0].event_id }, e2 = { ...mkEv(2), event_id: result.events[1].event_id };
  const bak = { mode: 'PC', seq: 2, releasedSeq: 2, events: [e1, e2], exports: [{ from: 1, to: 2, code: sealed.receipt, confirmed: true }] };
  const e3 = mkEv(3), e4 = mkEv(4);
  const cur = { mode: 'PC', seq: 4, releasedSeq: 2, events: [e1, e2, e3, e4], exports: [...bak.exports, { from: 3, to: 4, code: 'CCCC4444', confirmed: false }] };
  ok(py('import-result', await send([e3, e4], 'a')).includes('"applied": 2'), '복원 전: 3·4번 PC로 감');
  // 예전 복원(백업으로 덮어씀)이면 다음 기록이 3번 → PC에 이미 있는 번호라 가져오기 실패
  const naiveNext = { ...mkEv(bak.seq + 1) };
  const naiveFile = await send([naiveNext], 'naive');
  let naiveOut; try { naiveOut = py('import-result', naiveFile); } catch (e) { naiveOut = 'FAIL ' + (e.stdout || '') + (e.stderr || ''); }
  const warnOf = (id) => pyEval(`from dgpc import store, service as S
c = store.connect()
r = S.one(c, "SELECT * FROM result_event WHERE event_id=?", ("${id}",))
print((r or {}).get("warning") or "")`);
  ok(/^FAIL/.test(naiveOut) || /순번/.test(warnOf(naiveNext.event_id)), '(비교) 백업으로 덮어쓰면 다음 기록이 PC에 있는 번호(3번)를 다시 씀 → PC가 순번 재사용 경고(이전 PC는 가져오기 실패)');
  const m = F.mergeRestore(cur, bak);
  ok(m.seq === 4 && m.releasedSeq === 2 && m.events.length === 4 && m.exports.length === 2, `합친 복원: seq ${m.seq}(= max), 반영 상태·기록 4건·결과 파일 2개 유지`);
  const e5 = mkEv(m.seq + 1); m.seq += 1; m.events.push(e5);
  const unsentNow = m.events.filter((e) => e.seq > m.releasedSeq);
  const out22 = py('import-result', await send(unsentNow, 'b'));
  ok(out22.includes('"applied": 1') && out22.includes('"skipped_duplicate": 2') && out22.includes('"conflict": 0') && !warnOf(e5.event_id),
     '복원 → 새 기록(5번) → PC 가져오기: 충돌 0·순번 재사용 없음, 새 기록 1건 반영, 이미 받은 3·4번은 중복으로 건너뜀');
  // 단독 방식: 백업으로 바꾸되 seq만 지킴. 같은 번호의 다른 기록은 뒤로 옮김
  const solo = F.mergeRestore({ mode: 'SOLO', seq: 9, events: [] }, { mode: 'SOLO', seq: 3, events: [mkEv(1)], requests: [{ request_id: 'x' }] });
  ok(solo.seq === 9 && solo.requests.length === 1 && solo.events.length === 1, '단독 방식 복원: 접수·기록은 백업 것, 기록 번호는 max(지금, 백업)');
  const a = mkEv(5), b = { ...mkEv(5), event_id: 'other' };
  const clash = F.mergeRestore({ mode: 'PC', seq: 5, releasedSeq: 4, events: [b] }, { mode: 'PC', seq: 5, releasedSeq: 4, events: [a] });
  ok(clash.events.find((e) => e.event_id === a.event_id).seq === 5 && clash.events.find((e) => e.event_id === 'other').seq === 6 && clash.seq === 6,
     '서로 다른 기록이 같은 번호면 백업 쪽을 그 번호에 두고 나머지는 뒤 번호로');
  ok(isGenStr(clash.gen) && clash.events.find((e) => e.event_id === 'other').gen === clash.gen && clash.gens.at(-1).start === 6 && clash.genRestored,
     '복원하면 새 세대(다음 번호부터), 번호를 옮긴 기록은 새 세대로');

  // 22-1) 기록 세대(gen): 오래된 백업으로 복원 뒤 PC가 본 번호를 다시 써도 목록의 rel로 '받음' 처리되지 않음 (검토 지적 시나리오)
  const send2 = async (events, gens, tag) => {
    const head = { btype: P.TYPE_RESULT, bundleId: P.randomBytes(16), deviceId, assignVer: opened.payload.assign_ver, dataVer: 1, signerKeyId: await P.keyId(signRaw) };
    const body = { schema: 'dg.result/1', work_date: opened.payload.work_date, events: events.map(({ ts, ...e }) => ({ ...e, device_ts: ts })), gens, photos: [] };
    const s2 = await P.seal(body, head, pcKexPub, dev.sign.privateKey);
    const f = join(WORK, `gen-${tag}.dgr`); writeFileSync(f, s2.bytes); return f;
  };
  const devUuid = P.uuidStr(deviceId);
  // PC → 휴대폰 목록 rel: PC가 만든 값을 dgproto로 압축·휴대폰 normRel로 읽은 것(실제 경로와 같게)
  const relNow = () => P.normRel(JSON.parse(pyEval(`import json, dgproto as P
from dgpc import store, service as S
c = store.connect()
print(json.dumps(P.norm_rel(S.release_info(c, "${devUuid}"))))`)));
  const addEv = (st) => { st.seq += 1; const e = { ...mkEv(st.seq), gen: F.ensureGen(st) }; st.events.push(e); return e; };
  const phA = { mode: 'PC', seq: m.seq + 1, releasedSeq: m.seq + 1, events: [], exports: [] };  // 위 기록(1~5번, 세대 없음) 다음부터 쓰는 새 앱
  const legacyTop = phA.seq;
  const gA = F.ensureGen(phA);
  for (let i = 0; i < 20; i++) addEv(phA);  // 세대 A: legacyTop+1 .. legacyTop+20
  const bakA = JSON.parse(JSON.stringify({ ...phA, seq: legacyTop + 10, events: phA.events.slice(0, 10), releasedSeq: legacyTop }));  // 10번째까지 든 백업
  ok(py('import-result', await send2(phA.events, F.gensOf(phA, phA.events), 'a')).includes('"applied": 20') && F.gensOf(phA, phA.events).join() === `${gA},${legacyTop + 1}`,
     `세대 A 기록 20건(${legacyTop + 1}~${legacyTop + 20}) PC로, 결과 파일 머리 gens = [[A, 첫 번호]]`);
  // 휴대폰 자료를 잃음 → 새 휴대폰 상태(처음 세대) → 백업 복원: 새 세대 B, 다음 번호는 백업 끝 다음(PC가 A로 이미 본 번호)
  const fresh = { mode: 'PC', seq: 0, releasedSeq: 0, events: [], exports: [] }; F.ensureGen(fresh);
  const phB = F.mergeRestore(fresh, bakA);
  const e11 = addEv(phB);
  ok(phB.gen !== gA && phB.genRestored && e11.seq === legacyTop + 11 && e11.gen === phB.gen && phB.gens.find((x) => x.gen === phB.gen).start === legacyTop + 11,
     `복원 → 새 세대 B(첫 번호 ${legacyTop + 11}), 새 기록 ${e11.seq}번은 세대 B`);
  const rel1 = relNow();
  ok(rel1.g.some((x) => x[0] === gA && x[1] === legacyTop + 20) && !rel1.g.some((x) => x[0] === phB.gen), `PC rel.g = [[A, ${legacyTop + 20}]] (B는 아직 없음)`);
  const before11 = F.unsentInfo(phB.events, phB.releasedSeq).count;
  const r22 = F.applyRelease(phB, rel1);
  ok(F.unsentInfo(phB.events, phB.releasedSeq).count === 1 && phB.events.filter((e) => e.seq > phB.releasedSeq)[0].event_id === e11.event_id && r22.events === before11 - 1,
     `목록의 rel(A: ${legacyTop + 20})을 받아도 세대 B의 ${e11.seq}번은 미전송 그대로(PC가 받지 않은 기록을 반영됨·개인정보 지움으로 처리하지 않음), 세대 A 기록만 반영`);
  ok(phB.seq === legacyTop + 20 && phB.gen !== e11.gen && phB.gens.at(-1).start === legacyTop + 21,
     'PC가 아는 번호가 더 크면 다음 기록은 그 뒤 번호로, 지금 세대에 기록이 있으므로 새 세대로(세대 안 번호는 빈틈없이)');
  const pend = phB.events.filter((e) => e.seq > phB.releasedSeq);
  ok(py('import-result', await send2(pend, F.gensOf(phB, pend), 'b')).includes('"applied": 1'), '미전송 기록(세대 B) 결과 파일로 PC에 감');
  const rel2 = relNow();
  ok(rel2.g.some((x) => x[0] === e11.gen && x[1] === legacyTop + 11), `PC rel.g에 [B, ${legacyTop + 11}]`);
  const r22b = F.applyRelease(phB, rel2);
  ok(r22b.events === 1 && F.unsentInfo(phB.events, phB.releasedSeq).count === 0 && phB.releasedSeq === phB.seq, `PC가 가져온 뒤 목록을 받으면 ${e11.seq}번 반영됨`);
  const e21 = addEv(phB);
  ok(e21.seq === legacyTop + 21 && F.unsentInfo(phB.events, phB.releasedSeq).count === 1, '다음 기록은 새 세대 첫 번호, 미전송');

  // 22-3) 기록이 서로 다른 휴대폰에 복원: 한쪽의 '반영된 번호'(releasedSeq)를 다른 쪽 기록에 적용하지 않는다.
  //       복원 뒤에도 양쪽의 미반영 기록이 모두 미전송으로 남고, 그 결과 파일을 PC가 받아 반영하며, 목록의 rel로 반영 확인까지 된다.
  const pendingOf = (st) => st.events.filter((e) => e.seq > st.releasedSeq);
  const sendPending = async (st, tag) => { const pend = pendingOf(st); return py('import-result', await send2(pend, F.gensOf(st, pend), tag)); };
  // base번까지 쓰고 모두 반영된 휴대폰에서 n건을 더 기록한 상태. 이 시험은 한 기기 번호로 여러 경우를 이어 가므로, 뒤 경우는 앞 경우의
  // 마지막 번호 뒤에서 시작한다(PC는 첫 번호가 큰 세대를 최근 세대로 보고 최근 몇 세대만 rel.g에 싣는다).
  const newPhone = (n, base = 0) => { const st = { mode: 'PC', seq: base, releasedSeq: base, events: [], exports: [] }; F.ensureGen(st); for (let i = 0; i < n; i++) addEv(st); return st; };
  const idsOf = (list) => list.map((e) => e.event_id).sort().join();
  // 옛 휴대폰: 남은 기록(e21)까지 PC 반영을 확인하고 [오늘 자료 정리]를 한 뒤의 백업 — 기록은 없고 번호·반영 번호만 남는다(export.js cleanup)
  ok((await sendPending(phB, 'c')).includes('"applied": 1') && F.applyRelease(phB, relNow()).events === 1 && !pendingOf(phB).length, '(준비) 옛 휴대폰의 남은 기록까지 PC 반영 확인');
  const cleaned = JSON.parse(JSON.stringify({ ...phB, events: [], exports: [], releasedSeq: phB.seq }));
  // (가) 대체 휴대폰이 5건을 기록(1~5번, 미전송, 결과 파일은 만들었지만 PC 확인 전) → 옛 휴대폰의 정리 뒤 백업을 복원
  const spare = newPhone(5);
  spare.exports = [{ from: 1, to: 5, code: 'SPARE234', confirmed: false }];
  const mGa = F.mergeRestore(spare, cleaned);
  ok(mGa.releasedSeq === cleaned.seq && idsOf(pendingOf(mGa)) === idsOf(spare.events),
     `(가) 지금 휴대폰의 미전송 5건은 복원 뒤에도 미전송 (미전송 ${pendingOf(mGa).length}건, 반영 번호 ${mGa.releasedSeq})`);
  ok(pendingOf(mGa).every((e) => e.gen === mGa.gen && e.seq > cleaned.seq) && mGa.seq === cleaned.seq + 5 && mGa.gens.find((x) => x.gen === mGa.gen).start === cleaned.seq + 1,
     '(가) 백업의 반영 번호 이하에 놓이던 미반영 기록은 맨 뒤 번호·새 세대로 옮김');
  ok(!mGa.exports.some((x) => x.code === 'SPARE234') && F.outboxInfo(mGa.events, mGa.releasedSeq, mGa.exports).toSend === 5,
     '(가) 옮긴 기록을 담았던 미확인 결과 파일은 확인됨으로 만들지 않고 거둠 → 5건 모두 보낼 기록');
  const outGa = await sendPending(mGa, 'ga');
  ok(outGa.includes('"applied": 5') && outGa.includes('"conflict": 0'), '(가) 복원 뒤 결과 파일 → PC가 5건 반영');
  ok(F.applyRelease(mGa, relNow()).events === 5 && !pendingOf(mGa).length, '(가) 다음 목록의 rel로 5건 반영 확인');
  // (나) 백업에 미전송 기록(3~6번째)이 있고, 지금 휴대폰은 그 뒤 8번째 번호까지 반영 확인·정리를 마침 → 그 백업을 복원
  const n0 = mGa.seq;
  const oldPh = newPhone(6, n0);
  ok(py('import-result', await send2(oldPh.events.slice(0, 2), F.gensOf(oldPh, oldPh.events), 'nb0')).includes('"applied": 2'), '(준비) 백업 전: 1·2번째 기록은 PC 반영');
  const bakNa = JSON.parse(JSON.stringify({ ...oldPh, releasedSeq: n0 + 2, exports: [{ from: n0 + 3, to: n0 + 6, code: 'BACKUP34', confirmed: false }] }));
  const curNa = newPhone(0, n0 + 8);
  const mNa = F.mergeRestore(curNa, bakNa);
  ok(mNa.releasedSeq === n0 + 8 && idsOf(pendingOf(mNa)) === idsOf(bakNa.events.slice(2)),
     `(나) 백업의 미전송 4건은 복원 뒤에도 미전송 (미전송 ${pendingOf(mNa).length}건, 반영 번호 ${mNa.releasedSeq})`);
  ok(mNa.events.filter((e) => e.seq <= n0 + 8).length === 2 && pendingOf(mNa).every((e) => e.gen === mNa.gen && e.seq > n0 + 8) && !mNa.exports.some((x) => x.code === 'BACKUP34'),
     '(나) 백업에서 반영된 두 건은 제자리, 미반영 4건은 맨 뒤 번호·새 세대로, 미확인 결과 파일은 거둠');
  const outNa = await sendPending(mNa, 'na');
  ok(outNa.includes('"applied": 4') && outNa.includes('"conflict": 0'), '(나) 복원 뒤 결과 파일 → PC가 4건 반영');
  ok(F.applyRelease(mNa, relNow()).events === 4 && !pendingOf(mNa).length, '(나) 다음 목록의 rel로 4건 반영 확인');
  // (다) 같은 세대의 앞 번호만 옮기면 남은 뒤 번호는 PC에서 '세대 첫 번호부터 빠짐없이'가 되지 못해 목록의 rel로 반영 확인이 멈춘다
  //      → 옮긴 번호 뒤의 같은 세대 미반영 기록도 함께 옮긴다.
  const n1 = mNa.seq;
  const spare2 = newPhone(6, n1);
  const mDa = F.mergeRestore(spare2, JSON.parse(JSON.stringify({ ...cleaned, seq: n1 + 3, releasedSeq: n1 + 3 })));
  ok(mDa.releasedSeq === n1 + 3 && idsOf(pendingOf(mDa)) === idsOf(spare2.events), '(다) 백업의 반영 번호 위아래에 걸친 미전송 6건 모두 미전송');
  ok((await sendPending(mDa, 'da')).includes('"applied": 6'), '(다) 복원 뒤 결과 파일 → PC가 6건 반영');
  const relDa = F.applyRelease(mDa, relNow());
  ok(relDa.events === 6 && !pendingOf(mDa).length, `(다) 다음 목록의 rel로 6건 모두 반영 확인 (반영 ${relDa.events}건, 남은 미전송 ${pendingOf(mDa).length}건)`);
  // 반영 확인을 기다리던 결과 파일: 그 파일에 든 기록이 제자리에 있으면 그대로 확인 대기, 반영 코드도 그대로 쓸 수 있다
  const waitPh = newPhone(4); waitPh.releasedSeq = 2; waitPh.exports = [{ from: 3, to: 4, code: 'WAIT3456', confirmed: false }];
  const mWait = F.mergeRestore(waitPh, JSON.parse(JSON.stringify({ ...waitPh, seq: 2, events: waitPh.events.slice(0, 2), exports: [] })));
  ok(mWait.exports.some((x) => x.code === 'WAIT3456' && !x.confirmed) && F.outboxInfo(mWait.events, mWait.releasedSeq, mWait.exports).waiting === 2 && !waitPh.exports[0].confirmed,
     '같은 휴대폰의 이전 백업 복원: 확인 대기 중이던 결과 파일과 기록은 그대로');
}

// 22-2) rel.g 순수 규칙: 이전(세대 없는) 기록은 복원한 적 없을 때만 rel.seq로, 세대 범위 밖은 반영 안 함 -----------------------------
{
  const ev = (seq, gen) => ({ event_id: 'g' + seq, seq, ...(gen ? { gen } : {}), kind: 'CONTACT', body: {} });
  const base = () => ({ seq: 6, releasedSeq: 0, gen: 'bbbbbbbb', gens: [{ gen: 'aaaaaaaa', start: 4 }, { gen: 'bbbbbbbb', start: 6 }],
    events: [ev(1), ev(2), ev(3), ev(4, 'aaaaaaaa'), ev(5, 'aaaaaaaa'), ev(6, 'bbbbbbbb')], exports: [] });
  const s1 = base();
  F.applyRelease(s1, { seq: 3, ph: [], g: [['aaaaaaaa', 5]] });
  ok(s1.releasedSeq === 5, '이전 기록 1~3번은 rel.seq로, 세대 A 4·5번은 g로 반영, 세대 B 6번은 g에 없어 그대로');
  const s2 = { ...base(), genRestored: true };
  ok(F.applyRelease(s2, { seq: 3, ph: [], g: [['aaaaaaaa', 5], ['bbbbbbbb', 6]] }).events === 0 && s2.releasedSeq === 0,
     '복원한 적 있는 휴대폰: 세대 없는 기록은 rel.seq로 반영하지 않음(그 앞에서 멈춤)');
  const s3 = base();
  F.applyRelease(s3, { seq: 3, ph: [], g: [['aaaaaaaa', 9]] });
  ok(s3.releasedSeq === 5 && s3.seq === 9 && s3.gen !== 'bbbbbbbb', '세대 범위는 휴대폰이 아는 첫 번호부터: A가 9라고 해도 B의 6번은 반영 안 함');
  const s4 = { seq: 3, releasedSeq: 0, gen: 'cccccccc', gens: [{ gen: 'cccccccc', start: 4 }], events: [ev(1), ev(2), ev(3)], exports: [] };
  F.applyRelease(s4, { seq: 3, ph: [], g: [['dddddddd', 7]] });
  ok(s4.releasedSeq === 7 && s4.seq === 7 && s4.gen === 'cccccccc' && s4.gens[0].start === 8, '지금 세대에 기록이 없으면 새 세대 대신 첫 번호만 옮김');
  const s5 = {}; const g5 = F.ensureGen(s5);
  ok(isGenStr(g5) && s5.gens[0].start === 1 && !s5.genRestored && F.ensureGen(s5) === g5, '처음: 세대 만들기(첫 번호 1), 다시 불러도 같은 세대');
  // rel.g 형식: 휴대폰(JS)·PC(Python) 같은 검사, 양방향
  const bad = [[['AAAAAAAA', 1]], [['aaaaaaaa', -1]], [['aaaaaaaa', 1.5]], [['aaaaaaaa']], 'x', Array(17).fill(['aaaaaaaa', 1]), { a: 1 }];
  ok(bad.every((g) => !('g' in P.normRel({ seq: 1, g }))) && P.normRel({ seq: 1, g: bad[0] }).seq === 1
     && JSON.stringify(P.normRel({ seq: 1, g: [['aaaaaaaa', 3], ['bbbbbbbb', 0], ['aaaaaaaa', 5]] }).g) === JSON.stringify([['aaaaaaaa', 5], ['bbbbbbbb', 0]]),
     '휴대폰 normRel: 틀린 g는 g만 뺌(rel은 유지), 같은 세대는 큰 번호');
  const pyG = JSON.parse(pyEval(`import json, dgproto as P
bad = json.loads(${JSON.stringify(JSON.stringify(bad))})
print(json.dumps({"bad": [("g" in P.norm_rel({"seq": 1, "g": g})) for g in bad], "ok": P.norm_rel({"seq": 1, "ph": [], "g": [["aaaaaaaa", 3], ["bbbbbbbb", 0], ["aaaaaaaa", 5]]}),
                  "old": P.norm_rel({"seq": 2, "ph": []})}))`));
  ok(pyG.bad.every((x) => x === false) && JSON.stringify(pyG.ok.g) === JSON.stringify([['aaaaaaaa', 5], ['bbbbbbbb', 0]]) && !('g' in pyG.old),
     'PC norm_rel: 같은 검사·같은 결과, 이전 형식(g 없음)은 g 없이');
  const jsPy = P.normRel(JSON.parse(JSON.stringify(pyG.ok)));
  ok(JSON.stringify(jsPy) === JSON.stringify(pyG.ok) && !('g' in P.normRel(pyG.old)), 'PC가 만든 rel.g를 휴대폰이 같은 값으로 읽음, 이전 형식은 g 없이');
}

// 23) 같은 날 갱신본: 이 휴대폰 기록이 있는 지점을 PC가 재방문처럼 돌려보내도 기록이 그대로 보임 ------------------------------
{
  const it = (id, q) => ({ line_id: id, line_kind: 'RECEIVED', name: '의자', spec: '고정식', unit: 'EA', unit_label: '개', qty: q, qty_received: q, prior_collected: 0, unit_price: 2000, amount: 2000 * q, price_status: 'CONFIRMED', fee_rate_id: 'x' });
  const old = { work_date: '2026-11-05', stops: [{ request_id: 'A', seq: 1, items: [it('a1', 2), it('a2', 1)] }, { request_id: 'B', seq: 2, items: [it('b1', 1)] }] };
  const evs = [{ seq: 1, request_id: 'A', kind: 'ITEM_RESULT', body: { line_id: 'a1', qty_confirmed: 2, qty_collected: 2 } },
    { seq: 2, request_id: 'A', kind: 'ITEM_RESULT', body: { line_id: 'a2', qty_confirmed: 1, qty_collected: 0, reason: 'NOT_PUT_OUT' } },
    { seq: 3, request_id: 'A', kind: 'FIELD_ITEM_ADD', body: { line_id: 'f1', name: '안마기', spec: '', unit: 'EA', unit_label: '개', qty: 1, unit_price: null, price_status: 'PENDING' } },
    { seq: 4, request_id: 'A', kind: 'ITEM_RESULT', body: { line_id: 'a1', qty_confirmed: 3, qty_collected: 2, reason: 'CANNOT_LOAD' } },
    { seq: 5, request_id: 'A', kind: 'ATTEMPT', body: { outcome: 'PARTIAL' } }];
  const before = deriveStop(old.stops[0], evs);
  // PC 중간 반영 뒤 같은 날 목록: A는 재방문, 다 실은 a1 줄은 빠지고 a2는 prior_collected 0, B는 PC에서 재방문(이 휴대폰 기록 없음)
  const pl = { work_date: '2026-11-05', stops: [{ request_id: 'A', seq: 1, revisit: true, items: [{ ...it('a1', 3), qty_received: 2, prior_collected: 2 }, { ...it('a2', 1) },
    { ...it('f1', 1), line_kind: 'FIELD', qty_received: 0, amount: 0, unit_price: null, price_status: 'PENDING' }] }, { request_id: 'B', seq: 2, revisit: true, items: [it('b1', 1)] }] };
  const n = F.carryOver(old, pl, evs);
  const after = deriveStop(pl.stops[0], evs);
  const diff = F.diffDaylist(old, pl);
  ok(n === 1 && !pl.stops[0].revisit && pl.stops[0].items.length === 2 && after.progress === before.progress && after.outcome === 'PARTIAL' && after.lines.length === 3
     && JSON.stringify(after.lines) === JSON.stringify(before.lines) && JSON.stringify(after.fee) === JSON.stringify(before.fee)
     && !(diff.changes.A || []).includes('INFO') && pl.stops[1].revisit === true,
     '같은 날 갱신본: 이 휴대폰이 기록한 지점은 재방문·줄 빠짐으로 바뀌지 않음(기록 그대로, 정보 변경 표시 없음), 기록 없는 지점은 PC 값 그대로');
  // 이 휴대폰이 남긴 재방문 약속을 PC가 방문 약속·도착 예정으로 돌려보낸 것도 '변경'이 아님
  const o2 = { work_date: 'd', stops: [{ request_id: 'C', seq: 1, eta: '09:00', appt: null, items: [it('c1', 1)] }] };
  const p2 = { work_date: 'd', stops: [{ request_id: 'C', seq: 1, eta: '14:00', appt: ['14:00', '16:00'], items: [it('c1', 1)] }] };
  F.carryOver(o2, p2, [{ seq: 9, request_id: 'C', kind: 'REVISIT_APPT', body: { date: '2026-11-06', start: '14:00', end: '16:00' } }]);
  ok(p2.stops[0].appt === null && p2.stops[0].eta === '09:00' && !F.diffDaylist(o2, p2).changes.C, '이 휴대폰의 재방문 약속을 PC가 돌려보낸 방문 약속·시간은 변경으로 표시하지 않음');
  const other = { work_date: '2026-11-06', stops: pl.stops.map((s) => ({ ...s })) };
  ok(F.carryOver(old, other, evs) === 0, '다른 날짜 목록에는 적용하지 않음(재방문은 since_seq로 전날 기록과 나눔)');
}

// 24) 코드 세 가지: 수신 코드 R- · 결과 반영 코드 D- · 사진 회수 코드 P- — 칸이 맞는지 확인 ---------------------------------------------
{
  const known = { RESULT: ['ABCD2345'], PHOTO: ['PQRS6789'], RECEIPT: ['WXYZ2345'] };
  ok(F.parseCode(' d-abcd 2345 ').prefix === 'D' && F.parseCode(' d-abcd 2345 ').code === 'ABCD2345' && F.parseCode('ABCD 2345').prefix === '' && F.parseCode('PPQRS6789').prefix === 'P',
     '코드 정리: 공백·대소문자·앞 글자(D-/P-/R-) 떼기');
  ok(F.checkCode('abcd2345', 'RESULT', known).code === 'ABCD2345' && F.checkCode('D-ABCD2345', 'RESULT', known).code === 'ABCD2345' && F.checkCode('P-PQRS6789', 'PHOTO', known).code === 'PQRS6789',
     '맞는 칸에 넣은 코드는 받음 (앞 글자 있어도·없어도)');
  ok(/사진 회수 코드/.test(F.checkCode('PQRS6789', 'RESULT', known).error) && /결과 반영 코드/.test(F.checkCode('ABCD2345', 'PHOTO', known).error)
     && /수신 코드/.test(F.checkCode('WXYZ2345', 'RESULT', known).error) && /사진 회수 코드/.test(F.checkCode('P-ABCD2345', 'RESULT', known).error)
     && /맞는 결과 반영 코드가 없습니다/.test(F.checkCode('ZZZZ2345', 'RESULT', known).error) && /8자리/.test(F.checkCode('ABC', 'RESULT', known).error),
     '다른 칸 코드(사진↔결과)·수신 코드·다른 앞 글자·모르는 코드·형식 오류는 이유와 함께 거절');
  ok(F.showCode('RESULT', 'ABCD2345') === 'D-ABCD 2345', '표시: D-ABCD 2345');
}

// 25) 결과 반영 뒤 다시 배차한 곳 "ra" · 이 배정에서 끝난 곳 "fd" (선택 키) -------------------------------------------------------------
{
  const id = (n) => `00000000-0000-4000-8000-0000000000${n}`;
  const p25 = JSON.parse(pyEval(`import json, dgproto as P
from dgpc import service as S
it = {"line_id": "${id('a1')}", "fee_rate_id": None, "name": "가상 의자", "spec": "", "unit": "EA", "unit_label": "개", "qty": 3, "qty_received": 3, "prior_collected": 1, "unit_price": None, "amount": None, "price_status": "PENDING"}
base = {"receipt_no": "DG-1", "req_ver": 1, "name": "가상 주민", "phone": "01000000001", "address": "가상로 1", "lat": 35.1, "lon": 126.9, "revisit": True}
p = {"work_date": "2026-11-05", "crew": "가상팀", "assign_ver": 2, "fee_table": {"version_id": S.FEE_TABLE["version_id"]},
     "stops": [{**base, "seq": 1, "request_id": "${id('01')}", "items": [it], "redispatched": "1a2b3c4d"}, {**base, "seq": 2, "request_id": "${id('02')}", "items": [], "finished": True},
               {**base, "seq": 3, "request_id": "${id('03')}", "items": [it]}]}
c = P.compact_daylist(p, S.FEE_ROWS)
print(json.dumps({"c": c, "py": [[s.get("redispatched"), s.get("finished")] for s in P.expand_daylist(c, S.FEE_ROWS)["stops"]]}, ensure_ascii=False))`));
  const c = p25.c, plain = { ...c, s: c.s.map(({ ra, fd, ...x }) => x) };
  ok(c.schema === 'dg.daylist/2' && c.s[0].ra === '1a2b3c4d' && c.s[1].fd === 1 && !('fd' in c.s[0]) && !('ra' in c.s[1]) && !('ra' in c.s[2]) && !('fd' in c.s[2]),
     'PC 압축: 다시 배차한 곳만 "ra"(앞 결과 기록 ID 앞 8자리), 끝난 곳만 "fd", 나머지는 이전 형식 그대로');
  const read = (x) => P.expandDaylist(x, BUILTIN_FEES).stops, e25 = read(c);
  ok(JSON.stringify(e25.map((s) => [s.redispatched ?? null, s.finished ?? null])) === JSON.stringify([['1a2b3c4d', null], [null, true], [null, null]]) && JSON.stringify(p25.py) === JSON.stringify([['1a2b3c4d', null], [null, true], [null, null]]),
     '휴대폰·PC(Python)가 같은 뜻으로 읽음');
  ok(read(plain).every((s) => !('redispatched' in s) && !('finished' in s)) && JSON.stringify(e25.map(({ redispatched, finished, ...s }) => s)) === JSON.stringify(read(plain)),
     '이전 PC의 목록(두 키 없음)은 지금처럼 읽고, 나머지 값은 키가 있든 없든 같음');
  ok(read({ ...c, s: [{ ...c.s[0], ra: 'x' }] })[0].redispatched === undefined && read({ ...c, s: [{ ...c.s[0], ra: 5 }] })[0].redispatched === undefined, '형식이 틀린 "ra"는 없는 것으로 봄');

  const it = (line, qty, prior = 0) => ({ line_id: line, line_kind: 'RECEIVED', name: '의자', spec: '', unit: 'EA', unit_label: '개', qty, qty_received: qty, prior_collected: prior, unit_price: 2000, amount: 2000 * qty, price_status: 'CONFIRMED' });
  const day1 = () => ({ work_date: '2026-11-05', stops: [{ request_id: 'A', seq: 1, name: '가상', items: [it('a1', 3), it('a2', 1)] }] });
  const ev = (seq, kind, body, event_id = `ev-${seq}`) => ({ event_id, seq, request_id: 'A', ts: `2026-11-05T01:${String(Math.floor(seq)).padStart(2, '0')}:00Z`, gen: 'aaaaaaaa', kind, body });
  const r1 = [ev(1, 'STICKER_CHECK', { line_id: 'a1', result: 'MISSING' }), ev(2, 'STICKER_CHECK', { line_id: 'a2', result: 'OK' }), ev(3, 'ITEM_RESULT', { line_id: 'a2', qty_confirmed: 1, qty_collected: 1 }),
    ev(4, 'ITEM_RESULT', { line_id: 'a1', qty_confirmed: 3, qty_collected: 1, reason: 'NO_STICKER' }), ev(5, 'ATTEMPT', { outcome: 'PARTIAL' }, '1a2b3c4d-0000-4000-8000-000000000000')];
  const day2 = (ra = '1a2b3c4d') => ({ work_date: '2026-11-05', stops: [{ request_id: 'A', seq: 2, name: '가상', revisit: true, redispatched: ra, items: [it('a1', 3, 1)] }] });
  const st = { releasedSeq: 5, fieldStops: [] };
  const again = day2(); F.carryOver(day1(), again, r1, st);
  const s2 = again.stops[0], d2 = deriveStop(s2, r1);
  ok(s2.revisit === true && s2.since_seq === 5 && d2.outcome === null && d2.lines.length === 1 && d2.lines[0].qty_collected === 1 && d2.lines[0].reason === '' && d2.progress === 'TODO',
     '다시 배차한 곳: 앞 결과 뒤부터 새 방문으로 셈(남은 품목, 이전 수거 1개에서 이어서)');
  ok(d2.stickers.a1?.result === 'MISSING', '앞 방문에서 없음으로 적은 스티커는 새 방문에도 보임(PC가 확인으로 바꿀 때까지 보류하므로)');
  const both = [...r1, ev(6, 'ITEM_RESULT', { line_id: 'a1', qty_confirmed: 3, qty_collected: 3 }), ev(7, 'ATTEMPT', { outcome: 'DONE', labels_checked: true, labels_from: {} })];
  ok(labelsUnchecked(s2, both).join() === 'a1' && labelsUnchecked(s2, [...r1, ev(5.5, 'STICKER_CHECK', { line_id: 'a1', result: 'OK' }), both[5], ev(7, 'ATTEMPT', { outcome: 'DONE', labels_checked: true, labels_from: { a1: 1 } })]).length === 0,
     '마감 점검: 앞 방문의 없음을 확인으로 바꾸지 않고 실으면 알리고, 바꾸면 알리지 않음');
  const third = day2(); F.carryOver(again, third, both.slice(0, 6), st);
  ok(third.stops[0].since_seq === 5 && deriveStop(third.stops[0], both.slice(0, 6)).lines[0].qty_collected === 3 && JSON.stringify(third.stops[0].day) === JSON.stringify(s2.day),
     '같은 표시의 다음 갱신본: 새 방문에서 적던 기록을 그대로 이어 감');
  const released7 = { releasedSeq: 7, fieldStops: [] };
  const stale = day2(); F.carryOver(again, stale, both, released7);
  ok(F.visitAgain(s2, both, 5) && !F.visitAgain(stale.stops[0], both, 7) && stale.stops[0].since_seq === 5 && deriveStop(stale.stops[0], both).outcome === 'DONE',
     '새 방문의 결과까지 반영된 뒤 읽은 옛 목록의 표시로는 되살리지 않음');
  const late = day2(); F.carryOver(day1(), late, both, released7);
  ok(F.visitAgain(late.stops[0], both, 7) && late.stops[0].since_seq === 7 && deriveStop(late.stops[0], both).outcome === null,
     '새 목록을 받기 전에 같은 곳을 또 적어 PC 충돌함에 남은 결과가 있어도, 다시 배차했으면 그 뒤부터 새 방문');
  const unknown = day2('ffffffff'); F.carryOver(day1(), unknown, r1, st);
  ok(!F.visitAgain(unknown.stops[0], r1, 5) && deriveStop(unknown.stops[0], r1).outcome === 'PARTIAL', '이 휴대폰에 없는 결과를 가리키면 지금처럼(기록 그대로)');
  const fromField = day2(); F.carryOver({ work_date: '2026-11-05', stops: [] }, fromField, r1, { releasedSeq: 5, fieldStops: day1().stops });
  ok(fromField.stops[0].since_seq === 5 && fromField.stops[0].day.items.length === 2, '이 휴대폰에서 접수한 곳이 처음으로 목록에 실려 다시 배차된 경우도 같음');

  const list = { stops: [{ request_id: 'A', seq: 1, revisit: true, finished: true, items: [] }, { request_id: 'B', seq: 2, revisit: true, finished: true, items: [], unload_after: { label: '가상 반입지', lat: 35.1, lon: 126.9 } },
    { request_id: 'C', seq: 3, revisit: true, items: [] }, { request_id: 'D', seq: 4, items: [] }] };
  const kept = structuredClone(list), n25 = F.dropFinished(kept, r1);
  ok(n25 === 1 && kept.stops.map((s) => s.request_id).join() === 'A,C,D' && kept.stops[0].unload_after.label === '가상 반입지' && kept.stops[2].seq === 4,
     '끝난 곳 빼기: 기록이 없는 끝난 곳만 뺌(기록 있는 곳, 표시 없이 품목만 빈 곳은 그대로), 그 뒤 하차는 앞 지점으로, 순번은 그대로');
  const onlyDone = { stops: [{ ...structuredClone(list.stops[1]), unload_after: { final: true, label: '가상 반입지', depot: { lat: 35, lon: 126 }, stop_count: 2 } }] };
  ok(F.dropFinished(onlyDone, []) === 1 && !onlyDone.stops.length && !onlyDone.final_unload, '모두 끝났으면 빈 목록');
  // 독립 검토에서 나온 것: 앞 결과 뒤의 사진·위치, 어제 간 집을 하루 중에 넣은 목록, 전화만 한 끝난 곳, 다른 팀이 실은 짐
  const after = [...r1, ev(6, 'PHOTO_META', { photo_id: 'p1' }), ev(7, 'LOCATION_FIX', { pii_purged: true }), ev(8, 'REVISIT_APPT', { date: '2026-11-05', start: '15:00', end: null }), ev(9, 'FIELD_MEMO', { pii_purged: true })];
  const located = day2(); Object.assign(located.stops[0], { lat: 35.1, lon: 126.9 }); F.carryOver(day1(), located, after, { releasedSeq: 9 });
  const dl = deriveStop(located.stops[0], after);
  ok(dl.photos.length === 0 && dl.progress === 'TODO' && dl.appt?.start === '15:00' && dl.stickers.a1?.result === 'MISSING', '앞 결과 뒤에 저장된 사진은 새 방문의 사진으로 세지 않고, 그 뒤 정한 약속은 이어 감');
  ok(dl.loc?.lat === 35.1 && dl.memos.length === 0, '개인정보를 지운 위치·메모 기록은 목록의 좌표를 덮거나 빈 줄로 남지 않음');
  ok(deriveStop({ ...located.stops[0], since_seq: 0 }, after).loc?.lat === 35.1, '다시 배차하지 않은 곳도 지운 위치 기록 대신 목록 좌표');
  const started = [...r1, ev(6, 'ARRIVE', {}), ev(7, 'PHOTO_META', { photo_id: 'p2' })], open2 = day2(); F.carryOver(day1(), open2, started, { releasedSeq: 7 });
  ok(open2.stops[0].since_seq === 5 && deriveStop(open2.stops[0], started).photos.length === 1, '새 목록을 받기 전에 다시 도착해 찍은 사진은 새 방문의 것');
  const unsentPhoto = day2(); F.carryOver(day1(), unsentPhoto, after, { releasedSeq: 5 });
  ok(unsentPhoto.stops[0].since_seq === 5, '아직 PC에 반영되지 않은 기록은 앞 방문으로 넘기지 않음');

  const morning = (extra) => ({ work_date: '2026-11-05', ...extra, stops: [{ request_id: 'B', seq: 1, items: [it('b1', 1)], since_seq: 5 }] });
  const added = () => ({ work_date: '2026-11-05', stops: [{ request_id: 'B', seq: 1, items: [it('b1', 1)] }, { request_id: 'A', seq: 2, revisit: true, items: [it('a1', 3, 1)] }] });
  for (const [name, old] of [['하루 시작 번호가 있는 목록', morning({ day_since_seq: 5 })], ['이전 앱이 저장한 목록', morning()]]) {
    const pl = added(); F.carryOver(old, pl, r1, { releasedSeq: 5 });
    const d = deriveStop(pl.stops[1], r1);
    ok(d.outcome === null && d.progress === 'TODO' && d.lines[0].qty_collected === 1, `어제 간 집을 오늘 하루 중에 넣은 갱신본: 어제 결과로 끝난 곳이 되지 않음(${name})`);
    const next = added(); F.carryOver(pl, next, r1, { releasedSeq: 5 });
    ok(next.stops[1].since_seq === 5 && next.day_since_seq === 5, `그다음 갱신본도 같음(${name})`);
  }
  const today = added(); F.carryOver(morning({ day_since_seq: 5 }), today, r1, { releasedSeq: 5, fieldStops: [{ ...day1().stops[0], planned_date: '2026-11-05' }] });
  ok(deriveStop(today.stops[1], r1).outcome === 'PARTIAL', '오늘 이 휴대폰에서 접수한 곳은 목록을 받기 전에 적은 결과를 그대로 셈');

  const called = [{ ...ev(3, 'DIAL_INTENT', {}), request_id: 'B' }], calledList = structuredClone(list), unsentCall = structuredClone(list);
  ok(F.dropFinished(calledList, called, 3) === 2 && calledList.stops.map((s) => s.request_id).join() === 'C,D', '끝난 곳에 전화한 기록만 있으면(반영됨) 뺌');
  ok(F.dropFinished(unsentCall, called, 2) === 1 && unsentCall.stops.some((s) => s.request_id === 'B'), '아직 보내지 않은 전화 기록이 있으면 그대로 둠');

  const back = day2(); Object.assign(back.stops[0], { items: [it('a1', 3, 2)] }); F.carryOver(day1(), back, r1, st);   // 다른 팀이 1개를 더 실은 뒤 돌아옴
  const nothing = [...r1, ev(7, 'ITEM_RESULT', { line_id: 'a1', qty_confirmed: 3, qty_collected: 2 }), ev(8, 'ATTEMPT', { outcome: 'PARTIAL' })];
  const more = [...r1, ev(7, 'ITEM_RESULT', { line_id: 'a1', qty_confirmed: 3, qty_collected: 3 }), ev(8, 'ATTEMPT', { outcome: 'DONE' })];
  ok(!loadedSince(back.stops[0], nothing, r1) && loadedSince(back.stops[0], more, r1) && loadedSince(back.stops[0], nothing, []),
     '하차 뒤의 짐: 다른 팀이 실은 수량은 세지 않고, 이 팀이 더 실은 것과 하차하지 않은 앞 방문의 짐은 셈');
  const entered = day2(); Object.assign(entered.stops[0], { pc_collection_ver: 2, items: [it('a1', 3, 2)] }); F.carryOver(day1(), entered, r1, st);   // 사무실이 1개를 더 입력하고 다시 배차
  const idle = [...r1, ...[ev(7, 'ITEM_RESULT', { line_id: 'a1', qty_confirmed: 3, qty_collected: 2, pc_collection_ver: 2 }), ev(8, 'ATTEMPT', { outcome: 'PARTIAL', pc_collection_ver: 2 })].map((e) => ({ ...e, base_req_ver: 2 }))];
  ok(loadedSince(entered.stops[0], idle, []) && !loadedSince(entered.stops[0], idle, r1), '앞 방문에서 실은 짐은 그 뒤 PC 수거 입력이 있어도 하차할 때까지 셈');
  const added2 = day2(); added2.stops[0].items.push(it('b1', 1)); F.carryOver(day1(), added2, r1, st);   // 하차 뒤 품목을 더해 다시 배차 → 그 품목만 싣고 또 다시 배차
  const second = [...r1, ev(7, 'ITEM_RESULT', { line_id: 'b1', qty_confirmed: 1, qty_collected: 1 }), ev(8, 'ATTEMPT', { outcome: 'PARTIAL' }, '2b3c4d5e-0000-4000-8000-000000000000')];
  const thrice = day2('2b3c4d5e'); F.carryOver(added2, thrice, second, { releasedSeq: 8 });
  const none = [...second, ev(9, 'ITEM_RESULT', { line_id: 'a1', qty_confirmed: 3, qty_collected: 1 }), ev(10, 'ATTEMPT', { outcome: 'PARTIAL' })];
  // 수량 기록에 싣는 '어디서부터 셌는지': 목록의 앞 수거분, 그 방문이 시작된 순번, 이어 센 앞 기록
  const from = (stop, events) => countedFrom(stop, 'a1', events);
  const cont = [...r1, ev(7, 'ITEM_RESULT', { line_id: 'a1', qty_confirmed: 3, qty_collected: 2 }, 'c0c0c0c0-1111')];
  const one = r1.filter((e) => e.kind === 'ITEM_RESULT').pop();
  ok(JSON.stringify(from(day1().stops[0], [])) === '{"qty":0,"seq":0}' && from(day1().stops[0], r1).id === one.event_id.slice(0, 8)
    && JSON.stringify(from(back.stops[0], r1)) === `{"qty":2,"seq":${back.stops[0].since_seq}}` && from(back.stops[0], cont).id === 'c0c0c0c0'
    && from({ ...back.stops[0], pc_collection_ver: 5 }, cont).id === undefined && from(day1().stops[0], [ev(1, 'ITEM_RESULT', { line_id: 'zz' })]).id === undefined,
    '수량 기록이 이어 센 앞 수거분·순번·앞 기록을 적고, 앞 방문·다른 품목·PC 입력 전의 기록은 이어 세지 않음');
  ok(thrice.stops[0].since_seq === 8 && loadedSince(thrice.stops[0], none, r1), '두 번 다시 배차한 사이에 더한 품목을 실은 것도 하차할 짐으로 셈');
}

console.log(`\n통과 ${passed}개`);
