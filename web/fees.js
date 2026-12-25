// 품목 검색과 수수료·잔량 계산 (순수 함수, 화면과 분리해 테스트 가능)
// 계산 규칙은 PC(pc/dgpc/derive.py)와 같다: data/derive_vectors.json 공통 벡터로 양쪽을 함께 시험한다.
import { LABELS } from './labels-data.js';

const norm = (s) => (s || '').toLowerCase().replace(/\s+/g, '');

// 검색: 단어별 AND, 동의어는 공식 명칭으로 바꿔서 비교. 검색어는 어디에도 전송·저장하지 않는다.
// 초성 검색: "ㅈㄹ" → 장롱, "ㅅㅍ" → 소파. 초성만으로 된 낱말은 대상의 초성 문자열과 비교한다.
const CHO = 'ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ';
export const isChosung = (t) => /[ㄱ-ㅎ]/.test(t) && /^[ㄱ-ㅎ0-9a-z.]+$/i.test(t);
export function chosungOf(s) {
  let out = '';
  for (const ch of s || '') {
    const c = ch.charCodeAt(0) - 0xac00;
    out += c >= 0 && c < 11172 ? CHO[Math.floor(c / 588)] : ch;
  }
  return out;
}
export function matchText(hay, query) {
  // 띄어쓰기로 나눈 낱말이 모두 들어 있어야 한다. 초성 낱말은 초성끼리 비교.
  const h = norm(hay), hc = chosungOf(h);
  return (query || '').trim().split(/\s+/).filter(Boolean).every((t) => { const n = norm(t); return isChosung(n) ? hc.includes(n) : h.includes(n); });
}

export function searchFees(table, query) {
  const q = (query || '').trim();
  if (!q || !table) return [];
  const aliases = table.aliases || {};
  let tokens = [];
  for (const t of q.split(/\s+/)) {
    const alias = aliases[t] || aliases[norm(t)];
    tokens = tokens.concat(alias ? alias.split(/\s+/) : [t]);
  }
  tokens = tokens.map(norm).filter(Boolean);
  const out = [];
  table.rows.forEach((r, order) => {
    const name = norm(r.name), hay = norm(`${itemLabel(r)} ${r.category || ''}`), hayC = chosungOf(hay), nameC = chosungOf(name);
    if (!tokens.every((t) => (isChosung(t) ? hayC.includes(t) : hay.includes(t)))) return;
    const rank = tokens.some((t) => t === name || t === nameC) ? 0 : tokens.some((t) => (isChosung(t) ? nameC.startsWith(t) : name.includes(t))) ? 1 : 2;
    out.push({ row: r, rank, order });
  });
  return out.sort((a, b) => a.rank - b.rank || a.order - b.order).map((x) => x.row);
}

// 품목 이름과 규격을 한 문구로. 규격이 비면(null·없음·빈칸) 이름만 — 복원한 옛 자료·요금표 밖 품목에서 'null'이 문구에 섞이지 않게 한다
export const itemLabel = (item, sep = ' ') => [item?.name, item?.spec].map((v) => (v == null ? '' : String(v).trim())).filter(Boolean).join(sep);
export const won = (n) => (n == null ? '미확정' : n.toLocaleString('ko-KR') + '원');
export const qtyText = (count, unit = '개') => unit.endsWith('당') ? `${unit} ${count}` : `${count}${unit}`;

// 익숙한 이름을 누르면 검색과 같은 공식 규격만 보여 준다(예: 소파 → 응접세트의 소파 규격).
export function quickFeeChoices(table) {
  const options = [], seen = new Set();
  function add(label, matches) {
    const first = matches[0];
    if (!first) return;
    const key = JSON.stringify([first.category, first.name]);
    if (seen.has(key)) return;
    seen.add(key);
    options.push({label, first, rows:matches.filter(r => r.category === first.category && r.name === first.name)});
  }
  for (const label of ['소파', '장롱', '매트리스', '의자', '책상', '냉장고', '세탁기', '식탁']) add(label, searchFees(table, label));
  for (const row of table.rows) {
    if (options.length >= 8) break;
    add(row.name, table.rows.filter(r => r.category === row.category && r.name === row.name));
  }
  return options;
}

