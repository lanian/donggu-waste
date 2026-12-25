// PC 화면: 기관망 PC 간 직접 동기화 — 설정 탭 [PC 간 동기화](관리자)와 '다른 PC 접수' 조회 화면(조회 전용).
// 브라우저는 이 PC 서버(/api/peer/*)만 부른다. 다른 PC와의 통신은 PC 서버끼리 하고, 외부 서버는 거치지 않는다.
// 연결카드에는 인증서(공개 정보)·기관망 주소·표시 이름만 있다. 개인정보와 개인키는 화면에 오지 않는다.
import { won } from '/web/fees.js';
import { PAY, REFUND_ST, api, boot, btn, canOpen, cell, chip, fmtPhone, go, grid, h, kst, modal, pagehead, routeEpoch, sessionOwner, statusChip, toast, wrap } from '../core.js';
import { actionInbox, inPeerDong, requestCard } from './peer_actions.js';
import { HQ_SHARE_NOTE, peerPairing } from './peer_pairing.js';

const DEFAULT_PORT = 8876;
const HQ = '*';                    // 본청(전체 동). 기본값으로 고르지 않고 사용자가 직접 고른다.
const CARD_MAX_CHARS = 64 * 1024;  // 인증서 한 장과 주소뿐이라 이보다 크면 연결카드가 아니다
const LIST_MAX_ROWS = 200;
// 서버 권한(GET peer/records·peer/record)과 같은 역할. 수거팀(FIELD)은 보지 않는다. 지정 동(DONG)은 서버가 배정된 동만 준다.
const PEER_READ = new Set(['ADMIN', 'INTAKE', 'LEAD', 'DONG']);
const canReadPeer = (role = boot?.me?.role) => PEER_READ.has(role);

// ------------------------------------------------------------ 순수 검사 (서버 pc/dgpc/peer_transport.py 와 같은 범위, 서버가 다시 검사한다)
// 기관망 사설 IPv4(10/8, 172.16/12, 192.168/16)와 한 PC 안 시험용 루프백(127/8)만 받는다. 0.0.0.0·공인 주소·이름은 받지 않는다.
function isPrivateIPv4(value) {
  const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(String(value ?? '').trim());
  if (!m) return false;
  const p = m.slice(1).map(Number);
  if (p.some((n, i) => n > 255 || String(n) !== m[i + 1])) return false;  // 010 같은 앞자리 0은 다른 주소로 읽힐 수 있어 막는다
  return p[0] === 10 || p[0] === 127 || (p[0] === 172 && p[1] >= 16 && p[1] <= 31) || (p[0] === 192 && p[1] === 168);
}
function parsePort(value) {
  const n = typeof value === 'number' ? value : /^\d{1,5}$/.test(String(value ?? '').trim()) ? Number(String(value).trim()) : NaN;
  return Number.isInteger(n) && n >= 1 && n <= 65535 ? n : null;
}
function parsePeerAddress(value) {
  const parts = value.trim().split(':');
  const host = parts[0].trim(), port = parts.length === 1 ? DEFAULT_PORT : parsePort(parts[1]);
  return parts.length <= 2 && isPrivateIPv4(host) && port != null ? { host, port } : null;
}
// 붙여 넣은 글에서 연결카드를 읽는다. 검사만 하고 원문 값(번호 발급 정보 issuer 포함)은 바꾸지 않고 그대로 돌려준다.
function parseCard(text) {
  const raw = String(text ?? '').trim();
  if (!raw) throw new Error('상대 PC의 연결카드를 붙여 넣거나 파일을 고르세요.');
  if (raw.length > CARD_MAX_CHARS) throw new Error('연결카드가 너무 큽니다. 상대 PC에서 내보낸 연결카드인지 확인하세요.');
  let data;
  try { data = JSON.parse(raw); } catch { throw new Error('연결카드 형식(JSON)이 아닙니다. 상대 PC에서 복사한 글 전체를 붙여 넣으세요.'); }
  if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('연결카드 형식이 아닙니다.');
  const str = (v) => typeof v === 'string' && !!v.trim();
  if (!str(data.node_id) || data.node_id.length > 200) throw new Error('연결카드에 PC 식별값이 없습니다.');
  if (!str(data.cert_pem) || !data.cert_pem.includes('-----BEGIN CERTIFICATE-----')) throw new Error('연결카드에 인증서가 없습니다.');
  if (!isPrivateIPv4(data.host)) throw new Error('연결카드의 주소가 기관망 사설 IPv4가 아닙니다.');
  if (typeof data.port !== 'number' || parsePort(data.port) == null) throw new Error('연결카드의 포트가 올바르지 않습니다.');
  if (!str(data.issuer)) throw new Error('연결카드에 번호 발급 정보가 없습니다. 상대 PC에서 연결카드를 다시 내보내세요.');
  if (data.label != null && typeof data.label !== 'string') throw new Error('연결카드의 표시 이름이 올바르지 않습니다.');
  return data;
}
const scopeName = (scope) => (scope === HQ ? '전체 동 (본청)' : scope || '미지정');
const shortId = (id) => (String(id).length > 16 ? `${String(id).slice(0, 16)}…` : String(id));
// 식별값(인증서 지문 64자)은 전화로 대조하기 쉽게 8자씩 띄어 보여 준다.
const idText = (id) => h('span', { class: 'mono', 'data-node-id': id }, String(id).replace(/(.{8})(?=.)/g, '$1 '));
const LABEL_MAX = 50;
// 상대 상태: 서버 값(pc/dgpc/peer_sync.py 의 state)을 화면 글로. 대기 사유는 서버가 준 message 를 함께 보여 준다.
const PEER_STATE = { WAITING: ['대기', 'warn'], OK: ['정상', 'ok'], SYNCING: ['동기화 중', 'info'], REVOKED: ['상대가 해제', 'bad'], UPDATE_REQUIRED: ['업데이트 필요', 'warn'] };
const peerStateChip = (state) => { const [t, cls] = PEER_STATE[state] || [state || '상태 모름', 'neutral']; return chip(t, cls); };

