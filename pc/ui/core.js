// PC 화면 공통: 화면 조각 만들기(h·btn·표·칩)·서버 부르기(api)·알림(toast)·대화 상자(modal)·세션·작업 감싸기(wrap)·라우터 연결(render).
// 화면 모듈은 이 파일과 widgets.js 만 기대고, 화면 사이 이동은 go()/render() 로 한다(라우터는 pc.js).
import { BUILTIN_FEES } from '/web/fees-data.js';
import { LABELS } from '/web/labels-data.js';

// 운영 수수료표 = 내장 원문 표 + PC에서 승인된 확정 단가
let feeMemo = null;
function FEES() {
  const ov = (boot && boot.fee && boot.fee.overrides) || {};
  const key = JSON.stringify(ov);
  if (feeMemo && feeMemo.key === key) return feeMemo.t;
  const t = { ...BUILTIN_FEES, version_id: (boot && boot.fee && boot.fee.version_id) || BUILTIN_FEES.version_id,
    rows: BUILTIN_FEES.rows.map((r) => (ov[r.id] != null ? { ...r, price: ov[r.id], status: 'CONFIRMED', overridden: true } : r)) };
  feeMemo = { key, t };
  return t;
}
const $app = document.getElementById('app');
let boot = null;       // 설정·팀·기기
// 인증 경계와 단순 bootstrap 재조회는 구분한다. me 객체가 바뀌어도 같은 로그인은 같은 저장 큐다.
let prefsSession = {}, prefsIdentity = '', prefsRevision = 0, confirmedPrefs = null;
const bootstrapPrefsReads = new WeakMap();
function resetPrefsSession(identity = '') {
  // 같은 주소에서 로그아웃해도 이전 관리자의 인증 QR·복구코드 대화 상자는 닫는다.
  [...dlgStack].reverse().forEach((dialog) => { if (dialog._owner === prefsSession) dialog._close(null); });
  prefsSession = {}; prefsIdentity = identity; prefsRevision = 0; confirmedPrefs = null;
}
// 라우터보다 먼저 탐색 세대를 올린다. 늦게 읽은 화면의 응답도 같은 탐색 기준으로 검사한다.
let routeEpoch = 0;
addEventListener('hashchange', () => { routeEpoch++; });
let liveMaps = [];
// 접수 상태·연락·미수거 사유·스티커 확인: 휴대폰·PC 파이썬과 같은 표(data/labels.json → /web/labels-data.js)
const STATUS = LABELS.status;
const CONTACT = LABELS.contact;
const PAY = { NONE: '해당 없음', AMOUNT_PENDING: '금액 확인 대기', PAID_AMOUNT_PENDING: '납부 기록 있음 · 금액 미확정', UNPAID: '미납', UNDERPAID: '부족', PAID: '납부 확인', OVERPAID_REVIEW: '과납 확인 필요',
  REFUND_NEEDED: '환불 필요', OVERREFUNDED_REVIEW: '환불 초과 확인 필요', EXEMPT: '전액 감면' };
const REASON = LABELS.reason;
const STICKER = LABELS.sticker;
const NOTICE = { AGREED: '동의', NOTIFIED: '안내함(답 없음)', REFUSED: '거부' };
const SMS_T = { SOON: '곧 도착', ABSENT: '부재 안내', REVISIT: '재방문 안내' };
const NAV_APP = { kakao: '카카오맵', tmap: 'T맵', naver: '네이버 지도', geo: '기본 지도 앱', 'apple-maps': '애플 지도' };
const NO_PHOTO = { DARK: '어두움', REFUSED: '주민 촬영 거부', CAMERA: '카메라 고장', OTHER: '기타' };
const REFUND_ST = { DRAFT: '자동 생성(신청 전)', REQUESTED: '결재 대기', APPROVED: '결재 완료(지급 전)', REJECTED: '반려', PAID: '지급 완료', VOID: '해소·취소' };
const REFUND_CAUSE = { CANCELLED: '납부 뒤 취소', OVERPAID: '과납', PARTIAL: '일부 수거 차액', MANUAL: '기타' };
const ACCESS = { VIEW: '상세 조회', LIST: '목록 조회', PRINT: '출력', EXPORT: '내보내기', PHOTO: '사진 보기', SEARCH: '주소·중복 조회' };
const RECON = { MATCH: '일치', AMOUNT_DIFF: '금액 다름', UNMATCHED: '접수 연결 불가', DUPLICATE: '파일 안 중복', ALREADY: '이미 반영', AMOUNT_PENDING: '금액 미확정', CANCELLED: '취소된 접수', BAD: '형식 오류' };

// ------------------------------------------------------------ 도우미
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'value') el.value = v;
    else if (k === 'style') el.style.cssText = v; // CSP(style-src 'self')는 style 속성을 막지만 CSSOM 지정은 허용
    else if (k === 'checked') el.checked = !!v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat()) if (c != null && c !== false) el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return el;
}
const btn = (label, onclick, cls = '', extra = {}) => h('button', { type: 'button', class: cls, onclick, ...extra }, label);
// 입력 오류는 해당 화면에서만 유지한다. 화면을 넘어가는 업무 알림은 접수번호와 열기 링크가 있어야 한다.
const toast = (m, bad, request = null) => {
  let box = document.querySelector('.toasts');
  if (!box) { box = h('div', { class: 'toasts', 'aria-live': 'polite' }); document.body.append(box); }
  const target = bad && request?.id && request.receipt_no ? '#/request/' + encodeURIComponent(request.id) : '';
  const previous = document.activeElement;
  const dismiss = () => {
    const restore = t.contains(document.activeElement);
    t.remove();
    if (restore) (previous?.isConnected && previous !== document.body ? previous : document.querySelector('main h1'))?.focus({ preventScroll: true });
  };
  const t = h('div', { class: 'toast' + (bad ? ' bad' : ''), role: bad ? 'alert' : 'status',
    onclick: (e) => { if (!e.target.closest('a,button')) dismiss(); } },
    h('span', {}, target ? h('strong', {}, request.receipt_no + ' · ') : null, m,
      target ? h('a', { href: target, onclick: () => t.remove() }, '해당 건 열기') : null),
    bad ? btn('닫기', dismiss, 'x', { 'aria-label': '알림 닫기' }) : null);
  t.dataset.route = location.hash;
  if (target) t.dataset.target = target;
  t.dataset.at = Date.now();
  box.append(t); while (box.children.length > 2) box.firstChild.remove();
  if (!bad) setTimeout(() => t.remove(), 3000);
};
addEventListener('hashchange', () => document.querySelectorAll('.toasts .toast').forEach((t) => {
  if (t.dataset.target ? location.hash === t.dataset.target :
    t.classList.contains('bad') ? t.dataset.route !== location.hash : Date.now() - +t.dataset.at > 1500) t.remove();
}));
const fmtPhone = (p) => (p && p.length === 11 ? `${p.slice(0, 3)}-${p.slice(3, 7)}-${p.slice(7)}` : p || '');
const go = (hash) => { if (location.hash === hash) render(true); else location.hash = hash; };  // 같은 주소면 다시 그린다
const chip = (text, cls = '') => h('span', { class: 'chip ' + cls }, text);
// 색 규칙(휴대폰과 같음): 녹색=완료, 노랑=사람이 봐야 함(확인 필요·재방문), 빨강=막힘·거부, 파랑=정보(처리 중·현장 추가), 회색=중립(취소 포함)
// 화면 공통 틀: 제목 줄(오른쪽 도구), 목록 머리줄(총 N건 · 단추), 가로 스크롤되는 격자 표
const pagehead = (title, ...tools) => h('div', { class: 'pagehead' }, h('h1', {}, title), tools.length ? h('div', { class: 'row' }, ...tools) : null);
const gridbar = (count, ...right) => h('div', { class: 'gridbar' }, count != null ? h('span', { class: 'cnt' }, '총 ', h('b', {}, String(count)), '건') : null, h('span', { class: 'grow' }), ...right);
// sort: { key, cols, note } 를 주면 열 머리 정렬(아래 sortable). cols[i] = 'text'|'num'|'date'|null(정렬 안 함)
function grid(head, rowsArr, { cls = '', empty = '자료가 없습니다.', num = [], sort = null } = {}) {
  const table = h('table', { class: 'grid ' + cls }, h('thead', {}, h('tr', {}, ...head.map((t, i) => h('th', { scope: 'col', class: num.includes(i) ? 'num' : null }, t)))),
    h('tbody', {}, ...(rowsArr.length ? rowsArr.map((cells) => (cells instanceof Node ? cells : h('tr', {}, ...cells.map((c, i) => (c instanceof Node && c.tagName === 'TD' ? c : h('td', { class: num.includes(i) ? 'num' : null }, c)))))) : [h('tr', {}, h('td', { colspan: head.length, class: 'muted' }, empty))])));
  return h('div', { class: 'tablewrap' }, sort ? sortable(table, sort) : table);
}
// 정렬 값을 따로 가진 칸: 화면 글자(예: 연도 없는 시각 '11. 16. 09:30')와 비교 값(원래 ISO 시각)을 나눈다.
const cell = (content, sortValue, cls = null) => h('td', { class: cls, 'data-sort': sortValue ?? '' }, content);

