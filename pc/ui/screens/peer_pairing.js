import { btn, h } from '../core.js';

const activeStates = new Set(['listening', 'connecting', 'compare', 'confirmed']);
const stateText = {
  idle: '',
  listening: '다른 지점의 연결 요청을 기다립니다.',
  connecting: '두 PC가 확인번호를 준비하고 있습니다.',
  compare: '상대 담당자에게 전화해 지점 이름과 양쪽 화면의 번호를 대조하세요. 번호가 다르면 요청을 취소하세요.',
  confirmed: '이 PC에서 번호를 확인했습니다. 상대 승인을 기다립니다.',
  done: '연결 승인을 저장했습니다. 아래 상대 PC 목록에서 동기화 상태를 확인하세요.',
  cancelled: '연결 요청이 취소됐습니다.',
  expired: '연결 요청이 만료됐습니다. 받는 PC에서 새 요청을 시작하세요.',
  error: '연결을 마치지 못했습니다. 상대 PC의 받기 상태와 기관망 주소를 확인하세요.',
};

// 상대가 본청인지는 승인할 때 알 수 없어(연결카드·연결 요청에 담당 범위가 없음) 언제나 보인다. 범위는 대신 고르지 않는다.
export const HQ_SHARE_NOTE = '상대가 본청이면 [전체 동]을 공유하세요. 한 동만 공유하면 담당 동을 벗어난 접수(이관·다른 동 주소·동 미지정)가 본청에 보이지 않습니다.';