// 접수 저장 없이 현재 요금표로 계산한다. 확인 대기 행과 서로 다른 부과 단위를 보존한다.
export function quoteFees(table, items) {
  const rows = new Map((table?.rows || []).map((r) => [r.id, r]));
  const qtyByUnit = {};
  let confirmedSubtotal = 0, pendingCount = 0;
  const lines = items.map((item) => {
    const row = rows.get(item.fee_rate_id);
    if (!row) throw new Error('요금표에서 찾을 수 없는 품목입니다. 삭제한 뒤 다시 골라 주세요.');
    const qty = typeof item.qty === 'number' || typeof item.qty === 'string' ? Number(item.qty) : NaN;
    if (!Number.isInteger(qty) || qty < 1 || qty > 9999) throw new Error('수량은 1~9999 사이의 정수로 입력해 주세요.');
    const confirmed = row.status === 'CONFIRMED' && Number.isSafeInteger(row.price) && row.price >= 0;
    const amount = confirmed ? row.price * qty : null;
    if (confirmed && !Number.isSafeInteger(amount + confirmedSubtotal)) throw new Error('계산할 수 있는 금액 범위를 넘었습니다. 수량을 확인해 주세요.');
    if (confirmed) confirmedSubtotal += amount; else pendingCount++;
    const unit = row.unit_label || '개';
    qtyByUnit[unit] = (qtyByUnit[unit] || 0) + qty;
    return { fee_rate_id: row.id, name: row.name, spec: row.spec, qty, unit_label: unit,
      unit_price: confirmed ? row.price : null, amount };
  });
  return { lines, version: table?.version_id || '', qtyByUnit, confirmedSubtotal, pendingCount, total: pendingCount ? null : confirmedSubtotal };
}

export function feeQuoteText(quote, source = '') {
  return ['수수료 계산 (감면 전)', `요금표 ${quote.version}`, source,
    ...quote.lines.map((line) => `${itemLabel(line)} · ${line.qty}${line.unit_label} · ${line.amount == null ? '금액 확인 대기' : `${won(line.unit_price)} × ${line.qty} = ${won(line.amount)}`}`),
    quote.pendingCount ? `확정 소계 ${won(quote.confirmedSubtotal)}\n합계 금액 확인 대기 (${quote.pendingCount}종)` : `합계 ${won(quote.total)}`,
  ].filter(Boolean).join('\n');
}