// ------------------------------------------------------------ 표 정렬(화면 안)
// 열 머리를 정렬 단추(접수 목록과 같은 button.sort·aria-sort)로 바꾸고, 누를 때마다 오름 → 내림 → 원래 순서.
// 행(tr) 노드를 그대로 옮기므로 행에 붙은 처리·입력·고름 상태가 남는다. 빈 값은 방향과 무관하게 뒤, 같은 값은 원래 순서(안정 정렬).
// 합계 행(class sum·total 또는 data-sort-fixed)과 '자료 없음'처럼 한 칸으로 합친 행은 움직이지 않는다(위에 있던 것은 위, 나머지는 아래).
// 정렬 상태는 key 별로 이 세션(페이지를 다시 읽기 전까지) 기억해, 화면을 다시 그려도 같은 정렬로 보인다.
// tbody 를 새 행으로 다시 채우면 그 순서를 '원래 순서'로 삼아 같은 정렬을 곧바로 다시 적용한다.
// note: 서버가 쪽을 나눠 보내는 표 등 '보이는 행 안에서만' 정렬함을 알릴 글(머리 단추 설명과 표 아래 작은 글씨).
const tableSorts = new Map();
const sortCollator = new Intl.Collator('ko', { numeric: true, sensitivity: 'base' });
function sortValueOf(td, type) {
  if (!td) return null;
  const own = td.dataset.sort ?? td.querySelector('[data-sort]')?.dataset.sort;
  const raw = (own ?? td.textContent).trim();
  if (!raw || raw === '-' || raw === '—') return null;
  if (type === 'num') { const m = raw.replace(/,/g, '').match(/[-+]?\d+(?:\.\d+)?/); return m ? Number(m[0]) : null; }
  if (type === 'date') { const d = raw.replace(/\D/g, ''); return d || null; }
  return raw;
}
function sortable(table, { key, cols = [], note = '' } = {}) {
  const headRow = table.tHead?.rows[0];
  if (!headRow || !key) return table;
  const order = new WeakMap();   // 행 → 원래 순서
  let seq = 0;
  const st = tableSorts.get(key) || { col: -1, dir: '' };
  if (st.col >= 0 && !cols[st.col]) { st.col = -1; st.dir = ''; }  // 열 구성이 바뀌어 그 열을 더 정렬하지 않으면 원래 순서
  tableSorts.set(key, st);
  const help = '눌러서 정렬: 오름차순 → 내림차순 → 원래 순서' + (note ? ` (${note})` : '');
  const ths = [...headRow.cells];
  const buttons = [];
  ths.forEach((th, i) => {
    if (!cols[i]) return;
    const arr = h('span', { class: 'arr', 'aria-hidden': 'true' });
    const b = h('button', { type: 'button', class: 'sort', title: help, onclick: () => {
      if (st.col !== i) { st.col = i; st.dir = 'asc'; } else if (st.dir === 'asc') st.dir = 'desc'; else { st.col = -1; st.dir = ''; }
      apply();
    } }, ...th.childNodes, arr);
    th.replaceChildren(b);
    buttons[i] = { th, b, arr };
  });
  if (note) table.append(h('caption', { class: 'sortnote muted small' }, `열 머리를 누르면 ${note}`));
  const fixed = (tr) => tr.classList.contains('sum') || tr.classList.contains('total') || 'sortFixed' in tr.dataset || (tr.cells.length === 1 && tr.cells[0].colSpan > 1);
  function apply() {
    buttons.forEach((x, i) => {
      if (!x) return;
      const on = st.col === i;
      x.th.setAttribute('aria-sort', on ? (st.dir === 'desc' ? 'descending' : 'ascending') : 'none');
      x.b.classList.toggle('on', on);
      x.arr.textContent = on ? (st.dir === 'desc' ? '▼' : '▲') : '↕';
    });
    for (const tb of table.tBodies) {
      const rows = [...tb.rows];
      rows.forEach((tr) => { if (!order.has(tr)) order.set(tr, seq++); });
      const movable = rows.filter((tr) => !fixed(tr));
      if (!movable.length) continue;
      const first = rows.indexOf(movable[0]);
      const top = rows.slice(0, first).filter(fixed), bottom = rows.slice(first).filter(fixed);
      const type = cols[st.col], sign = st.dir === 'desc' ? -1 : 1;
      const keyed = movable.map((tr) => ({ tr, o: order.get(tr), v: st.col >= 0 ? sortValueOf(tr.cells[st.col], type) : null }));
      keyed.sort((a, b) => {
        if (st.col >= 0 && (a.v == null) !== (b.v == null)) return a.v == null ? 1 : -1;
        let c = 0;
        if (st.col >= 0 && a.v != null) c = type === 'num' ? a.v - b.v : type === 'date' ? (a.v < b.v ? -1 : a.v > b.v ? 1 : 0) : sortCollator.compare(a.v, b.v);
        return c * sign || a.o - b.o;
      });
      const next = [...top, ...keyed.map((x) => x.tr), ...bottom];
      if (next.some((tr, i) => tr !== rows[i])) tb.append(...next);
    }
    watch.takeRecords();  // 직접 옮긴 것은 다시 정렬할 변화로 보지 않는다
  }
  // 화면이 tbody(또는 표의 tbody 자체)를 새로 채우면 다시 정렬한다. 칸 안 내용 변화는 무시.
  const watch = new MutationObserver((records) => {
    if (!records.some((r) => r.target.tagName === 'TBODY' || r.target === table)) return;
    if (st.col < 0) { [...table.tBodies].forEach((tb) => [...tb.rows].forEach((tr) => { if (!order.has(tr)) order.set(tr, seq++); })); return; }
    apply();
  });
  watch.observe(table, { childList: true, subtree: true });
  apply();
  return table;
}
const searchbox = (pairs, ...btns) => h('div', { class: 'card searchbox', role: 'search', 'aria-label': '조회조건' }, h('div', { class: 'cond' }, ...pairs.flatMap(([l, v, wide]) => [h('span', { class: 'cond-l' }, l), h('div', { class: 'cond-v' + (wide ? ' ' + wide : '') }, ...[].concat(v))])),
  btns.length ? h('div', { class: 'cond-btns' }, ...btns) : null);