// 확인 대화 상자: ack 가 있으면 확인란을 직접 선택해야 진행한다(본청 전체 같은 넓은 권한은 눌러서 넘기지 못하게).
function confirmChange({ title, body, ack, ok, danger = false, wide = false, onOk, owner }) {
  const box = ack ? h('input', { type: 'checkbox' }) : null;
  return modal({ title, ok, danger, wide, owner, body: [...body, ack ? h('label', { class: 'row' }, box, ack) : null],
    onOk: async () => {
      if (box && !box.checked) { box.focus(); throw new Error('확인란을 선택해야 진행할 수 있습니다.'); }
      return onOk();
    } });
}
// 지우면 이 PC에서 더 볼 수 없는 접수가 있으면 서버가 409와 목록(lost)으로 막는다. 목록을 보고 확인란을 선택해야
// 그 건수를 함께 보내 다시 요청한다(그 사이 건수가 달라지면 새 목록을 다시 보여 준다).
const orLost = async (send) => { try { return await send(); } catch (e) { if (e.data?.lost) return { lost: e.data.lost }; throw e; } };
async function confirmLost(result, send, { title, ok, owner }) {
  while (result?.lost) {
    const { count, items, waiting } = result.lost;
    result = await confirmChange({ title, ok, danger: true, wide: true, owner, body: [
      h('p', { class: 'notice bad' }, h('strong', {}, `지우면 이 PC에서 더 볼 수 없는 접수 ${count}건`),
        ' — 원본 PC가 고장 났거나 백업에서 되살린 PC로 바뀌었으면 이 사본이 마지막입니다. 원본 PC에 다시 적기 전에는 진행하지 마세요. ',
        h('a', { href: '#/peer' }, '다른 PC 접수'), '에서 내용을 볼 수 있습니다.'),
      waiting.length ? h('p', {}, `지금 연결되지 않는 PC · ${waiting.join(', ')}`) : null,
      grid(['접수번호', '원본 PC', '예정일', '상태', '납부', '남는 자료'], items.map((x) => [x.receipt_no, x.source, x.planned_date || '예정일 없음', statusChip(x.status),
        won(x.paid_total), x.only ? '없음' : '더 오래된 내용'])),
      count > items.length ? h('p', { class: 'small muted' }, `최근 예정일 ${items.length}건만 보입니다. 나머지 ${count - items.length}건은 [다른 PC 접수]에서 확인하세요.`) : null],
    ack: `위 접수 ${count}건이 원본 PC에 있는 것을 확인했습니다.`, onOk: () => orLost(() => send({ confirm_lost: count })) });
  }
  return result;
}
// 내용 바꾸기: replaceChildren 은 null 을 'null' 글자로 넣으므로 h() 처럼 빈 값은 건너뛴다.
const fill = (el, ...kids) => el.replaceChildren(...kids.flat().filter((k) => k != null && k !== false));
const kv = (pairs) => h('dl', { class: 'kv' }, ...pairs.filter(Boolean).flatMap(([k, v]) => [h('dt', {}, k), h('dd', {}, v)]));
const scopeOptions = (cur, none, hqText) => {
  const names = boot.dongs.filter((d) => d.active !== false || d.name === cur).map((d) => d.name);
  if (cur && cur !== HQ && !names.includes(cur)) names.push(cur);  // 목록에서 빠진 동이어도 저장된 값은 보이게
  return [h('option', { value: '' }, none), ...names.map((n) => h('option', { value: n, selected: n === cur }, n)), h('option', { value: HQ, selected: cur === HQ }, hqText)];
};

// 서버 상태 응답을 화면이 쓰는 모양으로 맞춘다(빠진 칸은 기본값).
const isStatus = (x) => !!x && typeof x === 'object' && 'enabled' in x && Array.isArray(x.peers);
const normStatus = (x) => ({ enabled: !!x.enabled, label: x.label || '', scope: x.scope || '', host: x.host || '', port: x.port || DEFAULT_PORT,
  card: x.card || null, peers: Array.isArray(x.peers) ? x.peers : [], listener_error: x.listener_error || '',
  introductions: x.introductions || [], pairs: x.introduction_pairs || [], excludedPairs: x.introduction_exclusions || [],
  autoIntro: x.auto_introductions === true, autoLimit: x.auto_introduction_limit || 0 });