// since_seq: 새 날짜 목록을 받은 시점, 또는 같은 날 다시 배차한 곳의 앞 결과. 그 전 기록은 재방문 상태 계산에 넣지 않는다(이전 수거분은 prior_collected로 옴)
// marks: 새 방문에도 이어 갈 같은 날 앞 방문의 기록. 없음·불일치로 적은 스티커(PC가 확인으로 바꿀 때까지 보류)와 결과 뒤에 정한 재방문 약속(field.js carryOver)
const before = (stop, e) => e.seq <= (stop.since_seq || 0);
function currentEvents(stop, events) {
  return events.filter((e) => e.request_id === stop.request_id && (!before(stop, e) || stop.marks?.includes(e.seq))
    && (!(stop.pc_collection_ver && ['ITEM_RESULT', 'ATTEMPT', 'FIELD_ITEM_ADD', 'LOCATION_FIX', 'REVISIT_APPT'].includes(e.kind))
      || e.base_req_ver >= stop.pc_collection_ver && e.body?.pc_collection_ver === stop.pc_collection_ver));
}
// 품목 수량(누계)을 어디서부터 셌는지: 목록에 실려 온 앞 수거분, 이 방문이 시작된 순번, 이어 센 앞 기록.
// PC가 이 휴대폰이 모르는 수거분(목록을 보낸 뒤 반영된 다른 팀·어제 결과)을 이 수량으로 덮지 않게 결과에 함께 싣는다.
export function countedFrom(stop, lineId, events) {
  const last = currentEvents(stop, events).filter((e) => e.kind === 'ITEM_RESULT' && e.body?.line_id === lineId).pop();
  return { qty: stop.items?.find((it) => it.line_id === lineId)?.prior_collected || 0, seq: stop.since_seq || 0, ...(last ? { id: last.event_id.slice(0, 8) } : {}) };
}
// 한 접수 건의 현재 상태를 이벤트에서 계산한다 (이벤트는 추가만, 최신 값이 현재 값).
export function deriveStop(stop, events) {
  const mine = currentEvents(stop, events);
  // 재방문 목록은 남은 품목만 오며, 이전 방문에서 이미 수거한 수량(prior_collected)에서 이어서 센다.
  const lines = stop.items.map((it) => ({
    line_id: it.line_id, kind: it.line_kind || 'RECEIVED', name: it.name, spec: it.spec || '', unit: it.unit, unit_label: it.unit_label || '단위 미확인',
    fee_rate_id: it.fee_rate_id, price: it.price_status === 'CONFIRMED' ? it.unit_price : null,
    qty_received: (it.line_kind || 'RECEIVED') === 'RECEIVED' ? (it.qty_received ?? it.qty) : 0,
    amount_received: (it.line_kind || 'RECEIVED') === 'RECEIVED' && it.price_status === 'CONFIRMED' ? it.amount : 0,
    qty_confirmed: it.qty, qty_collected: it.prior_collected || 0, reason: '',
  }));
  const byId = Object.fromEntries(lines.map((l) => [l.line_id, l]));
  let contact = 'NOT_CONTACTED', outcome = null, photos = [], loc = null, appt = null;
  const memos = [], stickers = {}, notices = [];
  // 이전 결과 이력은 보존하고, 그 뒤 품목 변경은 화면에서 재확정하도록 표시한다.
  let arrive = null, noPhotoReason = null, labelsChecked = false, resultNeedsConfirmation = false;
  for (const e of mine) {
    const b = e.body || {};
    if (e.kind === 'CONTACT') contact = b.result;
    else if (e.kind === 'FIELD_ITEM_ADD' && !byId[b.line_id]) {  // 같은 날 다시 받은 목록에 이미 그 줄이 있으면 두 번 넣지 않음
      const l = { line_id: b.line_id, kind: 'FIELD', name: b.name || '현장 추가 품목', spec: b.spec || '', unit: b.unit, unit_label: b.unit_label || '단위 미확인',
        fee_rate_id: b.fee_rate_id || null, price: b.price_status === 'CONFIRMED' ? b.unit_price : null,
        qty_received: 0, amount_received: 0, qty_confirmed: b.qty, qty_collected: 0, reason: '' };
      lines.push(l); byId[l.line_id] = l;
      if (outcome) resultNeedsConfirmation = true;
    } else if (e.kind === 'ITEM_RESULT' && byId[b.line_id]) {
      Object.assign(byId[b.line_id], { qty_confirmed: b.qty_confirmed, qty_collected: b.qty_collected, reason: b.reason || '' });
      if (outcome) resultNeedsConfirmation = true;
    } else if (e.kind === 'ATTEMPT') { outcome = b.outcome; noPhotoReason = b.no_photo_reason || null; labelsChecked = b.labels_checked === true; resultNeedsConfirmation = false; }
    else if (e.kind === 'STICKER_CHECK') stickers[b.line_id] = { result: b.result, number: b.number || '', decision: b.decision || null };
    else if (e.kind === 'FEE_NOTICE') notices.push({ ...b, ts: e.ts });
    else if (e.kind === 'ARRIVE') arrive = { ts: e.ts, lat: b.lat ?? null, lon: b.lon ?? null, acc: b.acc ?? null };
    else if (e.kind === 'PHOTO_META') photos.push(b);
    // 개인정보를 지운 기록(글·좌표 없음)은 빈 줄로 남기거나 목록의 좌표를 덮지 않는다
    else if (e.kind === 'FIELD_MEMO') { if (b.text) memos.push({ text: b.text, ts: e.ts }); }
    else if (e.kind === 'LOCATION_FIX') { if (b.lat != null && b.lon != null) loc = { lat: b.lat, lon: b.lon }; }
    else if (e.kind === 'REVISIT_APPT') appt = { date: b.date, start: b.start, end: b.end };
  }
  for (const l of lines) l.remaining = Math.max(0, l.qty_confirmed - l.qty_collected);
  // 위치: 현장에서 고친 위치(LOCATION_FIX) 우선, 없으면 접수 자료의 좌표
  if (!loc && stop.lat != null && stop.lon != null) loc = { lat: stop.lat, lon: stop.lon };
  const fee = calcFee(lines, stop.reduction ? stop.reduction.rate : 0, stop.reduction ? stop.reduction.round_unit : 1);
  const notice = notices.length ? notices[notices.length - 1] : null;
  return { lines, contact, outcome, resultNeedsConfirmation, photos, loc, appt, fee, memos, stickers, notices, notice, arrive, noPhotoReason, labelsChecked,
    progress: progressOf(lines, mine.filter((e) => !before(stop, e) && !NON_PROGRESS.includes(e.kind)).length) };
}
// 같은 날 다시 배차한 곳을 그날 첫 방문부터 본 모습(실은 짐 계산용). 그 밖의 곳은 그대로.
export const dayView = (stop) => !stop.day ? stop : { ...stop, since_seq: stop.day.since_seq,
  items: [...stop.day.items, ...stop.items.filter((it) => !stop.day.items.some((x) => x.line_id === it.line_id)).map((it) => ({ ...it, prior_collected: 0 }))] };