const statusChip = (s) => chip(STATUS[s] || s, s === 'DONE' ? 'ok' : ['PARTIAL', 'NOT_COLLECTED', 'ON_HOLD'].includes(s) ? 'warn' : s === 'CANCELLED' ? 'neutral' : ['IN_PROGRESS', 'ASSIGNED'].includes(s) ? 'info' : '');

// 세션이 끝난 뒤(401) 요청하면 화면(작성 중인 양식)은 그대로 두고 로그인 대화 상자를 띄운 뒤, 다시 로그인하면 같은 요청을 한 번 더 보낸다.
function checkPrefsOwner(owner) {
  if (owner && prefsSession !== owner) throw new Error('접속 계정이 바뀌어 이전 화면 설정을 적용하지 않았습니다.');
}
async function apiRaw(path, { method = 'GET', body, raw, retry = true, signal, _readBudget, _prefsOwner } = {}) {
  checkPrefsOwner(_prefsOwner);
  const r = await fetch('/api/' + path, {
    method, credentials: 'same-origin',
    headers: { 'X-DG-CSRF': '1', ...(raw ? { 'Content-Type': 'application/octet-stream' } : body ? { 'Content-Type': 'application/json' } : {}) },
    body: raw || (body ? JSON.stringify(body) : undefined),
    ...(signal ? { signal } : {}),
  });
  checkPrefsOwner(_prefsOwner);
  if (r.status === 401) {
    const data = await r.clone().json().catch((e) => { if (signal?.aborted) throw e; return {}; });
    checkPrefsOwner(_prefsOwner);
    if (data.login) {
      if (boot && retry) {
        // 사람의 비밀번호 입력은 네트워크 조회 시간이 아니다. 재인증 뒤에는 새 예산으로 같은 조회를 잇는다.
        _readBudget?.pause();
        try { await relogin(); } finally { _readBudget?.resume(); }
        checkPrefsOwner(_prefsOwner);
        return apiRaw(path, { method, body, raw, retry: false, signal: _readBudget?.signal || signal, _readBudget, _prefsOwner });
      }
      setBoot(null, { sessionChanged: true }); render(); throw new Error('로그인이 필요합니다');
    }
  }
  if (r.ok) touchSession();
  return r;
}
// 오류에는 HTTP 상태(status)와 응답(data)을 붙인다: 409(다른 곳에서 바뀜)는 화면이 따로 안내한다
async function api(path, opts = {}) {
  const prefsRead = path === 'bootstrap' ? { session: prefsSession, revision: prefsRevision } : null;
  // 시작 화면의 GET만 명시적으로 제한한다. 저장·가져오기·파일 응답의 기존 수명은 바꾸지 않는다.
  const bounded = (opts.method || 'GET').toUpperCase() === 'GET' && Number.isFinite(opts.timeoutMs) && opts.timeoutMs > 0;
  let timer = null, forwardAbort = null, expired = false;
  const readBudget = bounded ? {
    signal: null,
    pause() {
      if (timer !== null) { clearTimeout(timer); timer = null; }
      if (forwardAbort) { opts.signal.removeEventListener('abort', forwardAbort); forwardAbort = null; }
    },
    resume() {
      this.pause(); expired = false;
      const controller = new AbortController(); this.signal = controller.signal;
      if (opts.signal) {
        forwardAbort = () => controller.abort(opts.signal.reason);
        if (opts.signal.aborted) forwardAbort();
        else opts.signal.addEventListener('abort', forwardAbort, { once: true });
      }
      timer = setTimeout(() => { expired = true; controller.abort(); }, opts.timeoutMs);
    },
  } : null;
  readBudget?.resume();
  try {
    const r = await apiRaw(path, readBudget ? { ...opts, signal: readBudget.signal, _readBudget: readBudget } : opts);
    const data = await r.json().catch((e) => { if ((readBudget?.signal || opts.signal)?.aborted) throw e; return {}; });
    if (!r.ok) { const e = new Error(data.error || '오류'); e.status = r.status; e.data = data; throw e; }
    if (prefsRead && data?.me) bootstrapPrefsReads.set(data, prefsRead);
    return data;
  } catch (e) {
    if (expired) { const timeout = new Error('PC 서버 응답을 기다리는 시간이 지났습니다. 서버 상태를 확인한 뒤 다시 시도해 주세요.'); timeout.code = 'READ_TIMEOUT'; throw timeout; }
    throw e;
  } finally { readBudget?.pause(); }
}
const post = (path, body) => api(path, { method: 'POST', body });
const isStale = (e) => e && e.status === 409;
// 요청 번호와 보낸 본문을 함께 보관한다. 응답을 잃었을 때 다른 입력을 과거 요청의 성공으로 처리하지 않는다.
const uuid = () => (crypto.randomUUID ? crypto.randomUUID() : [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, '0')).join(''));
const REQ_IDS = new Map(), pendingRequests = new Map();
const RETRY_WINDOW_MS = 24 * 60 * 60 * 1000;  // pc/dgpc/core.py의 IDEM_HOURS와 같은 보관 기간
const reqId = (key) => { if (!REQ_IDS.has(key)) REQ_IDS.set(key, uuid()); return REQ_IDS.get(key); };
const reqDone = (key) => { pendingRequests.delete(key); REQ_IDS.delete(key); };
function requestSignature(path, json) {
  const body = JSON.parse(json);
  // 재시도하는 동안 늘어난 측정 시간은 같은 업무다. 서버에는 처음 보낸 시간을 그대로 보낸다.
  if (path === 'requests') delete body.intake_secs;
  if (path === 'close') delete body.close_secs;
  return path + '\n' + JSON.stringify(body);
}
function checkPending(request) {
  if (request.owner !== (boot?.me?.username || '')) throw new Error('로그인 사용자가 바뀌었습니다. 이전 기록을 확인한 뒤 저장해 주세요.');
  if (request.uncertain && Date.now() - request.sentAt >= RETRY_WINDOW_MS)
    throw new Error('이전 요청의 확인 기간(24시간)이 지났습니다. 중복 처리를 막기 위해 다시 보내지 않았습니다. 기존 기록을 직접 확인해 주세요.');
}
function sendPending(key, request) {
  checkPending(request);
  if (request.inFlight) return request.inFlight;
  request.inFlight = (async () => {
    try {
      const result = await post(request.path, { ...JSON.parse(request.json), client_req_id: request.id });
      if (pendingRequests.get(key) === request) reqDone(key);
      return result;
    } catch (e) {
      // 첫 응답이 입력 오류 등으로 확정 거절된 때는 고쳐 쓸 수 있다. 응답 유실 이력이 있으면 확인 전까지 보존한다.
      if (!request.uncertain && e.status >= 400 && e.status < 500 && e.status !== 408) {
        if (pendingRequests.get(key) === request) reqDone(key);
      } else request.uncertain = true;
      throw e;
    } finally { request.inFlight = null; }
  })();
  return request.inFlight;
}
async function postOnce(key, path, body) {
  const json = JSON.stringify(body || {}), signature = requestSignature(path, json), owner = boot?.me?.username || '';
  let request = pendingRequests.get(key);
  if (request && request.owner !== owner) { reqDone(key); request = null; }  // 다음 사용자에게 이전 본문을 넘기지 않는다.
  if (request) checkPending(request);
  if (request && request.signature !== signature) {
    const confirmed = await modal({ title: '이전 요청의 반영 확인', ok: '이전 요청 확인', cancel: '돌아가기',
      body: [h('p', {}, '앞서 보낸 요청의 응답을 받지 못했습니다. 현재 변경값은 저장하지 않고, 이전 내용을 같은 요청 번호로 다시 보내 반영 여부부터 확인합니다.'),
        h('p', { class: 'muted small' }, '확인한 뒤 기존 기록을 살펴보고 필요한 내용을 별도로 저장해 주세요.')],
      onOk: async () => { await sendPending(key, request); return true; } });
    throw new Error(confirmed ? '이전 요청의 반영을 확인했습니다. 현재 변경값은 저장하지 않았습니다. 기존 기록을 확인한 뒤 다시 저장해 주세요.'
      : '이전 요청의 반영 여부를 먼저 확인해 주세요. 현재 변경값은 저장하지 않았습니다.');
  }
  if (!request) {
    request = { id: reqId(key), path, json, signature, owner, sentAt: Date.now(), uncertain: false, inFlight: null };
    pendingRequests.set(key, request);
  }
  return sendPending(key, request);
}