// ------------------------------------------------------------ 설정 탭: PC 간 동기화 (관리자)
function peerSyncCard() {
  const owner = sessionOwner(), epoch = routeEpoch;
  let status = null, loadSeq = 0, touched = false, preview = null;
  const inflight = new Set();  // 동기화·해제 요청 중인 상대: 표를 다시 그려도 단추를 끈 채로 둔다
  const root = h('div', { 'data-peer-sync': '1' });
  // 탭·화면을 옮겼거나 로그인이 바뀐 뒤에 도착한 응답은 화면·알림에 쓰지 않는다.
  const alive = () => root.isConnected && epoch === routeEpoch && owner === sessionOwner();
  const call = (path, body) => api('peer/' + path, body === undefined ? { _prefsOwner: owner, timeoutMs: 15000 } : { method: 'POST', body, _prefsOwner: owner });
  const guard = (fn, msgEl) => wrap(async (...a) => { try { await fn(...a); } catch (e) { if (alive()) throw e; } }, msgEl);
  // 저장·승인·해제 응답이 상태가 아니면(이전 서버 등) 상태를 다시 읽어 화면을 맞춘다.
  const taken = async (result) => normStatus(isStatus(result) ? result : await call('status'));

  // 이 PC 설정 양식: 한 번만 만들고, 저장하지 않은 입력은 상태를 다시 읽어도 덮지 않는다.
  const msg = h('p', { class: 'msg', role: 'alert' });
  const label = h('input', { id: 'peer-label', maxlength: LABEL_MAX, class: 'w-l', autocomplete: 'off', placeholder: '예: 가상1동 주민센터 PC' });
  const scope = h('select', { id: 'peer-scope', 'aria-describedby': 'peer-scope-hint' });
  const host = h('input', { id: 'peer-host', class: 'w-m', inputmode: 'decimal', autocomplete: 'off', spellcheck: 'false', placeholder: '예: 10.20.30.40', 'aria-describedby': 'peer-host-hint' });
  const port = h('input', { id: 'peer-port', type: 'number', min: 1, max: 65535, step: 1, class: 'w-s', value: DEFAULT_PORT });
  const enabled = h('input', { id: 'peer-enabled', type: 'checkbox' });
  const saveBtn = btn('저장', null, 'primary', { disabled: true });
  const stateLine = h('p', { role: 'status' }, '현재 설정을 불러오는 중…');
  const alertBox = h('div');
  const cardBox = h('div'), peersBox = h('div');
  const pairing = peerPairing({ alive, request: (body) => call('pair', body), parseAddress: parsePeerAddress,
    scopeOptions, onDone: () => load() });
  const network = h('select', { id: 'peer-network' });
  const networkRow = h('div', { class: 'ft-row', hidden: true }, h('label', { class: 'ft-l', for: network.id }, '사용할 기관망'),
    h('div', { class: 'ft-v' }, network));
  const connectionPreview = h('p', { class: 'small muted', role: 'status' });
  const retryAddresses = btn('주소 다시 찾기', () => findAddresses(), 'small');
  const details = h('details', {}, h('summary', {}, '연결 정보 변경'),
    h('div', { class: 'ft-row' }, h('label', { class: 'ft-l', for: label.id }, '이 PC의 표시 이름'), h('div', { class: 'ft-v' }, label)),
    h('div', { class: 'ft-row' }, h('label', { class: 'ft-l', for: host.id }, '기관망 주소 (IPv4)'), h('div', { class: 'ft-v' }, host, ' ', retryAddresses,
      h('span', { class: 'muted small', id: 'peer-host-hint' }, '다른 지점이 이 PC로 접속할 때 쓰는 주소입니다.'))),
    h('div', { class: 'ft-row' }, h('label', { class: 'ft-l', for: port.id }, '포트'), h('div', { class: 'ft-v' }, port)));
  let choices = [], lookup = 'idle', nameEdited = false, hostEdited = false;
  function showConnection() {
    const address = host.value.trim(), found = choices.find((c) => c.host === address);
    network.value = found ? found.host : '';
    networkRow.hidden = !choices.length || (choices.length === 1 && !!found);
    const endpoint = address ? [found?.interface, address].filter(Boolean).join(' ') :
      lookup === 'loading' ? '기관망 주소 확인 중…' : choices.length > 1 ? '사용할 기관망을 선택하세요.' :
      lookup === 'done' ? '기관망 주소를 직접 입력하거나 다시 찾아 주세요.' : '';
    connectionPreview.textContent = [label.value.trim(), endpoint, port.value && '포트 ' + port.value].filter(Boolean).join(' · ');
  }
  function fillSuggestedHost() {
    if (!status?.host && !hostEdited) host.value = choices.length === 1 ? choices[0].host : '';
    showConnection();
  }
  async function findAddresses() {
    if (!alive() || !status || lookup === 'loading') return;
    lookup = 'loading'; retryAddresses.disabled = true; showConnection();
    try {
      const result = await call('local-addresses');
      if (!alive()) return;
      choices = Array.isArray(result.addresses) ? result.addresses : [];
    } catch {
      if (!alive()) return;
      choices = [];
    }
    lookup = 'done'; retryAddresses.disabled = false;
    fill(network, h('option', { value: '' }, '기관망 선택'),
      choices.map((c) => h('option', { value: c.host }, [c.interface, c.host].filter(Boolean).join(' · '))));
    fillSuggestedHost();
    if (!choices.length && !host.value) details.open = true;
  }
  network.addEventListener('change', () => { host.value = network.value; hostEdited = true; showConnection(); });
  host.addEventListener('input', () => { hostEdited = true; showConnection(); });
  label.addEventListener('input', () => { nameEdited = !!label.value.trim(); showConnection(); });
  port.addEventListener('input', showConnection);
  scope.addEventListener('change', () => {
    if (!nameEdited) label.value = scope.value ? (scope.value === HQ ? '본청' : scope.value.slice(0, LABEL_MAX - 3)) + ' PC' : '';
    showConnection();
  });
  const fillForm = () => {
    label.value = status.label || ''; host.value = status.host || ''; port.value = status.port || DEFAULT_PORT; enabled.checked = !!status.enabled;
    scope.replaceChildren(...scopeOptions(status.scope || '', '(담당 범위 선택)', '전체 동 (본청)'));
    nameEdited = !!status.label; hostEdited = false;
    fillSuggestedHost();
    touched = false;
  };
  const invalid = (el, text) => {
    if (details.contains(el)) details.open = true;
    el.setAttribute('aria-invalid', 'true'); el.focus(); return new Error(text);
  };
  const readForm = () => {
    [label, scope, network, host, port].forEach((el) => el.removeAttribute('aria-invalid'));
    const next = { enabled: enabled.checked, label: label.value.trim(), scope: scope.value, host: host.value.trim(), port: parsePort(port.value) };
    if (!next.enabled) return next;  // 중지는 사용 여부만 보낸 것과 같다(서버가 나머지 값을 바꾸지 않음)
    if (!next.scope) throw invalid(scope, '담당 범위를 직접 고르세요.');
    if (!next.label) throw invalid(label, '이 PC의 표시 이름을 입력하세요.');
    if (!next.host && !networkRow.hidden) throw invalid(network, '사용할 기관망을 선택하세요.');
    if (!next.host && lookup === 'loading') throw new Error('기관망 주소를 확인하고 있습니다. 확인 후 저장하세요.');
    if (!isPrivateIPv4(next.host)) throw invalid(host, '기관망 사설 IPv4 숫자 주소를 입력하세요 (10.x.x.x, 172.16~31.x.x, 192.168.x.x).');
    if (next.port == null) throw invalid(port, '포트는 1~65535 사이의 숫자로 입력하세요.');
    return next;
  };
  const save = guard(async () => {
    if (!status) throw new Error('현재 설정을 불러온 뒤 저장하세요.');
    const next = readForm(), was = status, notes = [];
    if (!was.enabled && !next.enabled) { enabled.focus(); throw new Error('[PC 간 동기화 사용]을 선택해야 설정이 저장됩니다.'); }
    const toHq = next.enabled && next.scope === HQ && was.scope !== HQ;
    if (!next.enabled) notes.push('모든 상대 PC와의 동기화를 멈추고, 이 PC에 받아 둔 다른 PC 접수 사본과 업무 요청을 지웁니다. 승인한 상대 목록은 남습니다.');
    else {
      if (!was.enabled) notes.push(`이 PC가 기관망 주소 ${next.host}:${next.port}에서 승인한 PC의 연결을 받기 시작합니다.`);
      if (was.scope && was.scope !== next.scope) notes.push(`이 PC의 담당 범위를 ${scopeName(was.scope)}에서 ${scopeName(next.scope)}(으)로 바꿉니다. 받아 둔 다른 PC 접수 사본을 지우고 새 범위로 다시 받습니다.`);
      if (toHq) notes.push('본청의 수신 범위는 전체 동입니다. 연결한 상대 PC가 공유를 승인한 동의 접수를 받습니다.');
      if (was.card && was.peers.length && (was.card.host !== next.host || was.card.port !== next.port)) notes.push('주소나 포트를 바꾸면 각 상대 PC에서 이 PC의 새 연결 주소를 승인해야 합니다.');
    }
    const send = (extra = {}) => call('config', { ...next, ...extra });
    const asked = notes.length
      ? await confirmChange({ title: 'PC 간 동기화 설정 변경', ok: '변경 저장', owner, body: notes.map((t) => h('p', {}, t)), onOk: () => orLost(send),
        ack: toHq ? '이 PC를 본청(전체 동 담당)으로 지정하는 것을 확인했습니다.' : null })
      : await send();
    const result = await confirmLost(asked, send, { title: next.enabled ? '담당 범위 변경' : 'PC 간 동기화 중지', ok: next.enabled ? '사본을 지우고 변경' : '사본을 지우고 중지', owner });
    if (!result || !alive()) return;
    const next0 = await taken(result);
    if (!alive()) return;
    status = next0; fillForm(); draw(); toast('PC 간 동기화 설정을 저장했습니다');
  }, msg);
  saveBtn.addEventListener('click', save);
  const form = h('div', { class: 'ftable', oninput: () => { touched = true; }, onchange: () => { touched = true; } },
    h('div', { class: 'ft-row' }, h('label', { class: 'ft-l', for: scope.id }, '담당 범위'), h('div', { class: 'ft-v' }, scope,
      h('span', { class: 'muted small', id: 'peer-scope-hint' }, '이 PC가 받을 접수의 행정동입니다. 상대 PC에서도 이 동의 공유를 승인해야 받을 수 있습니다. 본청은 [전체 동 (본청)]을 직접 고릅니다.'))),
    networkRow, connectionPreview, details,
    h('div', { class: 'ft-row' }, h('span', { class: 'ft-l' }, '사용'), h('div', { class: 'ft-v' }, h('label', { for: enabled.id }, enabled, ' PC 간 동기화 사용'),
      h('span', { class: 'muted small' }, '끄고 저장하면 동기화를 멈추고 받아 둔 다른 PC 접수 사본을 지웁니다.'))));

  // 이 PC 연결카드: 복사·파일 내보내기
  const cardText = () => JSON.stringify(status.card, null, 2);
  const copyCard = guard(async () => {
    const text = cardText();
    try { await navigator.clipboard.writeText(text); if (alive()) toast('연결카드를 복사했습니다. 상대 PC 관리자에게 전달하세요.'); return; } catch { /* 아래 글 상자 */ }
    if (!alive()) return;
    const ta = h('textarea', { rows: 10, class: 'fill mono', readonly: true, 'aria-label': '이 PC 연결카드' }, text);
    setTimeout(() => ta.select(), 40);
    await modal({ title: '이 PC 연결카드', ok: '닫기', cancel: null, wide: true, body: [h('p', { class: 'muted small' }, '복사가 막혀 있어 글을 보여 줍니다. Ctrl+C로 복사하세요.'), ta] });
  });
  const exportCard = () => {
    const url = URL.createObjectURL(new Blob([cardText()], { type: 'application/json' }));
    const name = (status.card.label || 'PC').replace(/[\\/:*?"<>|\s]+/g, '_').slice(0, 40);
    const a = h('a', { href: url, download: `PC연결카드-${name}.json` });
    document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 5000);
    toast('연결카드 파일을 내보냈습니다');
  };

  // 상대 PC 승인: 카드 붙여넣기·파일 → 미리보기 → 공유 범위 고르기 → 확인 뒤 승인
  const addMsg = h('p', { class: 'msg', role: 'alert' });
  const paste = h('textarea', { id: 'peer-card-text', rows: 5, class: 'fill mono', spellcheck: 'false', 'aria-describedby': 'peer-card-preview', placeholder: '상대 PC에서 복사한 연결카드(JSON)를 붙여 넣으세요' });
  const file = h('input', { type: 'file', accept: '.json,application/json', 'aria-label': '상대 PC 연결카드 파일' });
  const peerLabel = h('input', { id: 'peer-new-label', maxlength: LABEL_MAX, class: 'w-l', autocomplete: 'off' });
  const share = h('select', { id: 'peer-new-scope', 'aria-describedby': 'peer-share-hint' });
  const previewBox = h('p', { id: 'peer-card-preview', class: 'muted small', role: 'status' }, '연결카드를 넣으면 상대 PC 정보를 보여 줍니다.');
  const manualCardRow = h('div', { class: 'ft-row' }, h('label', { class: 'ft-l', for: paste.id }, '상대 연결카드'),
    h('div', { class: 'ft-v' }, paste, file));
  const reviewingHint = h('div', { class: 'notice', hidden: true });
  let reviewing = null, manualDraft = null;
  const readPreview = () => {
    addMsg.textContent = '';
    if (!paste.value.trim()) { preview = null; paste.removeAttribute('aria-invalid'); previewBox.textContent = '연결카드를 넣으면 상대 PC 정보를 보여 줍니다.'; return; }
    try {
      const card = parseCard(paste.value);
      if (status?.card && card.node_id === status.card.node_id) throw new Error('이 PC의 연결카드입니다. 상대 PC의 연결카드를 넣으세요.');
      const known = status?.peers.find((p) => p.node_id === card.node_id);
      if (!preview || preview.node_id !== card.node_id) peerLabel.value = (known?.label || card.label || '').trim().slice(0, LABEL_MAX);
      preview = card;
      fill(previewBox, `${card.label || '(이름 없음)'} · ${card.host}:${card.port} · 식별값 `, idText(card.node_id),
        known ? ` · 이미 연결된 PC입니다 (현재 공유 범위: ${scopeName(known.scope)})` : '');
    } catch (e) { preview = null; previewBox.textContent = e.message; }
    paste.toggleAttribute('aria-invalid', !preview);
  };
  paste.addEventListener('input', readPreview);
  file.addEventListener('change', guard(async () => {
    const f = file.files[0]; if (!f) return;
    if (f.size > CARD_MAX_CHARS) { file.value = ''; throw new Error('연결카드 파일이 너무 큽니다. 상대 PC에서 내보낸 파일인지 확인하세요.'); }
    const text = await f.text();
    if (!alive()) return;
    paste.value = text; readPreview();
  }, addMsg));
  const resetAdd = () => { paste.value = ''; file.value = ''; peerLabel.value = ''; share.replaceChildren(...scopeOptions('', '(공유 범위 선택)', '전체 동')); preview = null; readPreview(); };
  const peerName = (id) => status.peers.find((p) => p.node_id === id)?.label || shortId(id);
  function finishReview() {
    const saved = manualDraft;
    reviewing = manualDraft = null;
    manualCardRow.hidden = false; reviewingHint.hidden = true;
    if (!saved) { resetAdd(); return; }
    paste.value = saved.text; readPreview(); peerLabel.value = saved.label; share.value = saved.scope;
  }
  function reviewIntro(intro) {
    if (!reviewing) manualDraft = { text: paste.value, label: peerLabel.value, scope: share.value };
    reviewing = intro;
    paste.value = JSON.stringify(intro.card); readPreview();
    peerLabel.value = intro.card.label; share.value = '';
    manualCardRow.hidden = true; reviewingHint.hidden = false;
    fill(reviewingHint, peerName(intro.via) + '에서 ' + intro.card.label + '의 연결을 소개했습니다. ',
      btn('검토 닫기', () => { finishReview(); refreshBtn.focus(); }, 'small'));
    share.focus();
  }
  const approve = guard(async () => {
    if (!status) throw new Error('현재 설정을 불러온 뒤 승인하세요.');
    if (!status.enabled) throw new Error('먼저 위에서 이 PC의 동기화를 사용으로 저장하세요.');
    readPreview();
    if (!preview) { paste.focus(); throw new Error(paste.value.trim() ? '연결카드를 확인하세요.' : '상대 PC의 연결카드를 붙여 넣거나 파일을 고르세요.'); }
    const card = preview, name = peerLabel.value.trim(), range = share.value;
    const via = reviewing?.via;
    if (!name) { peerLabel.focus(); throw new Error('상대 PC의 표시 이름을 입력하세요.'); }
    if (!range) { share.focus(); throw new Error('이 상대와 공유할 범위를 직접 고르세요.'); }
    const known = status.peers.find((p) => p.node_id === card.node_id);
    const send = (extra = {}) => call('approve', { card, scope: range, label: name, ...(via ? { via } : {}), ...extra });
    const asked = await confirmChange({ title: known ? '상대 PC 공유 범위 변경' : '상대 PC 승인', ok: known ? '변경 승인' : '승인하고 연결', owner,
      body: [kv([['상대 PC', name], via && ['소개한 지점', peerName(via)], ['기관망 주소', `${card.host}:${card.port}`], ['식별값', idText(card.node_id)],
        ['공유 범위', known && known.scope !== range ? `${scopeName(known.scope)} → ${scopeName(range)}` : scopeName(range)]]),
        h('p', {}, '상대 담당자와 전화 등으로 식별값이 같은지 확인한 뒤 승인하세요. 상대는 자기 담당 범위와 여기서 승인한 범위가 겹치는 동의 접수(이름·연락처·주소 포함)를 받습니다. 반대 방향은 상대 PC에서 따로 승인합니다.'),
        known && known.scope !== range ? h('p', {}, '공유 범위를 바꾸면 이 상대에게서 받아 둔 접수 사본을 지우고 다시 동기화합니다. 이 PC가 다시 받을 동은 이 PC의 담당 범위와 상대가 승인한 범위로 정합니다.') : null],
      ack: range === HQ && known?.scope !== HQ ? '이 PC에서 전체 동 공유를 허용합니다. 상대 PC는 담당 범위에 속하는 접수만 받습니다.' : null,
      onOk: () => orLost(send) });
    const result = await confirmLost(asked, send, { title: '상대 PC 공유 범위 변경', ok: '사본을 지우고 변경', owner });
    if (!result || !alive()) return;
    const next = await taken(result);
    if (!alive()) return;
    status = next; finishReview(); draw(); toast(known ? `${name}의 공유 범위를 바꿨습니다` : `${name}을(를) 승인했습니다`);
  }, addMsg);

  const rowOf = (id) => [...peersBox.querySelectorAll('tr[data-peer-id]')].find((tr) => tr.dataset.peerId === id);
  const act = async (id, kind, fn) => {
    if (inflight.has(id)) return;
    inflight.add(id);
    rowOf(id)?.querySelectorAll('button').forEach((b) => { b.disabled = true; });
    try { await fn(); } finally {
      inflight.delete(id);
      if (alive()) {
        // 표를 다시 그리면 누른 단추가 사라지므로, 사용자가 다른 곳으로 옮기지 않았으면 같은 자리로 초점을 돌려준다.
        const lost = !document.activeElement || document.activeElement === document.body || !document.activeElement.isConnected || peersBox.contains(document.activeElement);
        drawPeers();
        if (lost) (rowOf(id)?.querySelector(`[data-act="${kind}"]:not(:disabled)`) || refreshBtn).focus({ preventScroll: true });
      }
    }
  };
  const syncNow = (p) => guard(() => act(p.node_id, 'sync', async () => {
    const next = await taken(await call('sync', { node_id: p.node_id }));
    if (!alive()) return;
    status = next; draw(); toast(`${p.label} 동기화를 요청했습니다`);
  }));
  const remove = (p) => guard(() => act(p.node_id, 'remove', async () => {
    const send = async (extra = {}) => (await call('remove', { node_id: p.node_id, ...extra })) || true;
    const asked = await confirmChange({ title: '연결 해제', ok: '연결 해제', danger: true, owner,
      body: [h('p', {}, `${p.label} (${p.host}:${p.port})과(와) 접수를 더 이상 주고받지 않고, 이 PC에 받아 둔 ${p.label}의 접수 사본과 업무 요청을 지웁니다.`),
        h('p', { class: 'muted small' }, '상대 PC에도 연결 해제를 알려 주세요. 다시 연결할 때에는 양쪽에서 공유 범위를 승인합니다.')],
      onOk: () => orLost(send) });
    const result = await confirmLost(asked, send, { title: `${p.label} 연결 해제`, ok: '사본을 지우고 연결 해제', owner });
    if (!result || !alive()) return;
    const next = await taken(result);
    if (!alive()) return;
    status = next; draw(); toast(`${p.label} 연결을 해제했습니다`);
  }));
  function drawPeers() {
    if (!status) return;
    const rows = status.peers.map((p) => {
      const busy = inflight.has(p.node_id);
      return h('tr', { 'data-peer-id': p.node_id }, h('td', {}, h('b', {}, p.label || '(이름 없음)'), h('div', { class: 'mono muted', title: p.node_id }, shortId(p.node_id))),
        h('td', { class: 'code' }, `${p.host}:${p.port}`), h('td', {}, chip(scopeName(p.scope), p.scope === HQ ? 'warn' : '')),
        h('td', {}, peerStateChip(p.state), p.message ? h('div', { class: 'small muted' }, p.message) : null),
        h('td', {}, p.last_ok ? kst(p.last_ok) : h('span', { class: 'muted' }, '아직 없음')),
        h('td', { class: 'num' }, p.pending_out == null ? '-' : p.pending_out > 0 ? chip(`${Number(p.pending_out).toLocaleString()}건`, 'info') : h('span', { class: 'muted' }, '없음')),
        h('td', {}, btn('지금 동기화', syncNow(p), 'small', { disabled: busy || !status.enabled, 'data-act': 'sync', 'aria-label': `${p.label} 지금 동기화` }), ' ',
          btn('연결 해제', remove(p), 'small danger', { disabled: busy, 'data-act': 'remove', 'aria-label': `${p.label} 연결 해제` })));
    });
    fill(peersBox, grid(['상대 PC', '기관망 주소', '공유 범위', '상태', '마지막 성공', '보낼 변경', '처리'], rows,
      { num: [5], empty: '승인한 상대 PC가 없습니다. ' + (status.enabled ? '위에서 연결 요청을 받거나 보내세요.' : '먼저 이 PC에서 동기화를 시작하세요.') }),
      rows.length ? h('p', { class: 'small muted' }, '보낼 변경: 이 PC에서 바뀐 접수 가운데 상대 PC가 아직 받았다고 확인하지 않은 건수입니다.') : null);
  }
  const introBox = h('div', { class: 'card', hidden: true });
  const introMsg = h('p', { role: 'status', class: 'msg' });
  const changeIntro = (path, body, message) => guard(async () => {
    const next = await taken(await call(path, body));
    if (!alive()) return;
    status = next; draw(); introMsg.textContent = message;
  }, introMsg);
  const toggleAutoIntro = guard(async () => {
    const enabled = !status.autoIntro;
    const result = await confirmChange({ title: '지점 자동 소개', ok: enabled ? '자동 소개 켜기' : '자동 소개 끄기', owner,
      body: [h('p', {}, enabled
        ? '이 PC와 직접 동기화한 지점들은 다음 동기화 때 서로의 공개 연결카드를 받습니다. 새로 연결되는 지점에도 적용합니다.'
        : '다음 동기화 때 아직 승인하지 않은 자동 소개가 사라집니다. 직접 등록한 소개와 양쪽이 승인한 연결은 계속 사용할 수 있습니다.'),
      enabled && h('p', {}, '카드에는 지점 이름, 기관망 주소와 공개 인증서가 들어갑니다. 접수를 주고받으려면 양쪽에서 공유할 동을 각각 승인해야 합니다.')],
      onOk: () => call('auto-introduce', { enabled }) });
    if (!result || !alive()) return;
    const next = await taken(result);
    if (!alive()) return;
    status = next; draw(); introMsg.textContent = enabled ? '자동 소개를 켰습니다.' : '자동 소개를 껐습니다.';
  }, introMsg);
  function drawIntroductions() {
    introBox.hidden = !status.enabled;
    if (introBox.hidden) { if (reviewing) finishReview(); return; }
    if (reviewing && !status.introductions.some((i) => i.via === reviewing.via &&
        i.card.node_id === reviewing.card.node_id && i.card.host === reviewing.card.host && i.card.port === reviewing.card.port &&
        i.card.issuer === reviewing.card.issuer && i.card.label === reviewing.card.label)) {
      finishReview(); introMsg.textContent = '소개 내용이 바뀌었습니다. 받은 소개를 다시 확인하세요.';
    }
    const ready = status.peers.filter((p) => p.can_introduce);
    const older = status.peers.filter((p) => p.intro_supported === 0);
    const first = h('select', { 'aria-label': '첫 번째 지점' }), second = h('select', { 'aria-label': '두 번째 지점' });
    const setOptions = (el, peers, saved) => {
      fill(el, h('option', { value: '' }, '지점 선택'), peers.map((p) => h('option', { value: p.node_id }, p.label)));
      if (peers.some((p) => p.node_id === saved)) el.value = saved;
    };
    const send = btn('두 지점 소개', (event) => changeIntro('introduce', { first: first.value, second: second.value },
      '소개를 등록했습니다. 두 지점은 이 PC와 동기화할 때 상대의 연결카드를 받습니다.')(event), 'small');
    const exclude = btn('두 지점 자동 소개 제외', (event) => changeIntro('introduce',
      { first: first.value, second: second.value, withdraw: true }, '선택한 두 지점을 자동 소개에서 제외했습니다.')(event), 'small');
    const selectPair = () => {
      const matches = (pair) => (pair.first === first.value && pair.second === second.value) ||
        (pair.second === first.value && pair.first === second.value);
      const unselected = !first.value || !second.value;
      send.disabled = unselected || status.pairs.some(matches);
      exclude.disabled = unselected || status.excludedPairs.some(matches);
    };
    const prev = [...introBox.querySelectorAll('select')].map((el) => el.value);
    setOptions(first, ready, prev[0]);
    const setSecond = (saved) => { setOptions(second, ready.filter((p) => p.node_id !== first.value), saved); selectPair(); };
    setSecond(prev[1]);
    first.addEventListener('change', () => setSecond(second.value));
    second.addEventListener('change', selectPair);
    const sent = status.pairs.map((pair) => {
      const names = peerName(pair.first) + ' · ' + peerName(pair.second);
      return h('li', { class: 'row' }, h('span', {}, names), btn('소개 철회',
        changeIntro('introduce', { ...pair, withdraw: true }, '소개를 철회했습니다.'), 'small', { 'aria-label': names + ' 소개 철회' }));
    });
    const incoming = status.introductions.map((intro) => h('li', { class: 'row' },
      h('span', {}, h('b', {}, intro.card.label), ' · ' + peerName(intro.via) + '에서 소개 · ' + intro.card.host + ':' + intro.card.port),
      btn('연결 검토', () => reviewIntro(intro), 'small', { 'aria-label': intro.card.label + ' 연결 검토' }),
      btn('거절', changeIntro('intro-dismiss', { via: intro.via, node_id: intro.card.node_id }, '소개를 거절했습니다.'),
        'small', { 'aria-label': intro.card.label + ' 소개 거절' })));
    fill(introBox, h('h2', {}, '지점 연결 소개'), h('p', { class: 'small muted' },
      '두 지점에 서로의 공개 연결카드를 보냅니다. 양쪽에서 공유할 행정동을 승인하면 직접 동기화합니다.'),
      h('div', { class: 'row' }, chip(status.autoIntro ? '자동 소개 사용 중' : '자동 소개 꺼짐', status.autoIntro ? 'ok' : 'neutral'),
        btn(status.autoIntro ? '자동 소개 끄기' : '자동 소개 켜기', toggleAutoIntro, 'small')),
      status.autoIntro && ready.length > status.autoLimit ? h('p', { class: 'notice' },
        `직접 연결된 지점이 ${status.autoLimit}곳을 넘어 자동 소개를 일시 중지했습니다. 두 지점을 골라 개별 소개하세요.`) : null,
      incoming.length ? [h('h3', {}, '받은 소개'), h('ul', {}, ...incoming)] : null,
      ready.length >= 2 ? h('div', { class: 'row' }, h('label', {}, '첫 번째 지점 ', first), h('label', {}, '두 번째 지점 ', second), send,
        status.autoIntro ? exclude : null)
        : h('p', { class: 'muted small' }, '직접 동기화된 상대가 두 곳이면 서로 소개할 수 있습니다.'),
      older.length ? h('p', { class: 'muted small' }, '지점 소개를 사용하려면 업데이트 후 동기화하세요 · ' + older.map((p) => p.label).join(', ')) : null,
      sent.length ? [h('h3', {}, '직접 보낸 소개'), h('ul', {}, ...sent)] : null,
      status.autoIntro && status.excludedPairs.length ? h('p', { class: 'small muted' }, '자동 소개에서 제외한 지점 쌍 · ' +
        status.excludedPairs.map((p) => peerName(p.first) + ' ↔ ' + peerName(p.second)).join(', ')) : null, introMsg);
  }
  function draw() {
    if (!status) return;
    pairing.update(status);
    if (boot) boot.peer_sync = status.enabled;  // 켜고 끈 직후의 일지·월보·통계 안내(ownReceiptsNote)
    if (!saveBtn.dataset.busy) saveBtn.disabled = false;
    stateLine.replaceChildren(status.enabled ? chip('사용 중', 'ok') : chip('중지', 'neutral'),
      status.enabled ? `${status.label} · ${scopeName(status.scope)} · ${status.host}:${status.port}` : '담당 범위를 고른 뒤 [PC 간 동기화 사용]을 켜고 저장하면 다른 지점과 연결할 수 있습니다.');
    alertBox.replaceChildren(...(status.listener_error ? [h('p', { class: 'notice bad', role: 'alert' }, `이 PC가 다른 PC의 연결을 받지 못하고 있습니다: ${status.listener_error} 주소·포트와 방화벽을 확인한 뒤 다시 저장하세요.`)] : []));
    cardBox.replaceChildren(...(status.card ? [
      kv([['표시 이름', status.card.label], ['기관망 주소', `${status.card.host}:${status.card.port}`], ['식별값', idText(status.card.node_id)]]),
      h('div', { class: 'row' }, btn('연결카드 복사', copyCard, 'small'), btn('파일로 내보내기', exportCard, 'small')),
      h('p', { class: 'small muted' }, '연결카드에는 인증서(공개 정보)와 기관망 주소·표시 이름·번호 발급 정보만 있습니다. 내용을 고치지 말고 그대로 상대 PC 관리자에게 업무 메일 등으로 전달하고, 상대가 승인할 때 위 식별값을 전화로 대조하세요.')]
      : [h('p', { class: 'muted' }, '아직 연결카드가 없습니다. 위 설정을 채우고 [PC 간 동기화 사용]을 켜서 저장하면 만들어집니다.')]));
    drawPeers(); drawIntroductions();
  }
  // 상태 읽기. 읽은 상태를 화면에 반영했으면 true.
  async function load() {
    const my = ++loadSeq;
    try {
      const next = normStatus(await call('status'));
      if (my !== loadSeq || !alive()) return false;
      const first = !status;
      status = next;
      if (!touched) fillForm();
      draw();
      if (first && !next.host) void findAddresses();
      return true;
    } catch (e) {
      if (my !== loadSeq || !alive()) return false;
      if (!status) stateLine.replaceChildren();
      alertBox.replaceChildren(h('div', { class: 'notice bad', role: 'alert' }, e.status === 403 ? e.message : `PC 간 동기화 상태를 불러오지 못했습니다: ${e.message} `,
        e.status === 403 ? null : btn('다시 시도', () => { if (!status) stateLine.textContent = '현재 설정을 불러오는 중…'; alertBox.replaceChildren(); load(); }, 'small')));
      return false;
    }
  }
  const refreshBtn = btn('상태 새로 고침', guard(async () => { if (await load()) { void pairing.refresh(); toast('상태를 새로 읽었습니다'); } }), 'small');
  scope.replaceChildren(...scopeOptions('', '(담당 범위 선택)', '전체 동 (본청)'));
  share.replaceChildren(...scopeOptions('', '(공유 범위 선택)', '전체 동'));
  root.append(
    h('div', { class: 'card' }, h('h2', {}, 'PC 간 동기화'),
      h('p', { class: 'muted' }, '같은 기관망의 업무 PC들이 각자 공유할 행정동을 승인하면 접수를 암호화해 직접 주고받습니다. 받은 접수는 조회할 수 있고 수정·수납은 원본 PC에서 처리합니다.'),
      stateLine, alertBox, form, h('div', { class: 'row' }, saveBtn), msg),
    pairing.root,
    h('div', { class: 'card' }, h('div', { class: 'row' }, h('h2', {}, '상대 PC'), h('span', { class: 'grow' }), refreshBtn), peersBox),
    introBox,
    h('div', { class: 'card' }, h('h2', {}, '연결카드로 수동 연결 (선택)'), h('h3', {}, '이 PC 연결카드'), cardBox,
      h('h3', {}, '상대 PC 승인'), reviewingHint,
      h('div', { class: 'ftable' },
        manualCardRow,
        h('div', { class: 'ft-row' }, h('label', { class: 'ft-l', for: peerLabel.id }, '상대 PC 표시 이름'), h('div', { class: 'ft-v' }, peerLabel)),
        h('div', { class: 'ft-row' }, h('label', { class: 'ft-l', for: share.id }, '공유 범위'), h('div', { class: 'ft-v' }, share,
          h('span', { class: 'muted small', id: 'peer-share-hint' }, '상대 PC에 줄 범위입니다. 상대 PC의 담당 범위와 여기서 승인한 범위가 겹치는 동의 접수만 보냅니다. 양쪽 PC에서 각각 승인합니다.'),
          h('p', { class: 'small' }, HQ_SHARE_NOTE)))),
      previewBox, h('div', { class: 'row' }, btn('승인하고 연결', approve, 'primary')), addMsg));
  // 화면에 붙은 뒤에만 읽는다(더 늦은 render가 버린 화면은 요청하지 않음).
  setTimeout(() => { if (alive()) load(); }, 0);
  return root;
}

// ------------------------------------------------------------ 다른 PC 접수 (조회 전용): 목록 #/peer · 상세 #/peer/{상대},{접수}
let recState = null;
const recordHash = (r) => `#/peer/${encodeURIComponent(r.peer_id)},${encodeURIComponent(r.id)}`;
function parseRecordArg(arg) {
  const i = String(arg).indexOf(',');
  if (i <= 0 || i === arg.length - 1) return null;
  try { return { peer_id: decodeURIComponent(arg.slice(0, i)), id: decodeURIComponent(arg.slice(i + 1)) }; } catch { return null; }
}
const qty = (n, item) => (n == null ? '-' : `${n}${item.unit_label || ''}`);
// 서로 다른 PC가 같은 현장 접수 파일을 가져와 같은 접수가 두 PC에 원본으로 있는 경우(서버 origin_conflict).
// 어느 쪽이 원본인지 사람이 정하기 전에는 변경 요청을 보내지 않는다. 출력번호만 같고 내부 번호가 다른 옛 접수는 서버가 별건으로 둔다.
const ORIGIN_CONFLICT = '원본 중복 확인 필요';
const feeCell = (r) => (r.status === 'CANCELLED' ? '' : r.fee_final == null ? chip('금액 확인 대기', 'warn') : won(r.fee_final));
// 서버가 거절한 요청(권한·범위: 400·403)은 서버 안내를 그대로 보여 주고, 그 밖의 실패(연결·시간 초과)만 다시 시도를 준다.
function loadError(e, retry) {
  const refused = e.status >= 400 && e.status < 500 && e.status !== 408;
  return h('div', { class: 'notice ' + (refused ? 'warn' : 'bad'), role: 'alert' }, refused ? e.message : `불러오지 못했습니다: ${e.message} `,
    refused ? null : btn('다시 시도', retry, 'small'));
}

async function screenPeerRecords(arg = null) {
  const role = boot?.me?.role, scoped = role === 'DONG';
  const home = scoped ? ['#/dongs', '동별 관리로'] : ['#/requests', '접수 목록으로'];
  if (!canReadPeer(role)) return h('div', {}, pagehead('다른 PC 접수'), h('p', { class: 'notice', role: 'status' }, '이 계정은 다른 PC 접수를 조회할 수 없습니다.'));
  const epoch = routeEpoch, hash = location.hash, session = sessionOwner();
  if (recState?.owner !== session) recState = null;
  const s = (recState ||= { owner: session, q: '', dong: '', offset: 0 });
  let view, loadSeq = 0;
  const current = () => view?.isConnected && epoch === routeEpoch && hash === location.hash && session === sessionOwner() && s === recState;
  const read = (path) => api(path, { _prefsOwner: session, timeoutMs: 15000 });
  const sourceNote = (text) => h('p', { class: 'notice info', role: 'note' }, text);
  if (arg === 'inbox' || arg === 'sent') {
    view = actionInbox(arg, { session, current, read });
    return view;
  }

  // 원본 중복 정리(운영 관리자): 서버가 상세에 넣어 준 retirement 만 읽는다(따로 조회하지 않음). 지정 동 등 제한 권한에는 서버가 주지 않고 화면도 보이지 않는다.
  // 원본 문서는 지우지 않는다. 담당자가 이미 취소했고 순수납·수거·미결 환불이 없는 이 PC 사본만 동기화 집계에서 물린다.
  const retireCard = (r) => {
    const rt = r.retirement;
    if (!r.origin_conflict || !rt || role !== 'ADMIN') return null;
    const head = h('h2', {}, '원본 중복 정리');
    if (rt.retired) return h('div', { class: 'card', 'data-peer-retire': 'done' }, head, h('p', { class: 'notice ok-note', role: 'status' }, '이 PC의 중복 사본은 정리되었습니다.', rt.reason ? ` 사유: ${rt.reason}` : ''));
    if (rt.eligible !== true || !rt.keep_peer || rt.keep_peer !== r.peer_id) return h('div', { class: 'card', 'data-peer-retire': 'blocked' }, head,
      h('p', { class: 'notice', role: 'status' }, rt.reason || '보존할 원본 PC의 접수 상세에서 정리 가능 여부를 확인하세요.'));
    const keeper = h('select', { id: 'peer-keeper' }, h('option', { value: '' }, '(원본 PC 선택)'),
      h('option', { value: rt.keep_peer }, `${r.source_label || '상대 PC'} · ${shortId(rt.keep_peer)}`));
    const why = h('input', { id: 'peer-retire-reason', class: 'fill', maxlength: 300, autocomplete: 'off' }), msg = h('p', { class: 'msg', role: 'alert' });
    const run = wrap(async () => {
      const reason = why.value.trim();
      if (!reason) { why.setAttribute('aria-invalid', 'true'); why.focus(); throw new Error('정리 사유를 입력하세요.'); }
      why.removeAttribute('aria-invalid');
      if (keeper.value !== rt.keep_peer) { keeper.focus(); throw new Error('보존할 원본 PC를 선택하세요.'); }
      if (!current()) return;
      let done;
      try {
        done = await confirmChange({ title: '이 PC의 중복 사본 정리', ok: '이 PC 사본 정리', danger: true, owner: session,
          body: [h('p', {}, `${r.receipt_no || '이 접수'}는 ${r.source_label || '다른 PC'}의 원본을 남기고, 이 PC의 취소된 사본을 동기화 집계에서 제외합니다.`),
            kv([['보존할 PC 식별값', idText(rt.keep_peer)], ['정리 사유', reason]]),
            h('p', { class: 'muted small' }, '양쪽 PC의 접수와 수납·취소 기록은 보존합니다. 두 PC 담당자가 보존할 원본을 확인한 경우에 진행하세요.')],
          onOk: () => current() && api('peer/retire', { method: 'POST', body: { id: r.id, keep_peer: keeper.value, reason }, _prefsOwner: session }) });
      } catch (e) { if (current()) throw e; return; }
      if (!done || !current()) return;
      toast('이 PC의 중복 사본을 정리했습니다'); loadDetail();
    }, msg);
    return h('div', { class: 'card', 'data-peer-retire': 'eligible' }, head,
      h('p', {}, '이 PC의 사본은 취소되어 있고 수납·수거·미결 환불이 없어 정리할 수 있습니다. 원본 PC의 접수를 남기고 이 PC 사본만 물립니다.'),
      h('div', { class: 'row' }, h('label', { for: keeper.id }, '보존할 원본 PC'), keeper),
      h('div', { class: 'row' }, h('label', { for: why.id }, '정리 사유 (필수)'), why, btn('이 PC 사본 정리', run, 'danger')), msg);
  };
  let loadDetail;
  if (arg) {
    const key = parseRecordArg(arg);
    const box = h('div', { 'aria-live': 'polite' }, h('p', { class: 'muted', role: 'status' }, '접수를 불러오는 중…'));
    loadDetail = async () => {
      if (!current()) return;
      const my = ++loadSeq;
      box.setAttribute('aria-busy', 'true');
      try {
        if (!key) throw Object.assign(new Error('주소가 올바르지 않습니다. 목록에서 다시 열어 주세요.'), { status: 400 });
        const r = await read('peer/record?' + new URLSearchParams(key));
        if (my !== loadSeq || !current()) return;
        if (r.peer_id !== key.peer_id || r.id !== key.id || !inPeerDong(r.dong)) throw Object.assign(new Error('현재 권한으로 볼 수 있는 상대 PC 접수가 없습니다.'), { status: 403 });
        const items = Array.isArray(r.items) ? r.items : [];
        fill(box,
          sourceNote(`이 접수의 원본은 ${r.source_label || '다른 PC'}에 있습니다. 수정·취소·수납은 원본 PC에서 처리합니다.`),
          r.origin_conflict ? h('p', { class: 'notice warn', role: 'alert', 'data-origin-conflict': '1' }, h('strong', {}, ORIGIN_CONFLICT),
            ' — 같은 접수에 원본 PC가 여러 곳입니다. 보존할 원본을 확인하기 전에는 이 접수에 변경 요청을 보낼 수 없습니다.') : null,
          retireCard(r),
          h('div', { class: 'card' }, h('h2', {}, '접수 내용'),
            kv([['원본 PC', r.source_label || '-'], ['접수번호', h('span', { class: 'code' }, r.receipt_no || '-')], ['부과번호', r.levy_no || '-'], ['상태', r.status ? statusChip(r.status) : '-'],
              ['행정동', r.dong || '동 미지정'], ['수거 예정일', r.planned_date || '예정일 없음'], ['수거팀', r.crew_name || '미배정'],
              ['이름', r.name || '-'], ['연락처', fmtPhone(r.phone) || '-'], ['배출 주소', r.address || '-'],
              ['수수료', feeCell(r) || '-'], ['납부 합계', won(r.paid_total || 0)], r.pay_status ? ['수납 상태', PAY[r.pay_status] || r.pay_status] : null,
              ['받은 차수', r.revision ?? '-'], ['원본 마지막 수정', kst(r.updated_at) || '-']])),
          r.refunds?.length ? h('div', { class: 'card' }, h('h2', {}, '환불 이력'),
            grid(['상태', '건수', '금액'], r.refunds.map((x) => [REFUND_ST[x.status] || x.status, x.count, won(x.amount)]), { num: [1, 2] })) : null,
          requestCard(r, { session, current }),
          h('div', { class: 'card' }, h('h2', {}, '품목'),
            grid(['품목', '규격', '확정 수량', '수거 수량', '단가'], items.map((i) => [i.name, i.spec || '', qty(i.qty_confirmed, i), qty(i.qty_collected, i), i.price == null ? chip('금액 확인 대기', 'warn') : won(i.price)]),
              { num: [2, 3, 4], empty: '품목이 없습니다.' })));
      } catch (e) {
        if (my !== loadSeq || !current()) return;
        box.replaceChildren(loadError(e, loadDetail));
      } finally { if (my === loadSeq && current()) box.removeAttribute('aria-busy'); }
    };
    view = h('div', {}, pagehead('다른 PC 접수 상세', btn('다른 PC 접수 목록으로', () => go('#/peer'), 'small')), box);
    setTimeout(loadDetail, 0);
    return view;
  }

  const q = h('input', { type: 'search', id: 'peer-q', maxlength: 100, value: s.q, placeholder: '이름·연락처·주소·접수번호' });
  const dong = h('select', { id: 'peer-dong' }, h('option', { value: '' }, scoped ? '담당 동 전체' : '전체'),
    ...boot.dongs.map((d) => h('option', { value: d.name, selected: d.name === s.dong }, d.name + (d.active === false ? ' (사용 안 함)' : ''))));
  if (dong.value !== s.dong) { s.dong = ''; dong.value = ''; s.offset = 0; }
  const count = h('b', {}, '-');
  const out = h('div', {}, h('p', { class: 'muted', role: 'status' }, '불러오는 중…'));
  const draw = (records, next) => {
    count.textContent = !s.offset && next == null ? `총 ${records.length.toLocaleString()}건`
      : records.length ? `${s.offset + 1}–${s.offset + records.length}번째 접수` : '이 페이지에 접수가 없습니다.';
    const navigate = (offset) => q.value.trim() === s.q && dong.value === s.dong ? load(offset) : search();
    const pager = h('div', { class: 'row' },
      btn('이전 200건', () => navigate(Math.max(0, s.offset - LIST_MAX_ROWS)), 'small', { disabled: s.offset === 0 }),
      btn('다음 200건', () => navigate(next), 'small', { disabled: next == null }));
    const filtered = !!(s.q || s.dong);
    if (!records.length) {
      out.replaceChildren(h('div', { class: 'card' }, s.offset ? pager : filtered
        ? h('p', { role: 'status' }, '조건에 맞는 다른 PC 접수가 없습니다. 검색어와 행정동을 확인하세요.')
        : h('p', { role: 'status' }, '다른 PC에서 받은 접수가 없습니다. 연결한 PC가 없거나 최근에 동기화하지 못했을 수 있습니다. ',
          canOpen('settings') ? h('a', { href: '#/settings/peer' }, '설정 → PC 간 동기화') : '연결 상태는 관리자에게 확인하세요.')));
      return;
    }
    const rows = records.map((r) => h('tr', { class: 'click', onclick: (e) => { if (e.target.tagName !== 'A') go(recordHash(r)); } },
      h('td', { class: 'nowrap' }, r.source_label || '-'), h('td', { class: 'code' }, h('a', { href: recordHash(r) }, r.receipt_no || '(번호 없음)')),
      cell(r.planned_date || h('span', { class: 'muted' }, '-'), r.planned_date || '', 'code'), h('td', { class: 'nowrap' }, r.dong || h('span', { class: 'muted' }, '-')),
      h('td', { class: 'nowrap' }, r.name), h('td', { class: 'code' }, fmtPhone(r.phone)), h('td', {}, h('span', { class: 'clamp' }, r.address)),
      h('td', {}, r.status ? statusChip(r.status) : '-', r.origin_conflict ? chip(ORIGIN_CONFLICT, 'warn') : null), cell(feeCell(r), r.fee_final ?? '', 'num'), cell(won(r.paid_total || 0), r.paid_total || 0, 'num'), cell(kst(r.updated_at), r.updated_at || '')));
    fill(out, grid(['원본 PC', '접수번호', '예정일', '동', '이름', '연락처', '배출 주소', '상태', '금액', '납부', '수정 시각'], rows,
      { num: [8, 9], sort: { key: 'peer-records', cols: ['text', 'text', 'date', 'text', 'text', null, 'text', 'text', 'num', 'num', 'date'] } }),
      (s.offset || next != null) ? pager : null);
  };
  const load = async (offset = s.offset) => {
    if (!current()) return;
    const my = ++loadSeq;
    s.offset = offset;
    count.textContent = '-'; out.setAttribute('aria-busy', 'true');
    out.replaceChildren(h('p', { class: 'muted', role: 'status' }, '불러오는 중…'));
    try {
      const res = await read('peer/records?' + new URLSearchParams({ q: s.q, dong: s.dong, offset }));
      if (my !== loadSeq || !current()) return;
      s.offset = res.offset;
      draw(res.records, res.next_offset);
    } catch (e) {
      if (my !== loadSeq || !current()) return;
      out.replaceChildren(loadError(e, () => load(offset)));
    } finally { if (my === loadSeq && current()) out.removeAttribute('aria-busy'); }
  };
  const search = () => { s.q = q.value.trim(); s.dong = dong.value; load(0); };
  q.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); search(); } });
  dong.addEventListener('change', search);
  view = h('div', {}, pagehead('다른 PC 접수', h('a', { href: '#/peer/inbox' }, '업무 요청함'), btn(home[1], () => go(home[0]), 'small')),
    sourceNote('연결한 다른 PC에서 받은 접수입니다. 수정·취소·수납은 원본 PC에서 처리합니다.'
      + (role === 'LEAD' ? '' : ' 변경이 필요하면 접수 상세에서 요청하세요.')
      + (scoped ? ' 지정된 담당 동의 접수만 보입니다.' : '')),
    h('div', { class: 'card searchbox', role: 'search', 'aria-label': '다른 PC 접수 조회조건' },
      h('div', { class: 'cond' }, h('label', { class: 'cond-l', for: q.id }, '검색어'), h('div', { class: 'cond-v' }, q),
        h('label', { class: 'cond-l', for: dong.id }, '행정동'), h('div', { class: 'cond-v' }, dong)),
      h('div', { class: 'cond-btns' }, btn('조회', search, 'dark'),
        btn('조건 지우기', () => { q.value = ''; dong.value = ''; search(); q.focus(); }, 'small'))),
    h('div', { class: 'gridbar' }, h('span', { class: 'cnt', role: 'status' }, count), h('span', { class: 'grow' })), out);
  setTimeout(load, 0);
  return view;
}

export { canReadPeer, isPrivateIPv4, parseCard, parsePort, peerSyncCard, screenPeerRecords };
