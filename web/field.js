// 현장 보조 규칙 (순수 함수: 화면과 분리해 Node에서도 테스트한다)
// - 하루 중 새 목록을 받았을 때 바뀐 곳 찾기
// - 문자 안내 문구(다른 주민 정보가 들어가지 않게 검사)
// - 보관 기간이 지난 개인정보 지우기
// - 미전송 기록 나이

// ------------------------------------------------------------ 잠금 PIN
// 몇 번 만에 맞힐 수 있는 PIN: 1~4자리의 되풀이(000000·121212·123123)와 이어지는 숫자(123456·987654, 9 다음은 0)
export function easyPin(pin) {
  const step = (n) => [...pin].every((d, i) => !i || (+d - +pin[i - 1] + 10) % 10 === n);
  return /^(\d{1,4})\1+$/.test(pin) || step(1) || step(9);
}

// ------------------------------------------------------------ 하루 중 목록 갱신
export const DIFF_LABEL = { NEW: '새로 추가', ORDER: '순서·시간 변경', INFO: '정보 변경' };

const PII = ['name', 'phone', 'address', 'spot_note', 'memo'];
const itemKey = (s) => (s.items || []).map((i) => [i.line_id, i.qty, i.fee_rate_id || null, i.unit_price ?? null, i.price_status || '', i.prior_collected || 0]);
// 개인정보를 지운 지점은 이름·연락처·주소가 비어 있으므로, 그 칸은 비교하지 않는다(다시 받은 것은 변경이 아님)
const infoKey = (s, skipPii) => JSON.stringify([skipPii ? null : [...PII.map((k) => s[k] || ''), s.lat ?? null, s.lon ?? null],
  s.dong || '', s.appt || null, !!s.revisit, itemKey(s), ...(s.reduction && s.reduction.rate ? [s.reduction.rate] : []), ...(s.reduction && s.reduction.round_unit > 1 ? [s.reduction.round_unit] : [])]);

// 가장 긴 증가 부분 수열에 들지 않는 위치 = 순서가 바뀐 지점 (하나 끼워 넣어도 나머지는 "변경"이 아님)
function movedIndexes(seq) {
  const n = seq.length, len = new Array(n).fill(1), prev = new Array(n).fill(-1);
  let best = -1;
  for (let i = 0; i < n; i++) {
    for (let j = 0; j < i; j++) if (seq[j] < seq[i] && len[j] + 1 > len[i]) { len[i] = len[j] + 1; prev[i] = j; }
    if (best < 0 || len[i] > len[best]) best = i;
  }
  const keep = new Set();
  for (let i = best; i >= 0; i = prev[i]) keep.add(i);
  return new Set([...Array(n).keys()].filter((i) => !keep.has(i)));
}

/** 같은 날짜의 이전 목록과 새 목록을 비교한다.
 *  돌려주는 값: { changes: {request_id: ['NEW'|'ORDER'|'INFO', ...]}, added, changed, removed, summary } */
export function diffDaylist(oldList, newList) {
  const out = { changes: {}, added: 0, changed: 0, removed: 0, summary: '' };
  if (!oldList || !newList || oldList.work_date !== newList.work_date) return out;
  const prev = new Map(oldList.stops.filter((s) => !s.removed).map((s) => [s.request_id, s]));
  const prevOrder = new Map(oldList.stops.filter((s) => !s.removed).slice().sort((a, b) => a.seq - b.seq).map((s, i) => [s.request_id, i]));
  const live = newList.stops.filter((s) => !s.removed).slice().sort((a, b) => a.seq - b.seq);
  const common = live.filter((s) => prev.has(s.request_id));
  const moved = movedIndexes(common.map((s) => prevOrder.get(s.request_id)));
  const movedIds = new Set(common.filter((_, i) => moved.has(i)).map((s) => s.request_id));
  for (const s of live) {
    const o = prev.get(s.request_id);
    if (!o) { out.changes[s.request_id] = ['NEW']; out.added++; continue; }
    const f = [];
    if (movedIds.has(s.request_id) || (o.eta || '') !== (s.eta || '')) f.push('ORDER');
    if (infoKey(o, !!o.pii_purged) !== infoKey(s, !!o.pii_purged)) f.push('INFO');
    if (f.length) { out.changes[s.request_id] = f; out.changed++; }
  }
  const ids = new Set(live.map((s) => s.request_id));
  for (const id of prev.keys()) if (!ids.has(id)) out.removed++;
  out.summary = [out.added && `새 ${out.added}곳`, out.changed && `변경 ${out.changed}곳`, out.removed && `빠짐 ${out.removed}곳`].filter(Boolean).join(', ');
  return out;
}

// ------------------------------------------------------------ 문자 안내
// 문구에는 그 주민 자신의 접수번호·도착 시각·재방문 일정만 넣을 수 있다. 이름·주소는 넣지 않는다.
export const SMS_VARS = { '{시각}': '도착 예정 시각', '{접수번호}': '접수번호', '{재방문}': '재방문 약속 날짜·시간' };
export const SMS_DEFAULTS = [
  { id: 'SOON', label: '곧 도착', text: '[동구 대형폐기물] 수거팀입니다. {시각}쯤 도착 예정입니다. 배출 장소에 내어 놓아 주세요.' },
  { id: 'ABSENT', label: '부재 안내', text: '[동구 대형폐기물] 수거팀이 방문했으나 배출된 물건을 찾지 못했습니다(접수번호 {접수번호}). 이 번호로 연락 주시면 다시 안내해 드립니다.' },
  { id: 'REVISIT', label: '재방문 안내', text: '[동구 대형폐기물] 재방문 일정을 알려 드립니다: {재방문}. 접수번호 {접수번호}.' },
];
const digitsOf = (s) => (s || '').replace(/\D/g, '');
const squash = (s) => (s || '').replace(/\s+/g, '');