// ------------------------------------------------------------ 백그라운드 작업 (백업·파기·사진 정리·전체 무결성 검사): 오른쪽 아래 진행 띠, GET /api/jobs/{id}를 불러 끝나면 결과
function jobsPanel() {
  let box = document.querySelector('.jobs');
  if (!box) { box = h('div', { class: 'jobs', 'aria-live': 'polite', role: 'status' }); document.body.append(box); }
  return box;
}
async function runJob(path, body, label) {
  const start = await post(path, body);
  if (!start.job_id) return start;  // 이전 서버(바로 결과)
  const bar = h('progress', { max: 1, 'aria-label': `${label} 진행` });
  const txt = h('span', { class: 'jt' }, '대기 중');
  const row = h('div', { class: 'jobrow', 'data-job': start.job_id }, h('b', {}, label), txt, bar);
  jobsPanel().append(row);
  try {
    for (let i = 0; ; i++) {
      await new Promise((res) => setTimeout(res, i < 4 ? 400 : 900));
      const j = await api('jobs/' + start.job_id);
      if (j.total) { bar.max = j.total; bar.value = j.progress || 0; txt.textContent = `${(j.progress || 0).toLocaleString()} / ${j.total.toLocaleString()}`; }
      else txt.textContent = j.status === 'RUNNING' ? '진행 중…' : j.status === 'QUEUED' ? '대기 중' : '';
      if (j.status === 'DONE') { row.classList.add('done'); txt.textContent = '끝'; bar.max = 1; bar.value = 1; setTimeout(() => row.remove(), 4000); return j.result; }
      if (j.status === 'FAILED') { row.classList.add('bad'); txt.textContent = '실패'; setTimeout(() => row.remove(), 8000); throw new Error(`${label} 실패: ${j.error || ''}`); }
    }
  } catch (e) { if (!row.classList.contains('bad')) { row.classList.add('bad'); setTimeout(() => row.remove(), 8000); } throw e; }
}

// 주민 안내 문구(이름·연락처·주소 없음)를 받아 클립보드로. 클립보드를 못 쓰면(LAN의 http 등) 고를 수 있는 글 상자로 보여 준다.
async function copyNotice(id) {
  const r = await apiRaw(`requests/${id}/notice`);
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || '안내 문구를 만들지 못했습니다.');
  const text = await r.text();
  try { await navigator.clipboard.writeText(text); toast('주민 안내 문구를 복사했습니다 (문자·메신저에 붙여 넣기)'); return text; } catch { /* 아래 상자 */ }
  const ta = h('textarea', { rows: 9, class: 'fill', readonly: true, 'aria-label': '주민 안내 문구' }, text);
  setTimeout(() => ta.select(), 40);
  await modal({ title: '주민 안내 문구', ok: '닫기', cancel: null, body: [h('p', { class: 'muted small' }, '복사가 막혀 있어 글을 보여 줍니다. Ctrl+C로 복사하세요.'), ta] });
  return text;
}
// 파일 내려받기 (CSV 등): 서버가 준 파일 이름 대신 화면에서 정한 이름으로 저장
async function download(path, filename, opts = {}) {
  const r = await apiRaw(path, opts);
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || '내보내기 실패');
  const url = URL.createObjectURL(await r.blob());
  const a = h('a', { href: url, download: filename });
  document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 5000);
}