// 이번 목록에서 실어 결과까지 저장했는데 PC가 실물 배출표 확인을 기다릴 품목(line_id). PC의 collection.trace_pure와 같은 순서로
// 되짚는다(tests/test_mobile_label_check.py가 대조). 마지막 결과의 labels_checked만 보면, 확인한 뒤 수량을 줄여 다시 저장한 곳처럼
// PC가 보류하지 않는 곳까지 걸린다. 품목별 '확인'은 그 뒤 첫 결과에만, '없음·불일치'는 '확인'으로 바꿀 때까지, 모두 적은 날에만 쓴다.
export function labelsUnchecked(stop, events) {
  const line = (saved) => ({ saved, count: saved, loads: [] }), marksOf = new Map();
  const lines = new Map(stop.items.map((it) => [it.line_id, line(it.prior_collected || 0)]));
  for (const e of currentEvents(stop, events)) {
    const b = e.body || {}, l = lines.get(b.line_id), at = Date.parse(e.ts);
    const visit = `${e.gen || ''} ${Number.isFinite(at) ? new Date(at + 9 * 3600000).toISOString().slice(0, 10) : ''}`;  // 한국 날짜
    if (!marksOf.has(visit)) marksOf.set(visit, new Map());
    const marks = marksOf.get(visit);
    if (e.kind === 'FIELD_ITEM_ADD' && !l) lines.set(b.line_id, line(0));
    else if (e.kind === 'ITEM_RESULT' && l) l.count = Math.min(b.qty_confirmed, b.qty_collected);
    else if (e.kind === 'STICKER_CHECK' && l) {
      const good = b.result === 'OK';
      marks.set(b.line_id, good);
      for (const x of l.loads) if (x.visit === visit && x.unchecked === (good ? 'MARKED' : '')) x.unchecked = good ? '' : 'MARKED';
    } else if (e.kind === 'ATTEMPT') {
      for (const [id, x] of lines) {
        const good = marks.get(id) !== false && (marks.get(id) === true || b.labels_checked === true), first = b.labels_from?.[id];
        if (x.count > x.saved) x.loads.push({ start: x.saved, end: x.count, visit, unchecked: good && (!b.labels_from || x.saved >= first) ? '' : 'MISSED' });
        x.loads = x.loads.filter((load) => load.start < x.count);
        if (x.loads.length) x.loads.at(-1).end = Math.min(x.loads.at(-1).end, x.count);
        if (good) for (const load of x.loads) if (load.visit === visit && load.start >= first) load.unchecked = '';
        x.saved = x.count;
        if (marks.get(id)) marks.delete(id);
      }
    }
  }
  return [...lines].filter(([, x]) => x.loads.some((load) => load.unchecked)).map(([id]) => id);
}
// 읽은 목록의 상태와 이 휴대폰에 저장된 방문 결과를 함께 본다.
export const isStopDone = (s, d) => !d.resultNeedsConfirmation && (d.outcome ? d.outcome === 'DONE' && d.progress === 'DONE' : s.status === 'DONE');
export const needsResult = (s, d) => !s.removed && s.status !== 'CANCELLED' && !s.pii_purged && !isStopDone(s, d) && (!d.outcome || d.resultNeedsConfirmation);

// 수거 진행으로 세지 않는 기록 (연락·안내·위치 같은 것)
export const NON_PROGRESS = ['LOCATION_FIX', 'REVISIT_APPT', 'CONTACT', 'DIAL_INTENT', 'FIELD_MEMO', 'SMS_INTENT', 'NAV_INTENT', 'FIELD_INTAKE', 'CORRECTION', 'CANCEL_REQUEST'];