/** 문구 검사. 문제가 있으면 이유(한국어)를, 없으면 ''를 돌려준다.
 *  stops: 이 휴대폰에 있는 모든 지점 — 어떤 주민의 이름·연락처·주소도 문구에 들어 있으면 거부한다. */
export function checkSmsTemplate(text, stops = []) {
  const t = (text || '').trim();
  if (!t) return '문구를 적어 주세요.';
  if (t.length > 300) return '문구는 300자 이내로 적어 주세요.';
  const unknown = (t.match(/\{[^}]*\}/g) || []).filter((v) => !(v in SMS_VARS));
  if (unknown.length) return `쓸 수 없는 자리표시: ${unknown.join(', ')} (쓸 수 있는 것: ${Object.keys(SMS_VARS).join(' ')})`;
  const d = digitsOf(t), sq = squash(t);
  for (const s of stops) {
    if (s.phone && digitsOf(s.phone).length >= 8 && d.includes(digitsOf(s.phone))) return '주민 연락처가 들어 있습니다. 문구에는 주민 정보를 넣지 마세요.';
    if (s.name && squash(s.name).length >= 2 && sq.includes(squash(s.name))) return '주민 이름이 들어 있습니다. 문구에는 주민 정보를 넣지 마세요.';
    const core = squash(s.address).split(/[,(]/)[0]; // 동·호수 앞까지(도로명·번지)
    if (core.length >= 6 && sq.includes(core.slice(0, 12))) return '주민 주소가 들어 있습니다. 문구에는 주민 정보를 넣지 마세요.';
  }
  return '';
}

/** 그 지점 자신의 값으로 자리표시를 채운다. */
export function fillSms(text, stop, appt) {
  const when = appt && appt.date ? `${appt.date}${appt.start ? ' ' + appt.start : ''}${appt.end ? '~' + appt.end : ''}` : '(일정 미정)';
  return (text || '').replace(/\{시각\}/g, stop.eta || '곧').replace(/\{접수번호\}/g, stop.receipt_no || '').replace(/\{재방문\}/g, when);
}

/** sms: 링크. 번호와 본문만 넣는다. */
export const smsHref = (phone, body) => `sms:${digitsOf(phone)}?body=${encodeURIComponent(body)}`;

// ------------------------------------------------------------ 개인정보 지우기
/** 지점(또는 단독 방식 접수)의 이름·연락처·주소·상세 위치·메모·좌표를 지운다. 접수번호·품목·기록은 남긴다. */
export function purgeStopPII(s, at = new Date().toISOString()) {
  if (s.pii_purged) return false;
  for (const k of PII) s[k] = '';
  s.lat = null; s.lon = null;
  if (Array.isArray(s.versions)) s.versions = s.versions.map((v) => ({ req_ver: v.req_ver, at: v.at, reason: v.reason, snapshot: null }));
  s.pii_purged = at;
  return true;
}
/** 지운 지점의 현장 기록에서 개인정보가 들어갈 수 있는 칸(메모 글, 좌표)을 지운다. 나머지 기록(수량·결과)은 남긴다. */
export function purgeEventPII(e) {
  const b = e.body || {};
  let hit = false;
  for (const k of ['text', 'lat', 'lon', 'acc', 'geo']) if (k in b) { delete b[k]; hit = true; }
  // 현장 접수·정정 요청(PC 연결 방식)에는 이름·연락처·주소가 들어 있다: 칸 이름만 남기고 값은 지운다
  if (e.kind === 'FIELD_INTAKE') for (const k of [...PII, 'dong']) if (k in b) { delete b[k]; hit = true; }
  if (e.kind === 'CORRECTION' && b.fields && typeof b.fields === 'object' && !Array.isArray(b.fields)) { b.fields = Object.keys(b.fields); hit = true; }
  if (e.kind === 'CORRECTION' && b.reason) { delete b.reason; hit = true; }  // 사유 글에 새 번호·이름을 적는 일이 있다
  if (hit) b.pii_purged = true;
  return hit;
}

// ------------------------------------------------------------ 미전송 기록
/** 보내지 않은 기록 수와 가장 오래된 기록의 나이(시간). */
export function unsentInfo(events, releasedSeq, now = Date.now()) {
  const list = events.filter((e) => e.seq > releasedSeq);
  const oldest = list.reduce((m, e) => Math.min(m, Date.parse(e.ts) || now), now);
  return { count: list.length, oldestTs: list.length ? new Date(oldest).toISOString() : null, ageH: list.length ? (now - oldest) / 3600000 : 0 };
}
/** 화면 표시용으로 releasedSeq 뒤 기록을 둘로 나눈다(저장 형식·결과 파일에 담는 기록·unsentInfo 의 뜻은 그대로).
 *  보낼 기록(toSend) = 어느 결과 파일(exports 의 from~to)에도 들어가지 않은 기록, 확인 대기(waiting) = 결과 파일에는 들어갔지만
 *  아직 D-코드(또는 새 목록의 반영 정보)로 반영이 확인되지 않은 기록. oldestTs·ageH 는 보낼 기록 중 가장 오래된 것 기준. */
export function outboxInfo(events, releasedSeq, exports = [], now = Date.now()) {
  const files = Array.isArray(exports) ? exports : [];
  const inFile = (e) => files.some((x) => e.seq >= x.from && e.seq <= x.to);
  const pending = (events || []).filter((e) => e.seq > releasedSeq);
  const toSend = pending.filter((e) => !inFile(e));
  const oldest = toSend.reduce((m, e) => Math.min(m, Date.parse(e.ts) || now), now);
  return { toSend: toSend.length, waiting: pending.length - toSend.length,
    oldestTs: toSend.length ? new Date(oldest).toISOString() : null, ageH: toSend.length ? (now - oldest) / 3600000 : 0 };
}