// ------------------------------------------------------------ 대화 상자 (window.prompt·confirm 대신: 제목 연결·초점 가둠·Esc 닫기)
let dlgSeq = 0;
const dlgStack = [];
// extra: [{ label, value, cls }] — 확인·취소 말고 다른 답(누르면 value로 닫힘). sticky: 화면을 옮겨도 닫지 않음(다시 로그인)
// onOk 처리 중(서버 요청 진행 중)에는 취소·다른 답·Esc·화면 이동으로 닫지 않는다: 서버는 계속 처리하므로
// 중간에 닫으면 한 번만 주는 응답(백업 개인키 등)이나 결과 안내를 잃는다. 끝나면 결과로 닫힌다.
// 처리 중인 대화 상자는 닫히지 않는다(응답을 잃지 않게). 다만 이 시간이 지나도 응답이 없으면(PC 서버 멈춤·연결 끊김)
// [기다리지 않고 닫기]를 보여 화면에 갇히지 않게 한다. 그때 닫으면 결과를 못 받을 수 있으므로 새로 고쳐 확인하라고 알린다.
const MODAL_STUCK_MS = 30_000;
function modal({ title, body = [], ok = '확인', cancel = '취소', danger = false, wide = false, onOk, extra = [], sticky = false, enterSubmit = true, owner } = {}) {
  return new Promise((resolve) => {
    const id = `dlg${++dlgSeq}`;
    const prev = document.activeElement;
    let busy = false;
    const msg = h('p', { class: 'msg', role: 'alert' });
    const busyMsg = h('span', { class: 'dlg-busy', role: 'status', 'aria-live': 'polite' });
    const okB = btn(ok, null, danger ? 'danger' : 'primary', { 'data-dlg-ok': '1' });
    const noB = cancel ? btn(cancel, () => { if (!busy) close(null); }) : null;
    const exB = extra.map((x) => btn(x.label, () => { if (!busy) close(x.value); }, x.cls || ''));
    const stuckB = btn('기다리지 않고 닫기', () => close(null), 'ghost', { hidden: true });
    let stuckTimer = null;
    const box = h('div', { class: 'dlg' + (wide ? ' wide' : ''), role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': id + 't', tabindex: '-1' },
      h('h2', { id: id + 't' }, title), h('div', { class: 'dlg-b' }, ...body), msg, h('div', { class: 'dlg-btns' }, busyMsg, stuckB, noB, ...exB, okB));
    const back = h('div', { class: 'dlg-back' }, box);
    const setBusy = (on) => {
      busy = on;
      box.setAttribute('aria-busy', on ? 'true' : 'false');
      for (const b of [okB, noB, ...exB]) if (b) { b.disabled = on; if (on) b.setAttribute('aria-busy', 'true'); else b.removeAttribute('aria-busy'); }
      busyMsg.textContent = on ? '처리 중입니다. 끝날 때까지 기다려 주세요.' : '';
      clearTimeout(stuckTimer); stuckB.hidden = true;
      if (on) stuckTimer = setTimeout(() => {
        if (!busy || closed) return;
        stuckB.hidden = false;
        busyMsg.textContent = '응답이 늦습니다. 닫으면 결과를 받지 못할 수 있으니, 닫은 뒤 화면을 새로 고쳐 처리됐는지 확인하세요.';
      }, MODAL_STUCK_MS);
    };
    const focusables = () => [...box.querySelectorAll('button, input, select, textarea, a[href], [tabindex="0"]')].filter((el) => !el.disabled && !el.hidden && el.offsetParent !== null);
    const key = (e) => {
      if (dlgStack[dlgStack.length - 1] !== back) return;
      if (e.key === 'Escape' && busy) { e.preventDefault(); e.stopPropagation(); }
      else if (e.key === 'Escape' && cancel) { e.preventDefault(); e.stopPropagation(); close(null); }
      else if (e.key === 'Tab') {
        const f = focusables(); if (!f.length) return;
        const i = f.indexOf(document.activeElement);
        if (e.shiftKey && (i <= 0)) { e.preventDefault(); f[f.length - 1].focus(); }
        else if (!e.shiftKey && i === f.length - 1) { e.preventDefault(); f[0].focus(); }
        else if (i < 0) { e.preventDefault(); f[0].focus(); }
      } else if (enterSubmit && e.key === 'Enter' && e.target && e.target.tagName === 'INPUT' && box.contains(e.target) && !['checkbox', 'file'].includes(e.target.type)) { e.preventDefault(); okB.click(); }
    };
    let closed = false;
    const close = (v) => { if (closed) return; closed = true; clearTimeout(stuckTimer); back.remove(); const i = dlgStack.indexOf(back); if (i >= 0) dlgStack.splice(i, 1); document.removeEventListener('keydown', key, true); if (prev && prev.isConnected && prev.focus) prev.focus(); resolve(v); };
    back._close = close; back._sticky = sticky; back._busy = () => busy; back._owner = owner;
    okB.addEventListener('click', async () => {
      if (busy) return;
      msg.textContent = ''; setBusy(true);
      try { const v = onOk ? await onOk() : true; close(v === undefined ? true : v); } catch (e) { msg.textContent = e.message; } finally { setBusy(false); }
    });
    document.addEventListener('keydown', key, true);
    document.body.append(back); dlgStack.push(back);
    // 처음 초점: 이미 상자 안 칸에 초점이 있으면(바로 입력을 시작함) 옮기지 않는다
    setTimeout(() => { if (!box.contains(document.activeElement) || document.activeElement === box) (box.querySelector('input:not([type=hidden]):not([readonly]), select, textarea') || okB).focus(); }, 20);
  });
}
const confirmDlg = (title, text, opts = {}) => modal({ title, body: [h('p', {}, text), ...(opts.more || [])], ok: opts.ok || '확인', danger: !!opts.danger, cancel: opts.cancel || '취소' });
// 화면을 옮기면(주소 바뀜) 열린 대화 상자를 닫는다(취소로) — 옛 화면의 대화 상자가 새 화면 위에 남지 않게. 다시 로그인 상자는 남긴다.
// 처리 중인 상자는 남겨 두었다가 처리가 끝나면 결과로 닫는다(응답을 잃지 않게).
addEventListener('hashchange', () => { [...dlgStack].reverse().forEach((b) => { if (!b._sticky && b._close && !b._busy?.()) b._close(null); }); });
function promptDlg(title, label, opts = {}) {
  const inp = h('input', { placeholder: opts.placeholder || '', class: 'fill' });
  return modal({ title, ok: opts.ok || '확인', danger: !!opts.danger, body: [...(opts.lead || []), h('label', { class: 'f' }, label, inp)],
    onOk: () => { if (!inp.value.trim()) throw new Error(`${label}을(를) 적어 주세요.`); return inp.value.trim(); } });
}
// 사유 코드 고르기 + 직접 입력 (기타는 글 필수)
// 이미 수거한 접수(수거 완료·일부 수거)는 운영 관리자만 취소한다. 서버(intake._cancel)가 같은 규칙으로 막고, 화면은 사유를 적기 전에 알려 준다.
// 상태 이름만 보지 않는다: 일부 수거 뒤 재방문으로 다시 배정하면 상태는 '배정'이지만 수거한 품목(state.lines)은 그대로다.
const collectedRequest = (r) => r.status === 'DONE' || r.status === 'PARTIAL' || ((r.state && r.state.lines) || []).some((l) => l.qty_collected > 0);
const COLLECTED_CANCEL_BLOCKED = '이미 수거한 접수(수거 완료·일부 수거, 재방문 배정 포함)는 운영 관리자만 취소할 수 있습니다. 금액만 바로잡으려면 수납 기록 정정이나 일부 수거 차액 환불을 쓰세요.';
const COLLECTED_CANCEL_WARNING = '이미 수거한 접수입니다. 취소하면 수거 결과가 취소로 바뀌고 납부 기록 전액이 환불 대상이 됩니다. 수거 결과가 다른 접수에 잘못 들어온 경우처럼 꼭 필요할 때만 취소하세요.';
function reasonFields(codes, label = '사유') {
  const sel = h('select', {}, h('option', { value: '' }, `(${label} 고르기)`), ...Object.entries(codes).map(([k, t]) => h('option', { value: k }, k === 'OTHER' ? '기타(직접 입력)' : t)));
  const txt = h('input', { placeholder: '직접 입력 (기타는 필수, 그 밖에는 덧붙일 말)', class: 'fill' });
  return { nodes: [h('label', { class: 'f' }, label, sel), h('label', { class: 'f' }, '내용', txt)],
    get: () => { if (!sel.value) throw new Error(`${label}를 고르세요.`); if (sel.value === 'OTHER' && !txt.value.trim()) throw new Error('기타 사유는 내용을 적어 주세요.'); return { code: sel.value, text: txt.value.trim() }; },
    sel, txt };
}
function reasonDlg(title, codes, opts = {}) {
  const f = reasonFields(codes, opts.label || '사유');
  if (opts.code) f.sel.value = opts.code;
  return modal({ title, ok: opts.ok || '확인', danger: !!opts.danger, wide: !!opts.wide, body: [...(opts.lead || []), ...(opts.before || []), ...f.nodes, ...(opts.extra || [])],
    onOk: async () => { const v = { ...f.get(), ...(opts.collect ? await opts.collect() : {}) }; return opts.submit ? opts.submit(v) : v; } });
}

// 다시 로그인 (세션 만료 뒤): 같은 계정으로만, 화면은 그대로
// 401은 까닭을 알려 주지 않는다. 마지막 응답 뒤 만료 시간이 지났을 때만 오래 두어 끊긴 것으로 말하고, 그 밖(중지·비밀번호 재설정 등)은 끊겼다고만 한다.
let reauth = null;
function relogin() {
  if (reauth) return reauth;
  const me = boot.me, idle = Date.now() - sessAt >= sessIdleMs();
  const pw = h('input', { type: 'password', autocomplete: 'current-password', 'aria-label': '비밀번호' });
  reauth = modal({ title: '다시 로그인', ok: '로그인하고 계속', cancel: '로그인 화면으로', sticky: true,
    body: [h('p', {}, `${idle ? '오래 조작하지 않아 로그아웃되었습니다.' : '로그인이 끊겼습니다.'} 작성 중인 내용은 그대로 있습니다. 다시 로그인하면 하던 작업을 이어서 보냅니다. 다시 로그인되지 않으면 관리자에게 문의하세요.`),
      h('label', { class: 'f' }, '아이디', h('input', { value: me.username, readonly: true })), h('label', { class: 'f' }, '비밀번호', pw)],
    onOk: async () => {
      const r = await fetch('/api/login', { method: 'POST', credentials: 'same-origin', headers: { 'X-DG-CSRF': '1', 'Content-Type': 'application/json' }, body: JSON.stringify({ username: me.username, password: pw.value }) });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error || '로그인하지 못했습니다.');
      return true;
    } }).then((v) => {
    reauth = null;
    if (!v) { setBoot(null, { sessionChanged: true }); render(); throw new Error('로그인이 필요합니다'); }
    touchSession(); toast('다시 로그인했습니다');
  });
  return reauth;
}
// 세션 만료 2분 전 알림 + [연장]
let sessTimer = null, sessAt = 0;
const sessIdleMs = () => (boot.session_idle_s || 1800) * 1000;
function touchSession() {
  if (!boot) return;
  sessAt = Date.now();
  clearTimeout(sessTimer);
  document.querySelectorAll('.sess-warn').forEach((x) => x.remove());
  const idle = sessIdleMs();
  sessTimer = setTimeout(() => {
    if (!boot) return;
    const bar = h('div', { class: 'sess-warn', role: 'alert' }, h('span', {}, '2분 뒤 자동으로 로그아웃됩니다. 작성 중인 내용은 화면에 남습니다.'),
      btn('연장', async () => { try { await api('me'); toast('로그인 시간을 연장했습니다'); } catch (e) { toast(e.message, true); } }, 'primary small'));
    document.body.append(bar);
  }, Math.max(5000, idle - 120000));
}
// 작업이 끝나 다시 그릴 때, 그 사이 다른 화면으로 옮겼으면 새 화면(입력 중인 양식)을 덮지 않는다.
// 진행 중인 작업을 시작한 화면(hash)별로 센다: 작업이 겹쳐도(화면 안 여러 카드가 동시에 불러오기) 기준이 흐트러지지 않게.
// 두 번 누름 막기: 누른 단추(e.currentTarget)를 작업이 끝날 때까지 끈다. Ctrl+Enter도 같은 단추를 누르므로 같은 보호를 받는다.
const pendingActions = new Map();
const wrap = (fn, msgEl) => async (...a) => {
  const ev = a[0];
  const b = ev && typeof ev === 'object' && 'currentTarget' in ev && ev.currentTarget instanceof HTMLButtonElement ? ev.currentTarget : null;
  if (b && (b.disabled || b.dataset.busy)) return;
  if (b) { b.dataset.busy = '1'; b.disabled = true; b.setAttribute('aria-busy', 'true'); }
  const at = location.hash;
  pendingActions.set(at, (pendingActions.get(at) || 0) + 1);
  try { if (msgEl) { msgEl.textContent = ''; msgEl.className = 'msg'; } await fn(...a); }
  catch (e) { if (msgEl) { msgEl.textContent = e.message; msgEl.className = 'err'; } else toast(e.message, true); }
  finally {
    const n = pendingActions.get(at) - 1; if (n > 0) pendingActions.set(at, n); else pendingActions.delete(at);
    if (b && b.dataset.busy) { delete b.dataset.busy; b.disabled = false; b.removeAttribute('aria-busy'); }
  }
};