// 현장 금액 변경 고지: 확인된 소계가 접수 당시 금액보다 커졌는데, 그 금액 이상으로 안내한 기록이 없으면 안내가 필요하다.
export function feeExtra(d) { return Math.max(0, d.fee.confirmedSubtotal - d.fee.received); }
export function needsFeeNotice(d) {
  const x = feeExtra(d);
  // 거부(해당 품목 미수거)도 안내가 끝난 것으로 본다 — 같은 금액으로 다시 묻지 않음
  return x > 0 && !d.notices.some((n) => n.extra >= x);
}

// 감면(v0.11): PC derive.fee_summary 와 같은 규칙 — 감면액 = floor(계산 금액 × 감면율 / 100)를 끝수 단위(unit) 미만 버림, 부과 금액 = 계산 금액 − 감면액.
// unit: 접수에 저장된 끝수 단위(1원 = 원 미만 버림, 10원 = 10원 미만 버림). 목록의 선택 키 "ru"로 받으며 없으면 1원.
// 현장 추가 품목도 계산 금액에 들어가므로 같은 감면율이 적용된다.
export const ROUND_UNITS = [1, 10];
export function applyReduction(amount, rate, unit = 1) {
  const r = Math.max(0, Math.min(100, Math.trunc(Number(rate) || 0)));
  const u = ROUND_UNITS.includes(Number(unit)) ? Number(unit) : 1;
  if (amount == null) return { rate: r, reduction: null, levied: null };
  const reduction = Math.floor(Math.floor((amount * r) / 100) / u) * u;
  return { rate: r, reduction, levied: amount - reduction };
}

// 수수료: 산정 수량 = 현장 확인 수량. 실제 수거 수량은 금액에 쓰지 않는다. 단위가 다른 행은 합산하지 않는다.
export function calcFee(lines, reductionRate = 0, roundUnit = 1) {
  const received = lines.filter((l) => l.kind === 'RECEIVED').reduce((s, l) => s + (l.amount_received || 0), 0);
  const pending = lines.filter((l) => l.price == null && l.qty_confirmed > 0);
  const confirmedSubtotal = lines.filter((l) => l.price != null).reduce((s, l) => s + l.price * l.qty_confirmed, 0);
  const fieldAdded = lines.filter((l) => l.kind === 'FIELD' && l.price != null).reduce((s, l) => s + l.price * l.qty_confirmed, 0);
  const qtyByUnit = {};
  for (const l of lines) qtyByUnit[l.unit_label] = (qtyByUnit[l.unit_label] || 0) + l.qty_confirmed;
  const final = pending.length ? null : confirmedSubtotal;
  const red = applyReduction(final, reductionRate, roundUnit);
  return {
    received, confirmedSubtotal, fieldAdded,
    diff: confirmedSubtotal - received,
    pendingCount: pending.length,
    final,
    qtyByUnit,
    // 감면: reductionRate(%), reduction(감면액), levied(부과 금액 = 주민이 낼 금액). 감면이 없으면 levied = final. 금액 확인 대기가 있으면 null.
    reductionRate: red.rate, reduction: red.reduction, levied: red.levied, reductionRoundUnit: ROUND_UNITS.includes(Number(roundUnit)) ? Number(roundUnit) : 1,
  };
}

export function progressOf(lines, eventCount) {
  if (!eventCount) return 'TODO';
  const anyCollected = lines.some((l) => l.qty_collected > 0);
  const allDone = lines.every((l) => l.remaining === 0);
  if (allDone && anyCollected) return 'DONE';
  if (anyCollected) return 'PARTIAL';
  return 'STARTED';
}

// 연락·결과·미수거 사유·스티커 확인 이름은 PC와 같은 표(data/labels.json → labels-data.js)에서 온다.
const pick = (o, keys) => Object.fromEntries(keys.map((k) => [k, o[k]]));
export const LABEL = {
  contact: { ...LABELS.contact },
  progress: { TODO: '방문 전', STARTED: '처리 중', PARTIAL: '일부 수거', DONE: '수거 완료' },
  outcome: pick(LABELS.status, ['DONE', 'PARTIAL', 'NOT_COLLECTED', 'ON_HOLD']),
  reason: { '': '사유 선택', ...LABELS.reason },
  sticker: { ...LABELS.sticker },
  feeResponse: { NOTIFIED: '주민에게 안내함', AGREED: '동의', REFUSED: '거부(해당 품목 미수거)' },
  noPhoto: { DARK: '어두워 촬영 불가', REFUSED: '주민이 촬영 거부', CAMERA: '카메라 고장', OTHER: '기타' },
};