/** 단독 방식 보관 기간: 처리가 끝난(isDone) 지 days일이 지난 접수. doneAt = 그 접수의 마지막 기록·수정·취소 시각.
 *  돌려주는 값: [{ r, doneAt }] — 실제로 지울지는 화면에서 백업 여부를 보고 사람이 정한다. */
export function retentionCandidates(requests, events, days, isDone, now = Date.now()) {
  const last = {};
  for (const e of events) if (e.request_id) last[e.request_id] = Math.max(last[e.request_id] || 0, Date.parse(e.ts) || 0);
  const out = [];
  for (const r of requests) {
    if (r.pii_purged || !isDone(r)) continue;
    const doneAt = Math.max(last[r.request_id] || 0, Date.parse(r.cancelled_at || '') || 0, Date.parse(r.updated_at || '') || 0, Date.parse(r.received_at || '') || 0);
    if (now - doneAt > days * 864e5) out.push({ r, doneAt });
  }
  return out;
}

// ------------------------------------------------------------ PC와 주고받는 확인 코드 (v0.13 이름 통일)
// 수신 코드(휴대폰 → PC, 목록을 받았다는 확인), 결과 반영 코드(PC → 휴대폰, 이전 이름 '보관 종료 확인 코드'),
// 사진 회수 코드(PC → 휴대폰). 코드 자체(8자)는 PC가 만들며 바뀌지 않았다. 앞 글자(R·D·P)는 화면 표시·입력 확인용으로만 쓴다.
export const CODE_KINDS = {
  RECEIPT: { prefix: 'R', label: '수신 코드', dir: '휴대폰 → PC' },
  RESULT: { prefix: 'D', label: '결과 반영 코드', dir: 'PC → 휴대폰' },
  PHOTO: { prefix: 'P', label: '사진 회수 코드', dir: 'PC → 휴대폰' },
};
const CODE_ALPHABET = /^[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{8}$/;
/** 입력한 코드를 정리한다: 공백·하이픈 제거, 대문자, 앞 글자(R·D·P + '-')가 있으면 떼어 prefix로 돌려준다. */
export function parseCode(input) {
  let s = String(input || '').toUpperCase().replace(/\s+/g, '');
  let prefix = '';
  const m = s.match(/^([RDP])-(.*)$/);
  if (m) { prefix = m[1]; s = m[2]; }
  s = s.replace(/-/g, '');
  if (!prefix && s.length === 9 && /^[RDP]/.test(s) && CODE_ALPHABET.test(s.slice(1))) { prefix = s[0]; s = s.slice(1); }
  return { prefix, code: s };
}
/** 코드 입력칸 확인. field: 'RESULT' | 'PHOTO'. known: { RESULT: [코드…], PHOTO: [코드…], RECEIPT: [코드…] } (이 휴대폰이 아는 코드)
 *  돌려주는 값: { code, kind } (맞는 칸) 또는 { error } (다른 칸 코드·형식 오류·모르는 코드). */
export function checkCode(input, field, known = {}) {
  const { prefix, code } = parseCode(input);
  if (!code) return { error: `${CODE_KINDS[field].label}를 넣어 주세요.` };
  const kindOfPrefix = Object.keys(CODE_KINDS).find((k) => CODE_KINDS[k].prefix === prefix);
  if (prefix && kindOfPrefix !== field) return { error: wrongField(kindOfPrefix, field) };
  if ((known[field] || []).includes(code)) return { code, kind: field };
  const other = Object.keys(CODE_KINDS).find((k) => k !== field && (known[k] || []).includes(code));
  if (other) return { error: wrongField(other, field) };
  if (!CODE_ALPHABET.test(code)) return { error: `${CODE_KINDS[field].label}는 8자리입니다(숫자 0·1, 글자 I·L·O는 쓰지 않음). 다시 확인해 주세요.` };
  return { error: `맞는 ${CODE_KINDS[field].label}가 없습니다. PC 담당자에게 코드를 다시 확인해 주세요.` };
}
function wrongField(kind, field) {
  if (kind === 'RECEIPT') return '이것은 수신 코드(휴대폰 → PC)입니다. PC 담당자에게 알려 주는 코드이며, 여기에 넣는 코드가 아닙니다.';
  return `이것은 ${CODE_KINDS[kind].label}입니다. ${kind === 'PHOTO' ? '아래 사진 칸' : '위 결과 칸'}에 넣어 주세요. (여기는 ${CODE_KINDS[field].label} 칸)`;
}
/** 화면 표시: 'D-ABCD EFGH' */
export const showCode = (kind, code) => `${CODE_KINDS[kind].prefix}-${String(code).slice(0, 4)} ${String(code).slice(4)}`;

// ------------------------------------------------------------ 기록 세대 (gen, v0.13)
// 휴대폰은 기록마다 세대(gen, 8자리 16진수)를 적는다. 처음 쓸 때와 백업에서 복원할 때마다 새 세대를 만든다.
// 복원하면 PC가 이미 본 번호가 다시 쓰일 수 있으므로, PC가 알려 주는 '받은 번호'(rel.g)는 세대별로만 믿는다.
// st.gen = 지금 세대, st.gens = [{ gen, start }] (세대별 첫 번호, 최근 GENS_KEEP개), st.genRestored = 복원한 적 있음(세대 없는 이전 기록은 rel.seq로 반영하지 않음)
export const GENS_KEEP = 16;
const GEN_RE = /^[0-9a-f]{8}$/;
export const isGen = (x) => typeof x === 'string' && GEN_RE.test(x);
export function randomGen() {
  const b = new Uint8Array(4);
  globalThis.crypto.getRandomValues(b);
  return [...b].map((x) => x.toString(16).padStart(2, '0')).join('');
}
/** 새 세대를 시작한다: 다음 기록 번호(st.seq + 1)부터 이 세대. restored = 백업 복원으로 만든 세대. */
export function newGen(st, { restored = false, gen = randomGen() } = {}) {
  const gens = (st.gens || []).filter((x) => x && isGen(x.gen) && x.gen !== gen);
  gens.push({ gen, start: (st.seq || 0) + 1 });
  st.gens = gens.slice(-GENS_KEEP);
  st.gen = gen;
  if (restored) st.genRestored = true;
  return gen;
}
/** 세대가 없으면(처음 쓰는 휴대폰·이전 버전 자료) 만든다. 돌려주는 값: 지금 세대. */
export function ensureGen(st) {
  if (!isGen(st.gen) || !(st.gens || []).some((x) => x.gen === st.gen)) newGen(st);
  return st.gen;
}
/** 결과 파일 머리 "gens": 보내는 기록의 세대와 그 세대 첫 번호. */
export function gensOf(st, events) {
  const used = new Set(events.map((e) => e.gen).filter(isGen));
  return (st.gens || []).filter((x) => used.has(x.gen)).map((x) => [x.gen, x.start]);
}

// ------------------------------------------------------------ 결과 반영 정보 (목록 묶음의 "rel", v0.13)
/** 이 기록을 PC가 받았다고 rel이 말하는가. 세대 있는 기록: rel.g에 그 세대가 있고 번호가 [세대 첫 번호, 받은 번호] 안.
 *  세대 없는(이전 버전) 기록: 이 휴대폰이 복원한 적 없을 때만 rel.seq 이하. */
export function relCovers(st, rel, ev) {
  if (isGen(ev.gen)) {
    const g = (rel.g || []).find((x) => x[0] === ev.gen);
    const mine = (st.gens || []).find((x) => x.gen === ev.gen);
    return !!(g && mine && ev.seq >= mine.start && ev.seq <= g[1]);
  }
  return !st.genRestored && ev.seq <= rel.seq;
}
/** 받은 번호까지 반영됨으로: 보낸 범위의 결과 파일을 반영됨으로, releasedSeq를 올린다.
 *  releasedSeq는 '이 번호까지 모두 반영됨'이므로, 번호 순으로 보아 rel이 받았다고 말하지 않는 첫 기록 앞에서 멈춘다
 *  (그 뒤 기록은 받았다고 해도 다시 보내면 PC가 event_id로 중복을 건너뜀). 돌려주는 값: 새로 반영된 기록 수. */
function releaseBy(st, rel) {
  const before = st.releasedSeq || 0;
  const pending = (st.events || []).filter((e) => e.seq > before).sort((a, b) => a.seq - b.seq);
  let to = before, blocked = false;
  for (const e of pending) {
    if (!relCovers(st, rel, e)) { blocked = true; break; }
    to = e.seq;
  }
  // PC가 아는 번호가 휴대폰 번호보다 크면(오래된 백업 복원 등) 다음 기록이 PC에 이미 있는 번호를 다시 쓰지 않게 번호를 올린다.
  // 지금 세대 기록이 있으면 번호를 건너뛰는 대신 새 세대를 시작한다(세대 안 번호는 빈틈없이 이어지게).
  const top = Math.max(rel.seq, ...(rel.g || []).filter((x) => x[0] !== st.gen).map((x) => x[1]));
  if (top > (st.seq || 0)) {
    const cur = isGen(st.gen) ? (st.gens || []).find((x) => x.gen === st.gen) : null;
    if (cur && (st.seq || 0) >= cur.start) { st.seq = top; newGen(st); }
    else { st.seq = top; if (cur) cur.start = top + 1; }
  }
  // 남은 미반영 기록이 없으면 지금 번호까지 반영됨(다음 기록은 그 뒤 번호)
  if (!blocked) to = Math.max(to, st.seq || 0);
  st.releasedSeq = Math.max(before, to);
  for (const x of st.exports || []) if (!x.confirmed && x.to <= st.releasedSeq) { x.confirmed = true; x.via = 'list'; }
  return (st.events || []).filter((e) => e.seq > before && e.seq <= st.releasedSeq).length;
}
/** 이 휴대폰이 가진 사진 ID: 기록(events)의 사진 + [오늘 자료 정리] 뒤에도 PC 회수 전이라 남겨 둔 사진(keptPhotos). 중복 없이, 처음 나온 순서. */
export function backupPhotoIds(st) {
  const ids = [...(st.events || []).filter((e) => e.kind === 'PHOTO_META').map((e) => e.body && e.body.photo_id), ...(st.keptPhotos || []).map((p) => p.photo_id)];
  return [...new Set(ids.filter(Boolean))];
}

// ------------------------------------------------------------ 사진 저장 실패 뒤 처리 (core.js flushPhotos)
// 찍은 사진은 잠금을 풀고 암호화 저장하기 전까지 메모리에만 있다. 저장에 실패했다고 바로 버리면 증거 사진을 잃는다.
// - 저장 실패(converted: JPEG로 바꾼 뒤 암호화 저장이 실패): 버리지 않는다. 간격을 두고 계속 다시 저장한다.
// - 변환 실패(그림 파일을 읽지 못함): 기다렸다 다시 해도 될 가능성이 낮다. 간격을 두고 몇 번만 더 해 본 뒤
//   다시 찍기 안내로 넘긴다(읽지 못하는 원본은 붙잡고 있어도 저장할 수 없고, 대기 사진이 남으면 앱 업데이트가 막힌다).
export const PHOTO_RETRY_MS = [2000, 8000, 30000, 60000];  // n번째 실패 뒤 기다릴 시간. 마지막 값은 그 뒤로 계속 쓴다
export const PHOTO_CONVERT_TRIES = 3;                      // 변환은 이만큼 실패하면 다시 찍기 안내
/** fails번째 실패(1부터) 뒤 할 일: { action: 'retry', delayMs } 또는 { action: 'retake' }. */
export function photoRetryPlan({ converted, fails }) {
  const n = Math.max(1, Math.floor(Number(fails)) || 1);
  if (!converted && n >= PHOTO_CONVERT_TRIES) return { action: 'retake' };
  return { action: 'retry', delayMs: PHOTO_RETRY_MS[Math.min(n, PHOTO_RETRY_MS.length) - 1] };
}

export const PHOTO_UPLOAD_LIMIT = 40 * 1024 * 1024; // PC server.MAX_BODY
export const PHOTO_BATCH_BUDGET = 30 * 1024 * 1024;
export const PHOTO_EMPTY_PAYLOAD_BYTES = JSON.stringify({ schema: 'dg.photos/1', photos: [] }).length;
const photoEncoder = new TextEncoder();

export function photoFileEntry({ photo_id, request_id, phase, sha256 }, data = '') {
  return { photo_id, request_id, phase, sha256, data };
}

export function photoRecordBytes(photo, size) {
  // 봉투를 만들기 전 UTF-8 JSON 값과 base64 사진 길이, 배열의 쉼표를 센다.
  return photoEncoder.encode(JSON.stringify(photoFileEntry(photo))).length + 4 * Math.ceil(size / 3) + 1;
}

function packedPhotoIds(exports, byId) {
  return new Set(exports.flatMap((entry) => {
    if (Number.isSafeInteger(entry.bytes)) return entry.bytes > 0 && entry.bytes <= PHOTO_UPLOAD_LIMIT ? entry.ids : [];
    // 구형 파일은 봉투 크기를 기록하지 않았다. 작은 파일만 기존 확인 대기로 보고, 큰 파일은 다시 나눠 만든다.
    let size = PHOTO_EMPTY_PAYLOAD_BYTES;
    for (const id of entry.ids) {
      const photo = byId.get(id);
      if (!photo || !Number.isSafeInteger(photo.bytes) || photo.bytes <= 0) return [];
      size += photoRecordBytes(photo, photo.bytes);
      if (size > PHOTO_BATCH_BUDGET) return [];
    }
    return entry.ids;
  }));
}

export function photoRecovery(st) {
  const metas = (st.events || []).filter((e) => e.kind === 'PHOTO_META').map((e) => ({ ...e.body, request_id: e.request_id }));
  const byId = new Map([...(st.keptPhotos || []), ...metas].map((photo) => [photo.photo_id, photo]));
  const allPhotos = [...byId.values()];
  const recovered = new Set(st.recoveredPhotos || []);
  const notRecovered = allPhotos.filter((photo) => !recovered.has(photo.photo_id));
  const packed = packedPhotoIds(st.photoExports || [], byId);
  return { allPhotos, recovered, notRecovered, unprepared: notRecovered.filter((photo) => !packed.has(photo.photo_id)) };
}

/** 목록에 실려 온 rel을 적용한다. 돌려주는 값: { events: 새로 반영된 기록 수, photos: 새로 회수 확인된 사진 수 } 또는 null(rel 없음). */
export function applyRelease(st, rel) {
  if (!rel || !Number.isInteger(rel.seq) || rel.seq < 0) return null;
  const events = releaseBy(st, rel);
  const known = new Set(backupPhotoIds(st));
  const had = new Set(st.recoveredPhotos || []);
  const add = (rel.ph || []).filter((id) => known.has(id) && !had.has(id));
  if (add.length) st.recoveredPhotos = [...had, ...add];
  return { events, photos: add.length };
}

// ------------------------------------------------------------ 백업 복원 (v0.13)
const byKey = (arr, key) => { const m = new Map(); for (const x of arr || []) if (x && x[key] != null && !m.has(x[key])) m.set(x[key], x); return m; };
const newerList = (a, b) => {
  if (!a) return b; if (!b) return a;
  if (a.work_date !== b.work_date) return a.work_date > b.work_date ? a : b;
  return (a.assign_ver || 0) >= (b.assign_ver || 0) ? a : b;
};
/** 백업(bak)을 지금 상태(cur)에 복원한다. 새 상태를 돌려준다(cur·bak은 바꾸지 않음).
 *  - 기록 번호 seq = max(지금, 백업): 이미 PC로 보낸 번호를 다시 쓰지 않는다(PC는 기기·번호가 같으면 거부).
 *  - PC 연결 방식: 지금 휴대폰의 반영 상태(releasedSeq·결과 파일·사진 파일·회수 확인)를 지키고 백업 것과 합친다.
 *    기록은 event_id로 합친다(지금 휴대폰에만 있는 기록도 남김). 번호가 겹치는 다른 기록은 뒤 번호로 옮긴다.
 *    releasedSeq = max(지금, 백업)이지만 기록·결과 파일의 반영 여부는 출처별(그 기록이 있던 쪽의 releasedSeq)로 본다:
 *    합친 releasedSeq 이하에 놓이는 미반영 기록은 뒤 번호로 옮겨 미전송으로 남긴다(한쪽의 반영 번호로 다른 쪽 기록을 반영됨으로 만들지 않음).
 *    목록은 더 새 것(날짜·갱신본)을 쓴다.
 *  - 단독 방식: 백업으로 바꾸되 seq만 지킨다(새 휴대폰으로 옮기는 용도).
 *  - 기록 세대: 복원하면 늘 새 세대를 시작한다(다음 번호부터). 번호를 옮긴 기록도 새 세대로 적는다(옛 세대 번호 범위 밖이므로).
 *    PC는 세대별로 받은 번호를 알려 주므로, 복원 전에 PC가 본 번호와 겹쳐도 새 기록을 '받음'으로 착각하지 않는다. */
export function mergeRestore(cur, bak, gen = randomGen()) {
  const out = { ...bak };
  const seq = Math.max(cur.seq || 0, bak.seq || 0);
  out.seq = seq;
  // 세대 기록: 두 쪽의 세대 첫 번호를 합친다(같은 세대면 작은 번호)
  const gm = new Map();
  for (const x of [...(bak.gens || []), ...(cur.gens || [])]) if (x && isGen(x.gen)) gm.set(x.gen, Math.min(x.start, gm.has(x.gen) ? gm.get(x.gen) : Infinity));
  out.gens = [...gm.entries()].map(([g, start]) => ({ gen: g, start })).sort((a, b) => a.start - b.start);
  if ((bak.mode || cur.mode) !== 'PC') { newGen(out, { restored: true, gen }); return out; }
  const curRel = cur.releasedSeq || 0, bakRel = bak.releasedSeq || 0;
  const released = Math.max(curRel, bakRel);
  out.releasedSeq = released;
  const bakEv = byKey(bak.events, 'event_id'), curEv = byKey(cur.events, 'event_id');
  // 반영 여부는 출처별로 본다: 그 기록이 있던 쪽의 releasedSeq 이하일 때만 반영된 기록이다.
  // (합친 releasedSeq로 보면 한쪽에서 아직 보내지 않은 기록이 다른 쪽 번호 때문에 '반영됨'이 되어 결과 파일에서 빠진다.)
  const isReleased = (e) => { const b = bakEv.get(e.event_id), c = curEv.get(e.event_id); return !!((b && b.seq <= bakRel) || (c && c.seq <= curRel)); };
  const evs = new Map(bakEv);
  for (const [id, e] of curEv) if (!evs.has(id)) evs.set(id, e);
  // 맨 뒤 번호·새 세대로 옮기는 기록(옮긴 기록을 PC가 이미 받았다면 PC는 event_id로 중복을 알아 건너뛴다 — 번호 충돌 없음):
  // - 합친 releasedSeq 이하에 놓이는데 반영되지 않은 기록(제자리에 두면 '반영됨'으로 읽힌다)
  // - 서로 다른 기록이 같은 번호일 때 백업 쪽이 아닌 기록(백업 쪽을 그 번호에 둔다)
  // - 위 두 경우로 미반영 기록을 옮긴 세대의, 그 번호 뒤 미반영 기록: PC는 세대 첫 번호부터 빠짐없이 받은 번호만 알려 주므로(rel.g),
  //   앞 번호만 새 세대로 가면 남은 뒤 번호는 PC에 가도 '받음'으로 돌아오지 않아 목록의 반영 확인이 그 기록 앞에서 계속 멈춘다.
  const events = [...evs.values()].sort((a, b) => a.seq - b.seq || (bakEv.has(b.event_id) ? 1 : 0) - (bakEv.has(a.event_id) ? 1 : 0));
  const taken = new Set(), stay = [], move = [], broken = new Set();
  for (const e of events) {
    const open = !isReleased(e);
    if ((open && (e.seq <= released || broken.has(e.gen))) || taken.has(e.seq)) {
      move.push(e);
      if (open && isGen(e.gen)) broken.add(e.gen);
    } else { taken.add(e.seq); stay.push(e); }
  }
  newGen(out, { restored: true, gen });  // 새 세대: seq + 1부터
  let next = seq;
  out.events = [...stay, ...move.map((e) => ({ ...e, seq: ++next, gen }))].sort((a, b) => a.seq - b.seq);
  out.seq = next;
  // 결과 파일(보낸 번호 범위 from~to)도 출처별로: 그 파일을 만든 쪽의 releasedSeq 이하면 반영된 파일이다.
  // 미확인 파일은 합친 뒤에도 그 범위(합친 releasedSeq 뒤 ~ to)의 미반영 기록이 모두 그 파일을 만든 쪽의 같은 번호 기록일 때만 남긴다.
  // 그렇지 않은 파일(든 기록을 옮겼거나, 범위에 다른 쪽 기록이 놓임)의 반영 코드는 받지 않는다 — 넣으면 to까지 반영됨이 되어
  // 그 파일에 없던 기록까지 반영됨이 되기 때문이다. 거둔 파일의 기록은 '보낼 기록'으로 돌아가고, 다시 보내면 PC가 중복을 건너뛴다.
  const pending = out.events.filter((e) => e.seq > released);
  const ex = new Map();
  const addExports = (list, rel, own) => {
    for (const x of list || []) {
      if (!x || x.code == null) continue;
      const confirmed = !!x.confirmed || x.to <= rel;
      if (!confirmed && !(x.to > released && pending.every((e) => e.seq > x.to || (own.get(e.event_id) || {}).seq === e.seq))) continue;
      const had = ex.get(x.code);
      if (!had || (confirmed && !had.confirmed)) ex.set(x.code, confirmed && !x.confirmed ? { ...x, confirmed: true } : x);
    }
  };
  addExports(cur.exports, curRel, curEv);
  addExports(bak.exports, bakRel, bakEv);
  out.exports = [...ex.values()].sort((a, b) => a.from - b.from || a.to - b.to);
  out.photoExports = [...byKey([...(cur.photoExports || []), ...(bak.photoExports || [])], 'code').values()];
  out.recoveredPhotos = [...new Set([...(cur.recoveredPhotos || []), ...(bak.recoveredPhotos || [])])];
  out.keptPhotos = [...byKey([...(cur.keptPhotos || []), ...(bak.keptPhotos || [])], 'photo_id').values()];
  const dl = newerList(cur.daylist, bak.daylist);
  if (dl && dl === cur.daylist) { out.daylist = cur.daylist; out.lastBundleHash = cur.lastBundleHash; out.listChanges = cur.listChanges || {}; out.localOrder = cur.localOrder || null; }
  out.fieldStops = [...byKey([...(bak.fieldStops || []), ...(cur.fieldStops || [])], 'request_id').values()];
  return out;
}

// ------------------------------------------------------------ 하루 중 같은 날 목록 갱신 (v0.13)
/** PC가 이 결과 뒤에 다시 배차했다고 알린 곳(redispatched)이면 그 결과 기록의 번호. 이 휴대폰에 없는 결과면 0. */
const redispatchedAt = (s, events) => s.redispatched && events.find((e) => e.request_id === s.request_id && e.kind === 'ATTEMPT' && String(e.event_id).startsWith(s.redispatched))?.seq || 0;
/** 다시 배차됐고 새 방문의 결과는 아직 반영되지 않은 곳: 지운 이름·주소를 다시 보인다. carryOver로 새 방문이 시작한 번호를 정한 뒤에 본다. */
export const visitAgain = (s, events, releasedSeq = 0) => redispatchedAt(s, events) > 0
  && !events.some((e) => e.request_id === s.request_id && e.kind === 'ATTEMPT' && e.seq > (s.since_seq || 0) && e.seq <= releasedSeq);
/** PC가 이 배정에서 끝났다고 알린 곳(finished) 가운데 이번 방문 기록이 이 휴대폰에 없는 곳을 목록에서 뺀다([오늘 자료 정리] 뒤 다시 받은 경우 등).
 *  두면 할 일이 없는 집이 '방문 전'으로 보이고 이름·주소도 다시 남는다. PC에 이미 반영된 전화·문자·길안내 기록만 있는 곳도 같다.
 *  그 뒤의 하차는 앞 지점으로 옮긴다(PC와 같음). 뺀 곳 수를 돌려준다. */
export function dropFinished(pl, events, releasedSeq = 0) {
  const stops = [], reached = (e) => e.seq <= releasedSeq && ['CONTACT', 'DIAL_INTENT', 'SMS_INTENT', 'NAV_INTENT'].includes(e.kind);
  for (const s of pl.stops) {
    if (!s.finished || events.some((e) => e.request_id === s.request_id && !(e.seq <= (s.since_seq || 0)) && !reached(e))) stops.push(s);
    else if (s.unload_after && stops.length) stops.at(-1).unload_after = s.unload_after;
  }
  const n = pl.stops.length - stops.length;
  pl.stops = stops;
  return n;
}
/** 같은 날짜의 새 목록(pl)에서, 이 휴대폰이 그날 이미 기록한 지점을 PC가 '재방문'처럼 돌려보낸 것(중간 결과 반영 뒤 PC가
 *  수거한 품목을 빼고 prior_collected로 보냄)을 이 휴대폰 기록 기준으로 되돌린다. 그렇게 하지 않으면 같은 날 기록이
 *  재방문으로 표시되고, 다 실은 품목 줄이 사라져 그 기록이 화면 계산에서 빠진다(기록이 '오래된 것'처럼 보임).
 *  - 이전 목록에도 있던 지점(같은 팀 목록)만 본다. 그 지점의 since_seq(어느 기록부터 볼지)는 이전 값을 그대로.
 *  - 이전 목록에 없던 재방문이 아니면 revisit 표시를 이전 값으로, 새 목록에 빠진 품목 줄 중 이 휴대폰 기록이 있는 줄은 이전 줄을 다시 넣는다.
 *  - 결과 반영 뒤 사무실이 다시 배차한 곳(redispatched)은 되돌리지 않고 그때까지 반영된 결과 다음부터 새 방문으로 센다.
 *    결과 뒤에 늦게 저장된 사진 등 새 방문이 아닌 기록(AFTER_RESULT)도 반영됐으면 앞 방문의 것이다.
 *  - 하루 중에 처음 들어온 곳은 오늘 첫 목록을 받은 때(day_since_seq)부터 센다. 어제 간 집이 어제 결과로 끝난 곳이 되지 않게.
 *  pl.stops를 바꾸고, 되돌린 지점 수를 돌려준다. */
const AFTER_RESULT = ['PHOTO_META', 'LOCATION_FIX', 'FIELD_MEMO', 'REVISIT_APPT', 'DIAL_INTENT', 'SMS_INTENT', 'NAV_INTENT', 'CORRECTION'];
export function carryOver(oldList, pl, events, { releasedSeq = 0, fieldStops = [] } = {}) {
  if (!oldList || !pl || oldList.work_date !== pl.work_date) return 0;
  const prev = new Map(oldList.stops.map((s) => [s.request_id, s]));
  // 0.14.81까지 저장한 목록에는 번호가 없다: 그때도 첫 목록의 방문마다 같은 번호를 적어 두었다
  pl.day_since_seq = oldList.day_since_seq ?? oldList.printed_since_seq ?? Math.max(0, ...oldList.stops.map((s) => s.day?.since_seq ?? s.since_seq ?? 0));
  const intakeToday = new Set((fieldStops || []).filter((s) => s.planned_date === pl.work_date).map((s) => s.request_id));
  let n = 0;
  for (const s of pl.stops) {
    const o = prev.get(s.request_id), again = redispatchedAt(s, events);
    if (!o && s.since_seq == null && pl.day_since_seq && !intakeToday.has(s.request_id)) s.since_seq = pl.day_since_seq;
    if (again > (o?.since_seq ?? s.since_seq ?? 0)) {
      const first = o || (fieldStops || []).find((x) => x.request_id === s.request_id);
      s.day = o?.day ? { ...o.day, items: [...o.day.items, ...o.items.filter((it) => !o.day.items.some((x) => x.line_id === it.line_id))] }  // 앞 재배차 때 더한 품목도
        : { since_seq: o?.since_seq ?? s.since_seq ?? 0, items: first?.items || [] };
      const here = events.filter((e) => e.request_id === s.request_id);
      s.since_seq = Math.max(again, ...here.filter((e) => e.kind === 'ATTEMPT' && e.seq <= releasedSeq).map((e) => e.seq));
      const marks = new Map(here.filter((e) => e.kind === 'STICKER_CHECK' && e.seq > s.day.since_seq && e.seq <= s.since_seq).map((e) => [e.body.line_id, e]));
      s.marks = [...marks.values()].filter((e) => e.body.result !== 'OK').map((e) => e.seq);
      const later = here.filter((e) => e.seq > s.since_seq), visit = later.findIndex((e) => e.seq > releasedSeq || !AFTER_RESULT.includes(e.kind));
      const left = visit < 0 ? later : later.slice(0, visit);
      if (left.length) {
        s.since_seq = left.at(-1).seq;
        s.marks.push(...left.filter((e) => e.kind === 'REVISIT_APPT').map((e) => e.seq));
      }
      n++;
      continue;
    }
    if (!o) continue;
    if (o.since_seq != null) s.since_seq = o.since_seq;
    if (o.day) Object.assign(s, { day: o.day, marks: o.marks });
    // PC에서 직접 추가한 수거량은 같은 날의 옛 휴대폰 수량으로 되돌리지 않는다.
    if ((s.pc_collection_ver || 0) > (o.pc_collection_ver || 0)) { n++; continue; }
    const mine = events.filter((e) => e.request_id === s.request_id && !(e.seq <= (o.since_seq || 0))
      && (!(s.pc_collection_ver && ['ITEM_RESULT', 'ATTEMPT', 'FIELD_ITEM_ADD', 'LOCATION_FIX', 'REVISIT_APPT'].includes(e.kind))
        || e.base_req_ver >= s.pc_collection_ver && e.body?.pc_collection_ver === s.pc_collection_ver));
    if (!mine.length) continue;
    let touched = false;
    if (s.revisit && !o.revisit) { s.revisit = false; touched = true; }
    // 이 휴대폰이 남긴 재방문 약속(REVISIT_APPT)을 PC가 방문 약속·도착 예정으로 돌려보낸 것: 이전 값으로(기록이 약속을 정함)
    const appt = [...mine].reverse().find((e) => e.kind === 'REVISIT_APPT');
    const b = appt && appt.body;
    if (b && b.start && Array.isArray(s.appt) && s.appt[0] === b.start && (s.appt[1] || null) === (b.end || null) && JSON.stringify(s.appt) !== JSON.stringify(o.appt || null)) {
      s.appt = o.appt || null;
      if (appt.body.start && s.eta === appt.body.start) s.eta = o.eta || '';
      touched = true;
    }
    const have = new Set((s.items || []).map((i) => i.line_id));
    const used = new Set(mine.map((e) => e.body && e.body.line_id).filter(Boolean));
    for (const it of o.items || []) {
      if (!have.has(it.line_id) && used.has(it.line_id)) { s.items.push({ ...it }); touched = true; }
    }
    // 줄 순서는 이전 목록 순서대로(되살린 줄이 끝으로 가서 '정보 변경'으로 보이지 않게), 새 줄은 뒤에
    const pos = new Map((o.items || []).map((x, i) => [x.line_id, i]));
    s.items = s.items.map((x, i) => [x, pos.has(x.line_id) ? pos.get(x.line_id) : 1e6 + i]).sort((a, b) => a[1] - b[1]).map((x) => x[0]);
    // 이 휴대폰이 현장에서 더한 줄(FIELD_ITEM_ADD)을 PC가 목록에 넣어 돌려보낸 것은 빼 둔다 — 기록에서 다시 만들어진다(같은 줄 ID)
    const addedHere = new Set(mine.filter((e) => e.kind === 'FIELD_ITEM_ADD').map((e) => e.body && e.body.line_id));
    const before = s.items.length;
    s.items = s.items.filter((it) => !(addedHere.has(it.line_id) && !(o.items || []).some((x) => x.line_id === it.line_id)));
    if (s.items.length !== before) touched = true;
    // 이 휴대폰 기록이 있는 줄은 PC가 그 기록으로 바꾼 수량(확인 수량·prior_collected)을 쓰지 않는다 — 기록이 그 값을 정함.
    // 단가·금액 상태(사무실이 확정한 단가 등)는 새 목록 것을 쓴다.
    for (const it of s.items) {
      const o2 = (o.items || []).find((x) => x.line_id === it.line_id);
      if (!o2 || !used.has(it.line_id)) continue;
      const q = { qty: o2.qty, qty_received: o2.qty_received, prior_collected: o2.prior_collected || 0 };
      if (it.qty !== q.qty || it.qty_received !== q.qty_received || (it.prior_collected || 0) !== q.prior_collected) {
        Object.assign(it, q);
        const recv = (it.line_kind || 'RECEIVED') === 'RECEIVED';
        it.amount = !recv ? 0 : it.price_status === 'CONFIRMED' && it.unit_price != null ? it.unit_price * (it.qty_received ?? it.qty) : null;
        touched = true;
      }
    }
    if (touched) n++;
  }
  return n;
}