// ------------------------------------------------------------ 로그인
const ACTION = { CREATE: '등록', UPDATE: '수정', REORDER: '순서 변경', CANCEL: '취소', LOCATION: '위치 지정', ASSIGN: '배정', LOGIN: '로그인', LOGIN_FAIL: '로그인 실패', PASSWORD: '비밀번호 변경',
  PC_COLLECTION: '수거 결과 저장', COLLECTION_DATE: '수거로 예정일 실적 변경', RESULT_LATE: '마감 뒤 휴대폰 결과 반영', REVENUE_DATE: '납부·지급일 세입 변경',
  CHECK_LABELS: '실물 배출표 확인',
  ACTIVE: '사용', DEACTIVATE: '중지', IMPORT: '가져오기', RESOLVE: '충돌 처리', VOID: '정정', CLOSE: '마감', RECEIPT: '수신 확인', BACKUP: '백업', RESTORE: '복원', PURGE: '사진 정리',
  CONFIRM: '배정 확정', PRINT: '배차표 인쇄', DISPLAY: 'QR 표시', SAVE: '저장', REGISTER: '휴대폰 등록', STATUS: '상태 변경', RESOLVE_APPLY: '충돌 반영', RESOLVE_REJECT: '충돌 거부',
  APPROVE: '승인', REJECT: '반려', DRAFT: '개정안 작성', RESULT: '결과 반영', SOLO: '단독 자료 옮김', EXPORT: '내보내기', LINK_SIMILAR: '유사 품목 적용', UNLINK_SIMILAR: '유사 품목 해제',
  REVISIT_APPT: '재방문 약속', COMPLETE: '완료', REOPEN: '다시 열기', ADD: '추가', CREW: '팀 연결', OVERRIDE: '보정값', PAY: '납부', REFUND: '환불', REFUND_PAY: '지급',
  CARRY: '마감 이월', RESCHEDULE: '예정일 변경', SET_DONG: '동 지정', DELETE: '삭제', PRINT_RECEIPT: '접수증 출력', PRINT_LABEL: '배출 표지 출력', KEYGEN: '백업 키 생성',
  AUTO_BACKUP: '자동 백업', PURGE_PII: '개인정보 파기', CHECK: '접속기록 점검', VERIFY: '무결성 검사', RECON: '대사 반영', REQUEST: '환불 신청', REDUCTION: '감면 적용', REDUCTION_CLEAR: '감면 해제',
  APPLY: '반영', FINISH: '현장 업무 보류 끝내기', ISSUE: '현장 QR 발급', FIELD_CHECK: '현장 접수 사무실 확인', PHONE_CONFIRM: '휴대폰 입력 확인', EDIT: '배정 고침',
  VISIT_REMOVED: '방문 빠짐', ROUTE_REVIEW: '노선 다시 확인 필요', LIST_CHANGED: '목록 바뀜', ROUTE_MATRIX: '도로 거리 계산', REVIEW: '검토 기록',
  RESOLVE_BULK_APPLY: '충돌 한꺼번에 반영', RESOLVE_BULK_REJECT: '충돌 한꺼번에 거부', RETIRE_DUPLICATE: '중복 접수 정리', ARCHIVE: '목록에서 숨김', DONG_SCOPE: '담당 동 변경',
  DEVICE_APPROVAL_ENROLL: '관리자 OTP 등록', DEVICE_APPROVAL_ROTATE: '관리자 OTP 변경', DEVICE_APPROVAL_RECOVERY_USED: '관리자 OTP 복구 코드 사용',
  DEVICE_APPROVAL_AUTHORIZE: '수거폰 사용 승인', DEVICE_APPROVAL_THROTTLED: '수거폰 승인 잠김(여러 번 틀림)',
  RECEIVE: '받음', DISTRIBUTE: '배부', USE: '사용', LINK_MANUAL: '실물 대조 배정', RECONCILE: '배정 다시 맞춤', PRINT_NUMBERED_LABEL: '숫자 배출표 인쇄',
  VERIFY_FULL: '무결성 전체 검사', DEST2: '두 번째 백업 위치 변경', KEY_SET: '승인키 저장', KEY_CLEAR: '승인키 지움',
  CONFIGURE: '동기화 설정', DISABLE: '동기화 끔', REMOVE: '연결 지움', AUTO_INTRO_ON: '자동 소개 켬', AUTO_INTRO_OFF: '자동 소개 끔', INTRODUCE: '지점 소개', WITHDRAW_INTRO: '지점 소개 거둠',
  DISMISS_INTRO: '지점 소개 거절', QUEUE: '요청 보냄', CONFLICT: '충돌', DUPLICATE: '이미 받은 요청', DROP: '요청 정리' };