export function peerPairing({ alive, request, parseAddress, scopeOptions, onDone }) {
  let localKey = '', current = null, busy = false, needsRead = false, readError = '', actionError = '';
  let sequence = 0, timer = null, expiresAt = 0;
  const root = h('section', { class: 'card', hidden: true, 'aria-labelledby': 'peer-pair-title' });
  const onScreen = () => !root.hidden && alive();
  const target = h('input', { id: 'peer-pair-target', class: 'w-m', type: 'text', placeholder: '예: 10.20.30.40',
    autocomplete: 'off', spellcheck: 'false', maxlength: 21, 'aria-describedby': 'peer-pair-target-help' });
  const listen = btn('연결 요청 받기', () => post({ action: 'listen' }), 'primary');
  const send = btn('연결 요청 보내기', () => {
    const endpoint = parseAddress(target.value);
    if (!endpoint) {
      target.setAttribute('aria-invalid', 'true');
      actionError = '상대 PC의 기관망 IPv4 주소를 입력하세요. 포트를 지정할 때는 주소:포트 형식으로 입력하세요.';
      draw(); target.focus(); return;
    }
    void post({ action: 'connect', ...endpoint });
  });
  target.addEventListener('input', () => {
    target.removeAttribute('aria-invalid');
    if (actionError) { actionError = ''; draw(); }
  });
  target.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.isComposing && !send.disabled) send.click(); });
  const address = h('strong', { class: 'mono' });
  const localAddress = h('p', {}, '상대에게 알려 줄 이 PC 주소 ', address);
  const start = h('div', { class: 'ftable' },
    h('div', { class: 'ft-row' }, h('span', { class: 'ft-l' }, '요청 받는 PC'),
      h('div', { class: 'ft-v' }, listen, ' ', h('span', { class: 'muted small' }, '5분 동안 다른 지점의 요청을 받습니다.'))),
    h('div', { class: 'ft-row' }, h('label', { class: 'ft-l', for: target.id }, '상대 PC 기관망 주소'),
      h('div', { class: 'ft-v' }, target, ' ', send,
        h('p', { class: 'muted small', id: 'peer-pair-target-help' },
          '받는 PC에서 요청을 연 뒤 그 PC의 주소를 입력하세요. 기본 포트는 8876입니다.'))));
  const stateLine = h('p', { role: 'status' });
  const countdown = h('span', { class: 'small muted' });
  const peer = h('strong');
  const digits = h('strong', { class: 'big' });
  const numberLine = h('div', {}, h('p', {}, '상대 지점 ', peer),
    h('p', { class: 'code-wrap' }, '연결 확인번호 ', digits));
  const scope = h('select', { id: 'peer-pair-scope', 'aria-describedby': 'peer-pair-range-help' });
  const rangeHelp = h('p', { class: 'small muted', id: 'peer-pair-range-help' });
  const matched = h('input', { type: 'checkbox' });
  const allowAll = h('input', { type: 'checkbox' });
  const allRow = h('label', { class: 'row', hidden: true }, allowAll, '이 PC에서 전체 동 공유를 허용합니다.');
  const confirm = btn('번호 확인 후 승인', () => {
    if (!confirm.disabled && current?.state === 'compare') {
      void post({ action: 'confirm', id: current.id, code: current.code, scope: scope.value, matched: true });
    }
  }, 'primary');
  const compare = h('div', {}, h('label', { class: 'row' }, matched, '전화로 확인한 두 번호가 같습니다.'),
    h('div', { class: 'ftable' }, h('div', { class: 'ft-row' },
      h('label', { class: 'ft-l', for: scope.id }, '상대에게 공유할 행정동'), h('div', { class: 'ft-v' }, scope, rangeHelp, h('p', { class: 'small' }, HQ_SHARE_NOTE)))),
    allRow, confirm);
  const cancel = btn('연결 요청 취소', () => { if (current?.id) void post({ action: 'cancel', id: current.id }); }, 'small');
  const info = h('span');
  const retry = btn('연결 상태 다시 확인', () => refresh(), 'small');
  const feedback = h('p', { class: 'err', role: 'alert' }, info, ' ', retry);
  root.append(h('h2', { id: 'peer-pair-title' }, '확인번호로 PC 연결'), localAddress, start, stateLine, numberLine,
    compare, h('div', { class: 'row' }, cancel, countdown), feedback);
  scope.addEventListener('change', () => { allowAll.checked = false; draw(); });
  matched.addEventListener('change', draw);
  allowAll.addEventListener('change', draw);

  function draw() {
    const state = current?.state, active = activeStates.has(state), verifying = state === 'compare';
    localAddress.hidden = active && state !== 'listening';
    start.hidden = active;
    listen.disabled = send.disabled = busy || !current || needsRead || !!readError;
    const status = current?.message || stateText[state] || '';
    if (stateLine.textContent !== status) stateLine.textContent = status;
    stateLine.hidden = !status;
    numberLine.hidden = !(verifying || state === 'confirmed') || typeof current.code !== 'string' || !/^\d{6}$/.test(current.code);
    if (!numberLine.hidden) {
      const shown = current.code.slice(0, 3) + ' ' + current.code.slice(3);
      const label = [current.peer_label, current.peer_host].filter(Boolean).join(' · ');
      if (digits.textContent !== shown) digits.textContent = shown;
      if (peer.textContent !== label) peer.textContent = label;
    } else {
      digits.textContent = ''; peer.textContent = '';
    }
    compare.hidden = !verifying;
    const locked = !!current?.existing_scope;
    scope.disabled = busy || locked;
    matched.disabled = allowAll.disabled = busy;
    allRow.hidden = !verifying || scope.value !== '*' || locked;
    confirm.disabled = !verifying || numberLine.hidden || busy || needsRead || !!readError || !current.id || Date.now() >= expiresAt ||
      !matched.checked || !scope.value || (!allRow.hidden && !allowAll.checked);
    cancel.hidden = !active;
    cancel.disabled = busy || !current?.id || current.finalizing === true;
    countdown.hidden = !active;
    if (active) {
      const seconds = Math.max(0, Math.floor(Number(current.expires_in) || 0));
      countdown.textContent = '남은 시간 ' + Math.floor(seconds / 60) + '분 ' + (seconds % 60) + '초';
    }
    info.textContent = readError || actionError;
    retry.hidden = !readError;
    feedback.hidden = !info.textContent;
  }

  function accept(next) {
    if (!next || !Object.hasOwn(stateText, next.state)) throw new Error('번호 연결 상태를 다시 확인해 주세요.');
    const prev = current;
    current = next;
    needsRead = false;
    expiresAt = Date.now() + (Number(next.expires_in) || 0) * 1000;
    if (prev?.state !== next.state || prev?.id !== next.id) actionError = '';
    if (next.state === 'compare' && (prev?.state !== 'compare' || ['id', 'code', 'peer_label', 'peer_host', 'existing_scope']
      .some((key) => prev[key] !== next[key]))) {
      const existing = next.existing_scope || '';
      scope.replaceChildren(...scopeOptions(existing, '(공유할 동 선택)', '전체 동'));
      scope.value = existing;
      matched.checked = allowAll.checked = false;
      rangeHelp.textContent = existing ? '이미 이 상대에게 승인한 공유 범위입니다.' :
        '이 PC에서 상대에게 보낼 접수의 범위입니다. 상대 PC가 담당하는 동과 겹치는 접수를 공유합니다.';
    }
    if (prev && next.state === 'done' && (prev.state !== 'done' || prev.id !== next.id)) void onDone();
  }

  function schedule() {
    clearTimeout(timer);
    if (onScreen() && !busy && activeStates.has(current?.state) && (!readError || Date.now() < expiresAt)) {
      timer = setTimeout(() => { if (onScreen()) void refresh(); }, 1200);
    }
  }
  async function refresh() {
    if (!onScreen() || busy) return;
    clearTimeout(timer);
    const seq = ++sequence;
    try {
      const next = await request();
      if (seq !== sequence || !onScreen()) return;
      accept(next); readError = '';
    } catch (e) {
      if (seq !== sequence || !onScreen()) return;
      readError = e.message || '연결 상태를 확인하지 못했습니다.';
    }
    draw(); schedule();
  }
  async function post(body) {
    if (!onScreen() || busy) return;
    clearTimeout(timer);
    const seq = ++sequence;
    busy = true; actionError = ''; draw();
    try {
      const next = await request(body);
      if (seq !== sequence || !onScreen()) return;
      accept(next); readError = '';
    } catch (e) {
      if (seq !== sequence || !onScreen()) return;
      actionError = e.message || '요청을 처리하지 못했습니다.';
      busy = false; needsRead = true; draw();
      // 응답이 끊겼어도 PC에서는 이미 처리됐을 수 있다. 같은 요청을 다시 보내기 전에 상태를 읽는다.
      void refresh(); return;
    }
    busy = false; draw(); schedule();
  }
  function update(settings) {
    const key = settings.enabled ? JSON.stringify([settings.card?.node_id, settings.host, settings.port, settings.scope, settings.label]) : '';
    if (key === localKey) return;
    localKey = key; sequence++; clearTimeout(timer);
    current = null; busy = needsRead = false; readError = actionError = '';
    matched.checked = allowAll.checked = false;
    root.hidden = !key;
    address.textContent = key ? settings.host + ':' + settings.port : '';
    draw();
    if (key) void refresh();
  }
  return { root, update, refresh };
}