// 변경 이력 대상 이름 (서버 service.AUDIT_ENTITIES 에 화면에서만 쓰는 이름을 더한 것; 겹치면 bootstrap 값을 우선)
const ENTITY = { request: '접수', payment: '수납', batch: '배정', bundle: '목록 전송', import: '결과 가져오기', event: '충돌 처리', photo: '사진', photo_import: '사진 가져오기',
  day: '마감', device: '휴대폰', crew: '수거팀', user: '사용자', backup: '백업', fee: '수수료표', address: '주소 자료', report: '보고서·내보내기', unload: '하차', volume: '적재 보정',
  dong: '행정동', holiday: '휴무일', settings: '설정', contact: '민원·통화', request_import: '접수 일괄 등록', privacy: '개인정보 파기', access: '접속기록', refund: '환불', revenue: '세입·대사',
  guest_work: '현장 업무 결과', guest_work_list: '현장 업무 QR', guest_list: '방문 목록 QR', field_intake_file: '현장 접수 파일', label_allocation: '배출표 배정', peer: 'PC 간 동기화', peer_action: '동 간 업무 요청' };
// 진단 (운영 관리자): DB·사진 크기, 남은 공간, 표별 건수, 예약 작업 마지막 시각(오래되면 빨강)
const mb = (b) => (b == null ? '—' : b >= 1024 ** 3 ? `${(b / 1024 ** 3).toFixed(2)}GB` : `${(b / 1024 / 1024).toFixed(1)}MB`);
const kst = (iso) => { if (!iso) return ''; const d = new Date(iso); return isNaN(d) ? iso : d.toLocaleString('ko-KR', { timeZone: 'Asia/Seoul', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }); };
// ------------------------------------------------------------ 오늘 현황 (대시보드)
// 지금 시각(한국, HH:MM)과 근무 끝(사용 중 팀의 가장 늦은 끝 시각): 결과 미회수는 근무가 끝난 뒤(또는 지난 날짜)에만 경고한다
const nowHM = () => new Date().toLocaleTimeString('en-GB', { timeZone: 'Asia/Seoul', hour12: false }).slice(0, 5);
const crewEnd = (cid) => ((boot.crews.find((c) => c.id === cid) || {}).shift_end || '17:00');
const workEnd = () => boot.crews.filter((c) => c.active).map((c) => c.shift_end || '17:00').sort().pop() || '17:00';
const afterWork = (date, cid) => date < boot.today || (date === boot.today && nowHM() >= (cid ? crewEnd(cid) : workEnd()));
// 일지·월보·통계는 이 PC의 원본 접수만 센다. 다른 PC와 나눠 쓰는 곳에서만 알린다.
const ownReceiptsNote = () => (boot?.peer_sync ? h('p', { class: 'notice info', role: 'note' }, '이 PC가 받은 접수만 집계합니다. 다른 PC 실적은 일일 마감 화면에서 확인하세요.') : null);
const md = (d) => (d ? `${+d.slice(5, 7)}/${+d.slice(8, 10)}` : '');
// ------------------------------------------------------------ 역할별 기능: 화면이 단추·조회·링크를 보여 줄지 판단하는 한 곳
// 정본은 서버 권한표 docs/routes.md(pc/dgpc/server.py 의 @endpoint)다. 화면은 이 표로 쓸 수 없는 것을 숨기고 서버가 다시 막는다.
// 역할: ADMIN 관리자 · INTAKE 접수 · FIELD 수거팀 · LEAD 팀장 · DONG 지정 동. 경로 권한을 바꾸면 여기도 함께 고친다.
// 화면 모듈은 boot.me.role 을 직접 비교하지 말고 can('기능')·canOpen('화면')을 쓴다.
const CAN = {
  work: 'ADMIN INTAKE',               // POST requests·requests/{id}·requests/bulk (WORK): 접수·수정·일괄 처리
  calendar: 'ADMIN INTAKE LEAD',      // GET calendar (VIEW): 수거 가능일 달력
  dongDetect: 'ADMIN INTAKE LEAD',    // GET dong-detect (VIEW): 주소로 행정동 찾기
  unloadWrite: 'ADMIN INTAKE FIELD',  // POST unloads (CREW): 하차 기록 입력
  feeReview: 'ADMIN INTAKE',          // POST fee-revisions/{id}/approve·reject (WORK): 수수료표 개정 승인·반려
  soloImport: 'ADMIN INTAKE',         // POST import/solo (WORK): 단독 휴대폰 백업 옮기기
};
// 메뉴 화면별 역할(라우터 pc.js 의 메뉴·이동 기준). 각 화면의 주된 경로 권한과 같게 둔다.
// 예: results = POST import/result·import/photos (ADMIN·INTAKE·FIELD) — 팀장은 결과 가져오기 화면으로 보내지 않는다.
const SCREEN_ROLES = {
  home: 'ADMIN INTAKE FIELD LEAD', dongs: 'ADMIN INTAKE LEAD DONG', requests: 'ADMIN INTAKE FIELD LEAD', calculator: 'ADMIN INTAKE FIELD LEAD DONG',
  labels: 'ADMIN INTAKE LEAD', dispatch: 'ADMIN INTAKE', send: 'ADMIN INTAKE', results: 'ADMIN INTAKE FIELD', close: 'ADMIN INTAKE FIELD LEAD',
  revenue: 'ADMIN INTAKE LEAD', refunds: 'ADMIN INTAKE LEAD', qrtest: 'ADMIN INTAKE FIELD', stats: 'ADMIN INTAKE LEAD', reports: 'ADMIN INTAKE LEAD',
  pilot: 'ADMIN INTAKE LEAD', fees: 'ADMIN INTAKE FIELD LEAD', settings: 'ADMIN', users: 'ADMIN LEAD', access: 'ADMIN LEAD',
};
const roleIn = (roles, role) => roles.split(' ').includes(role);
function can(action, role = boot?.me?.role) {
  if (!(action in CAN)) throw new Error(`알 수 없는 화면 기능: ${action}`);
  return !!role && roleIn(CAN[action], role);
}
// 화면 주소('results', '#/results?focus=…' 모두 됨)를 이 역할이 열 수 있는지
function canOpen(route, role = boot?.me?.role) {
  const key = String(route).replace(/^#?\/?/, '').split(/[\/?]/)[0];
  return !!role && key in SCREEN_ROLES && roleIn(SCREEN_ROLES[key], role);
}
const canWork = () => can('work');  // 접수·수정·일괄 처리
const dongOpts = (cur, { all = false, none = '(동 미지정)' } = {}) => [h('option', { value: '' }, all ? '전체' : none),
  ...(all ? [h('option', { value: '-', selected: cur === '-' }, '(동 미지정)')] : []),
  ...boot.dongs.filter((d) => d.active || d.name === cur).map((d) => h('option', { value: d.name, selected: d.name === cur }, d.name + (d.active ? '' : ' (사용 안 함)')))];
const IDLE_RESET_MS = 15 * 60 * 1000;  // 15분 넘게 그 화면을 떠나 있었으면 다시 잰다(다른 일 한 시간을 빼려고)
const isPlaceholderContact = () => { const c = (boot.settings.contact_info || '').trim(); return !c || c.includes('설정에서'); };
const THEME = { auto: '자동(시스템)', light: '밝게', dark: '어둡게' };
const FONT = { 14: '작게', 15: '보통', 16: '크게', 17: '아주 크게' };
function applyPrefs(p) {
  if (typeof globalThis.dgPcApplyAppearance === 'function') {
    globalThis.dgPcApplyAppearance(p); return;
  }
  // 옛 진입점이나 단독 화면 모듈에서도 계정 외형 적용은 유지한다.
  const root = document.documentElement;
  const t = (p && p.theme) || 'auto';
  if (t === 'auto') root.removeAttribute('data-theme'); else root.setAttribute('data-theme', t);
  root.style.setProperty('--fs', `${(p && p.font) || 15}px`);
}
const prefsWrites = new WeakMap();
async function savePrefs(patch) {
  const owner = prefsSession, body = { ...patch };
  if (!prefsIdentity) throw new Error('로그인이 필요합니다.');
  // 같은 계정의 테마·글자 크기 변경을 순서대로 보내 전체 설정 응답이 서로 덮지 않게 한다.
  const write = (prefsWrites.get(owner) || Promise.resolve()).catch(() => {}).then(async () => {
    const p = await api('prefs', { method: 'POST', body, _prefsOwner: owner });
    checkPrefsOwner(owner);
    confirmedPrefs = { ...p }; prefsRevision++;
    if (boot?.me) boot.me.prefs = p;
    applyPrefs(p);
    return p;
  });
  prefsWrites.set(owner, write);
  return write;
}
function prefsControls() {
  const p = boot.me.prefs || { theme: 'auto', font: 14 };
  const th = h('select', { class: 'tb-sel', 'aria-label': '화면 테마', title: '화면 테마' }, ...Object.entries(THEME).map(([k, t]) => h('option', { value: k, selected: k === p.theme }, t)));
  const fs = h('select', { class: 'tb-sel', 'aria-label': '글자 크기', title: '글자 크기' }, ...Object.entries(FONT).map(([k, t]) => h('option', { value: k, selected: +k === +p.font }, `글자 ${t}`)));
  th.addEventListener('change', wrap(async () => { await savePrefs({ theme: th.value }); toast(`테마: ${THEME[th.value]}`); }));
  fs.addEventListener('change', wrap(async () => { await savePrefs({ font: +fs.value }); toast(`글자 크기: ${FONT[fs.value]}`); }));
  return h('span', { class: 'tb-prefs' }, th, fs);
}

// ------------------------------------------------------------ 화면 모듈과 라우터 잇기
// 라우터(render)는 pc.js 에 있다. 화면 모듈은 core 의 render()/go() 만 부르고, pc.js 가 시작할 때 진짜 render 를 등록한다.
let renderFn = () => {};
const setRender = (fn) => { renderFn = fn; };
const render = (...a) => renderFn(...a);
// boot(설정·팀·기기·나)는 여기 한 곳에 둔다. 다른 모듈은 읽기만 하고, 바꿀 때는 setBoot().
// setBoot(null) = 같은 로그인의 일반 재조회(설정 저장 뒤 등). setBoot(null, { sessionChanged: true }) = 인증 경계
// (로그아웃·재인증 취소·로그인 직전). 라우터는 인증 경계일 때만 주민 양식·동별 초안을 비운다(takeAuthReset).
let authReset = false;
const takeAuthReset = () => { const v = authReset; authReset = false; return v; };
const setBoot = (b, { sessionChanged = false } = {}) => {
  if (sessionChanged || (b?.me && boot?.me && b.me.username !== boot.me.username)) document.querySelector('.toasts')?.replaceChildren();
  if (!b && sessionChanged) authReset = true;
  else if (b) authReset = false;
  const identity = b?.me ? `${b.me.username}|${b.me.role}` : '';
  if (sessionChanged || (identity && identity !== prefsIdentity)) resetPrefsSession(identity);
  const read = b?.me && bootstrapPrefsReads.get(b);
  // 조회를 시작한 뒤 저장한 외형을, 늦게 도착한 이전 bootstrap이 되돌리지 않게 한다.
  if (read?.session === prefsSession && read.revision < prefsRevision && confirmedPrefs) {
    b = { ...b, me: { ...b.me, prefs: { ...confirmedPrefs } } };
  }
  boot = b;
};
// 같은 계정으로 재로그인해도 이전 인증에서 시작한 작업과 구분하는 불투명한 소유자.
const sessionOwner = () => prefsSession;
// 열린 지도(MapLibre)를 모두 닫는다(화면을 바꿀 때)
const clearMaps = () => { liveMaps.forEach((m) => { try { m.remove(); } catch {} }); liveMaps = []; };
const stopSessionTimer = () => clearTimeout(sessTimer);

export {
  $app, ACCESS, ACTION, COLLECTED_CANCEL_BLOCKED, COLLECTED_CANCEL_WARNING, CONTACT, ENTITY, FEES, FONT, IDLE_RESET_MS,
  NAV_APP, NOTICE, NO_PHOTO, PAY, REASON, RECON, REFUND_CAUSE, REFUND_ST,
  REQ_IDS, SMS_T, STATUS, STICKER, THEME, afterWork, api, apiRaw,
  CAN, SCREEN_ROLES, applyPrefs, boot, btn, can, canOpen, canWork, chip, clearMaps, confirmDlg, copyNotice,
  cell, collectedRequest, crewEnd, dlgSeq, dlgStack, dongOpts, download, feeMemo, fmtPhone, go,
  grid, gridbar, h, isPlaceholderContact, isStale, jobsPanel, kst, liveMaps,
  mb, md, modal, nowHM, ownReceiptsNote, pagehead, pendingActions, post, postOnce,
  prefsControls, promptDlg, reasonDlg, reasonFields, reauth, relogin, render, reqDone,
  reqId, routeEpoch, runJob, savePrefs, searchbox, sessTimer, sessionOwner, setBoot, setRender, sortable, statusChip,
  stopSessionTimer, takeAuthReset, toast, touchSession, uuid, workEnd, wrap,
};
